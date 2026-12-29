"""Unified AI calling abstraction layer.

All AI services depend on this client instead of directly accessing
OpenAI SDK or private methods. This ensures:
1. Single point of control for all AI calls
2. Consistent error handling and retry logic
3. Error feedback injection on retries (building-agents best practice)
4. Easy to swap underlying provider
"""

import logging
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Callable, Dict, Iterator, List, Optional

import openai

from config.feature_flags import get_feature
from config.settings import settings
from src.ai.budgets import GenerationBudgetError, GenerationCallTracker
from src.ai.model_fallback import FallbackChain, ModelFallbackConfig
from src.ai.truncation_recovery import (
    AIResponseTruncatedError as AIResponseTruncatedError,
    CompletionPart,
    TruncationRecovery,
)
from src.ai.utils import extract_json
from src.observability.model_telemetry import (
    ModelCallContext,
    emit_model_call,
    retry_feedback_message,
)
from src.observability.request_context import current_request_context
from src.observability.story_policy_shadow import observe_provider_part

logger = logging.getLogger(__name__)

# ★ max_tokens 自动降级配置
MAX_TOKENS_FALLBACK_LEVELS = [8000, 6000, 4000]  # 降级序列


@contextmanager
def _provider_slot(semaphore: threading.Semaphore, deadline: Optional[float]) -> Iterator[None]:
    if deadline is None:
        with semaphore:
            yield
        return
    if not semaphore.acquire(timeout=max(0.0, deadline - time.monotonic())):
        raise TimeoutError("AI provider queue deadline exceeded")
    try:
        yield
    finally:
        semaphore.release()


# ★ 模型降级链默认备选模型
_DEFAULT_FALLBACK_MODELS: List[str] = [
    "deepseek-v4-flash",  # 主模型
    "deepseek-v4-pro",  # 备选模型（原 deepseek-chat）
    "gpt-4o-mini",  # 最后备选
]


@dataclass(frozen=True)
class AIUsage:
    """Provider usage telemetry. Prompt and response content are excluded."""

    model: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    total_tokens: Optional[int]
    prompt_cache_hit_tokens: Optional[int]
    prompt_cache_miss_tokens: Optional[int]
    streamed: bool


def _usage_value(usage: Any, name: str) -> Optional[int]:
    value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
    return int(value) if isinstance(value, (int, float)) else None


def _is_deepseek_v4(model: str) -> bool:
    return model.strip().lower().startswith("deepseek-v4-")


def _is_max_tokens_error(error_message: str) -> bool:
    """检查是否为 max_tokens 相关错误"""
    patterns = [
        r"Invalid max_tokens value",
        r"max_tokens.*valid range",
        r"max_tokens.*out of range",
        r"token.*limit.*exceeded",
    ]
    return any(re.search(p, error_message, re.IGNORECASE) for p in patterns)


def _thinking_request_params(
    model: str,
    thinking: Optional[bool],
) -> Dict[str, Any]:
    """Return provider-specific request fields for explicit DeepSeek V4 control."""
    if thinking is not False or not model.lower().startswith("deepseek-v4"):
        return {}
    return {"extra_body": {"thinking": {"type": "disabled"}}}


class AIClient:
    """Base AI calling abstraction. All AI services depend on this."""

    # C-04: 并发限制，最多5个并发AI调用
    _semaphore = threading.Semaphore(5)

    @staticmethod
    def _telemetry_context(
        *,
        model: str,
        attempt: int,
        fallback_attempt_index: int = 0,
        fallback_from: Optional[str] = None,
        outer_retry_index: int = 0,
    ) -> ModelCallContext:
        request = current_request_context()
        return ModelCallContext(
            request_id=request.request_id if request is not None else "untracked",
            operation_id=request.operation_id if request is not None else None,
            feature=(request.feature if request is not None and request.feature else "text_generation"),
            operation=(request.operation if request is not None and request.operation else "chat_completion"),
            phase="provider",
            provider="openai-compatible",
            model=model,
            attempt=outer_retry_index + attempt + 1 + fallback_attempt_index,
            retry_index=outer_retry_index + attempt + fallback_attempt_index,
            fallback_from=fallback_from,
        )

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        """
        Initialize the AI client.

        Args:
            api_key: OpenAI API key (defaults to settings)
            model: OpenAI model name (defaults to settings)
            base_url: OpenAI-compatible API base URL (defaults to settings)
        """
        self.api_key = api_key or settings.OPENAI_API_KEY
        self.model = model or settings.OPENAI_MODEL

        if not self.api_key:
            logger.warning("OpenAI API key is not configured; AI calls will fail until configured")
            self.client: Optional[openai.OpenAI] = None
            return

        client_kwargs: Dict[str, Any] = {"api_key": self.api_key}
        effective_base_url = base_url or settings.OPENAI_BASE_URL
        if effective_base_url:
            client_kwargs["base_url"] = effective_base_url

        # ★ 添加超时设置，避免长时间请求导致连接错误
        client_kwargs["timeout"] = 300.0  # 5分钟超时，实体识别需要较长时间

        self.client = openai.OpenAI(**client_kwargs)

    def require_openai_client(self) -> openai.OpenAI:
        """Return the OpenAI client, or fail when an AI call is actually requested."""
        if self.client is None:
            raise ValueError("OpenAI API key is required")
        return self.client

    def stream(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 2000,
        model: Optional[str] = None,
        thinking: Optional[bool] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        request_timeout: Optional[float] = None,
    ) -> Iterator[Any]:
        """Return a raw-compatible stream with one terminal telemetry event."""
        use_model = model or self.model
        started_at = time.monotonic()
        telemetry_context = self._telemetry_context(model=use_model, attempt=0)
        try:
            if generation_tracker is not None:
                generation_tracker.assert_before_provider_call()
                remaining = generation_tracker.remaining_seconds
                effective_timeout = (
                    min(request_timeout, remaining)
                    if request_timeout is not None and remaining is not None
                    else request_timeout or remaining
                )
            else:
                effective_timeout = request_timeout
            client = self.require_openai_client()
            extra_params: Dict[str, Any] = {}
            if effective_timeout is not None:
                extra_params["timeout"] = effective_timeout
            extra_params.update(_thinking_request_params(use_model, thinking))
            if _is_deepseek_v4(use_model):
                extra_params["stream_options"] = {"include_usage": True}
            source = client.chat.completions.create(
                model=use_model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                temperature=temperature,
                max_tokens=max_tokens,
                stream=True,
                **extra_params,
            )
        except BaseException as error:
            emit_model_call(
                telemetry_context,
                "failure",
                started_at,
                error=error,
                streamed=True,
            )
            raise

        def iter_with_telemetry() -> Iterator[Any]:
            output_size = 0
            finish_reason: Optional[str] = None
            terminal_usage: Any = None
            try:
                for chunk in source:
                    choices = getattr(chunk, "choices", None) or []
                    if choices:
                        delta = getattr(choices[0], "delta", None)
                        chunk_text = getattr(delta, "content", None)
                        if chunk_text is not None:
                            output_size += len(chunk_text)
                        if choices[0].finish_reason:
                            finish_reason = choices[0].finish_reason
                    if getattr(chunk, "usage", None) is not None:
                        terminal_usage = chunk.usage
                    yield chunk
                emit_model_call(
                    telemetry_context,
                    "success",
                    started_at,
                    usage=terminal_usage,
                    streamed=True,
                    finish_reason=finish_reason,
                    output_size=output_size,
                )
            except BaseException as error:
                emit_model_call(
                    telemetry_context,
                    "failure",
                    started_at,
                    error=error,
                    usage=terminal_usage,
                    streamed=True,
                    output_size=output_size,
                )
                raise

        return iter_with_telemetry()

    # -------------------- Core Call --------------------

    def call(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 2000,
        stream_callback: Optional[Callable[[str], None]] = None,
        model: Optional[str] = None,
        frequency_penalty: float = 0.0,
        presence_penalty: float = 0.0,
        request_timeout: Optional[float] = None,
        request_deadline: Optional[float] = None,
        usage_callback: Optional[Callable[[AIUsage], None]] = None,
        thinking: Optional[bool] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        response_format: Optional[Dict[str, Any]] = None,
        _allow_truncation_recovery: bool = True,
        _outer_retry_index: int = 0,
        language: str = "zh",
    ) -> str:
        """
        Unified AI call method.

        Args:
            system_prompt: System prompt text
            user_prompt: User prompt text
            temperature: Generation temperature
            max_tokens: Maximum tokens to generate
            stream_callback: Optional streaming callback
            model: Optional model override
            frequency_penalty: Penalize repeated tokens by frequency (0.0-2.0)
            presence_penalty: Penalize tokens that already appeared (0.0-2.0)
            thinking: Disable thinking for DeepSeek V4 when False
            language: Language for truncation recovery prompts

        Returns:
            AI generated text
        """
        from src.ai.e2e_story_provider import deterministic_e2e_response

        e2e_response = deterministic_e2e_response(
            system_prompt, user_prompt=user_prompt,
            narrative_budget=generation_tracker.budget if generation_tracker else None,
        )
        if e2e_response is not None:
            if stream_callback is not None:
                stream_callback(e2e_response)
            return e2e_response

        # C-04: 使用信号量限制并发调用
        with _provider_slot(self._semaphore, request_deadline):
            if generation_tracker is not None:
                budget_check_started_at = time.monotonic()
                try:
                    generation_tracker.assert_before_provider_call()
                except GenerationBudgetError as error:
                    emit_model_call(
                        self._telemetry_context(
                            model=model or self.model,
                            attempt=0,
                            outer_retry_index=_outer_retry_index,
                        ),
                        "failure",
                        budget_check_started_at,
                        error=error,
                    )
                    raise
            # ★ 模型降级链：开启时自动切换备选模型
            if request_deadline is None and get_feature("model_fallback"):
                return self._call_with_model_fallback(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream_callback=stream_callback,
                    model=model,
                    frequency_penalty=frequency_penalty,
                    presence_penalty=presence_penalty,
                    request_timeout=request_timeout,
                    usage_callback=usage_callback,
                    thinking=thinking,
                    generation_tracker=generation_tracker,
                    response_format=response_format,
                    language=language,
                    _allow_truncation_recovery=_allow_truncation_recovery,
                    _outer_retry_index=_outer_retry_index,
                )
            return self._call_impl(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                stream_callback=stream_callback,
                model=model,
                frequency_penalty=frequency_penalty,
                presence_penalty=presence_penalty,
                request_timeout=request_timeout,
                request_deadline=request_deadline,
                usage_callback=usage_callback,
                thinking=thinking,
                generation_tracker=generation_tracker,
                response_format=response_format,
                language=language,
                _allow_truncation_recovery=_allow_truncation_recovery,
                _outer_retry_index=_outer_retry_index,
            )

    def _call_with_model_fallback(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 2000,
        stream_callback: Optional[Callable[[str], None]] = None,
        model: Optional[str] = None,
        frequency_penalty: float = 0.0,
        presence_penalty: float = 0.0,
        request_timeout: Optional[float] = None,
        usage_callback: Optional[Callable[[AIUsage], None]] = None,
        thinking: Optional[bool] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        response_format: Optional[Dict[str, Any]] = None,
        _allow_truncation_recovery: bool = True,
        _outer_retry_index: int = 0,
        language: str = "zh",
    ) -> str:
        """Call AI with automatic model fallback using FallbackChain config.

        Uses ModelFallbackConfig for configuration and iterates through
        available models on retryable API errors, calling _call_impl directly
        to avoid semaphore re-entry.
        """
        use_model = model or self.model
        fallback_models = [m for m in _DEFAULT_FALLBACK_MODELS if m != use_model]
        config = ModelFallbackConfig(
            primary_model=use_model,
            fallback_models=fallback_models,
        )
        chain = FallbackChain(config, self)
        models = chain.get_available_models()

        last_error: Optional[Exception] = None
        attempts = min(config.max_fallback_attempts, len(models))
        for i in range(attempts):
            current_model = models[i]
            try:
                if i > 0 and generation_tracker is not None:
                    generation_tracker.consume_retry()
                return self._call_impl(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream_callback=stream_callback,
                    model=current_model,
                    frequency_penalty=frequency_penalty,
                    presence_penalty=presence_penalty,
                    request_timeout=request_timeout,
                    usage_callback=usage_callback,
                    thinking=thinking,
                    generation_tracker=generation_tracker,
                    response_format=response_format,
                    language=language,
                    _allow_truncation_recovery=_allow_truncation_recovery,
                    _fallback_attempt_index=i,
                    _fallback_from=models[i - 1] if i > 0 else None,
                    _outer_retry_index=_outer_retry_index,
                )
            except Exception as e:
                last_error = e
                status_code = getattr(e, "status_code", None)
                is_retryable = (
                    isinstance(e, openai.APIError)
                    and status_code is not None
                    and status_code in config.retry_on_status_codes
                )
                if is_retryable and i < attempts - 1:
                    # Clear stream_callback for fallback attempts
                    stream_callback = None
                    continue
                raise

        raise last_error  # type: ignore[misc]

    def _call_impl(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        max_tokens: int,
        stream_callback: Optional[Callable[[str], None]],
        language: str,
        generation_tracker: Optional[GenerationCallTracker],
        response_format: Optional[Dict[str, Any]],
        _allow_truncation_recovery: bool,
        **request_kwargs: Any,
    ) -> str:
        # Keep the same model, penalties, thinking policy, usage callback and
        # deadline for all fragments. Continuations never re-enter this method.
        request_part = partial(
            self._request_part,
            generation_tracker=generation_tracker,
            **request_kwargs,
        )
        # Only the first request can produce a standalone JSON object.
        # A continuation may need to start inside a string or an array.
        first = request_part(
            response_format=response_format,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=max_tokens,
            stream_callback=stream_callback,
        )
        if first.finish_reason != "length":
            return first.text.strip()

        if not _allow_truncation_recovery or not get_feature("truncation_recovery"):
            # A single-call JSON consumer may already have a complete object.
            if (
                not _allow_truncation_recovery
                and not response_format
                and isinstance(extract_json(first.text), dict)
            ):
                return first.text.strip()
            raise AIResponseTruncatedError(first.max_tokens)

        text = TruncationRecovery().recover(
            client_call=request_part,
            system_prompt=system_prompt,
            original_prompt=user_prompt,
            partial_response=first.text,
            max_tokens=first.max_tokens,
            language=language,
            generation_tracker=generation_tracker,
        )
        if stream_callback is not None:
            stream_callback(text[len(first.text):])
        return text.strip()

    def _request_part(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 2000,
        stream_callback: Optional[Callable[[str], None]] = None,
        model: Optional[str] = None,
        frequency_penalty: float = 0.0,
        presence_penalty: float = 0.0,
        request_timeout: Optional[float] = None,
        request_deadline: Optional[float] = None,
        usage_callback: Optional[Callable[[AIUsage], None]] = None,
        thinking: Optional[bool] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        response_format: Optional[Dict[str, Any]] = None,
        continuation_index: int = 0,
        _fallback_attempt_index: int = 0,
        _fallback_from: Optional[str] = None,
        _outer_retry_index: int = 0,
    ) -> CompletionPart:
        """Request one part, preserving the finish reason and boundary whitespace."""
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        use_model = model or self.model

        # ★ max_tokens 自动降级重试逻辑
        fallback_tokens = (
            [t for t in MAX_TOKENS_FALLBACK_LEVELS if t < max_tokens]
            if request_deadline is None else []
        )
        tokens_to_try = [max_tokens] + fallback_tokens

        for attempt, current_max_tokens in enumerate(tokens_to_try):
            attempt_started_at = time.monotonic()
            telemetry_context = self._telemetry_context(
                model=use_model,
                attempt=attempt,
                fallback_attempt_index=_fallback_attempt_index,
                fallback_from=_fallback_from,
                outer_retry_index=_outer_retry_index + continuation_index,
            )
            try:
                if attempt > 0 and generation_tracker is not None:
                    generation_tracker.consume_retry()
                effective_request_timeout = request_timeout
                if request_deadline is not None:
                    remaining = request_deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("AI provider deadline exceeded")
                    effective_request_timeout = min(request_timeout or remaining, remaining)
                if generation_tracker is not None:
                    generation_tracker.assert_before_provider_call()
                    effective_request_timeout = generation_tracker.cap_timeout(effective_request_timeout)
                client = self.require_openai_client()
                if request_deadline is not None or continuation_index:
                    client = client.with_options(max_retries=0)
                extra_params: Dict[str, Any] = _thinking_request_params(use_model, thinking)
                if frequency_penalty > 0:
                    extra_params["frequency_penalty"] = frequency_penalty
                if presence_penalty > 0:
                    extra_params["presence_penalty"] = presence_penalty
                if effective_request_timeout is not None:
                    extra_params["timeout"] = effective_request_timeout
                if response_format is not None:
                    extra_params["response_format"] = response_format
                if generation_tracker is not None:
                    generation_tracker.assert_before_provider_call()
                if stream_callback is not None:
                    if _is_deepseek_v4(use_model):
                        extra_params["stream_options"] = {"include_usage": True}
                    stream = client.chat.completions.create(
                        model=use_model,
                        messages=messages,  # type: ignore[arg-type]
                        temperature=temperature,
                        max_tokens=current_max_tokens,
                        stream=True,
                        **extra_params,
                    )
                    content = ""
                    finish_reason = None
                    usage = None
                    for chunk in stream:
                        choices = getattr(chunk, "choices", None) or []
                        delta = getattr(choices[0], "delta", None) if choices else None
                        chunk_text = getattr(delta, "content", None)
                        if chunk_text is not None:
                            content += chunk_text
                            stream_callback(chunk_text)
                        if choices and choices[0].finish_reason:
                            finish_reason = choices[0].finish_reason
                        chunk_usage = getattr(chunk, "usage", None)
                        if chunk_usage is not None:
                            usage = chunk_usage
                else:
                    response = client.chat.completions.create(
                        model=use_model,
                        messages=messages,  # type: ignore[arg-type]
                        temperature=temperature,
                        max_tokens=current_max_tokens,
                        **extra_params,
                    )
                    usage = getattr(response, "usage", None)
                    finish_reason = response.choices[0].finish_reason
                    content = response.choices[0].message.content or ""

            except Exception as exc:
                emit_model_call(
                    telemetry_context,
                    "failure",
                    attempt_started_at,
                    error=exc,
                    streamed=stream_callback is not None,
                    max_tokens=current_max_tokens,
                    continuation_index=continuation_index,
                )
                if (
                    isinstance(exc, openai.APIError)
                    and attempt + 1 < len(tokens_to_try)
                    and _is_max_tokens_error(str(exc))
                ):
                    continue
                raise

            # Record each physical attempt before recovery or user callbacks.
            error: Optional[Exception] = None
            if finish_reason == "length" or (
                continuation_index and (finish_reason != "stop" or not content.strip())
            ):
                error = AIResponseTruncatedError(current_max_tokens)
            elif finish_reason != "stop":
                error = ValueError("AI response missing a normal finish reason")
            emit_model_call(
                telemetry_context,
                "failure" if error else "success",
                attempt_started_at,
                error=error,
                usage=usage,
                streamed=stream_callback is not None,
                finish_reason=finish_reason,
                output_size=len(content),
                max_tokens=current_max_tokens,
                continuation_index=continuation_index,
            )
            self._emit_usage(usage, use_model, stream_callback is not None, usage_callback)
            if finish_reason in ("length", "content_filter"):
                observe_provider_part(content, finish_reason, generation_tracker, use_model)
            if error is not None and finish_reason != "length":
                raise error
            return CompletionPart(content, finish_reason, current_max_tokens)

        raise RuntimeError("No token limit configured")

    @staticmethod
    def _emit_usage(
        usage: Any,
        model: str,
        streamed: bool,
        callback: Optional[Callable[[AIUsage], None]],
    ) -> None:
        if usage is None:
            return
        telemetry = AIUsage(
            model=model,
            prompt_tokens=_usage_value(usage, "prompt_tokens"),
            completion_tokens=_usage_value(usage, "completion_tokens"),
            total_tokens=_usage_value(usage, "total_tokens"),
            prompt_cache_hit_tokens=_usage_value(usage, "prompt_cache_hit_tokens"),
            prompt_cache_miss_tokens=_usage_value(usage, "prompt_cache_miss_tokens"),
            streamed=streamed,
        )
        if callback is not None:
            callback(telemetry)

    # -------------------- JSON Call --------------------

    def call_json(
        self,
        system_prompt: str,
        user_prompt: str,
        temperature: float = 0.8,
        max_tokens: int = 2000,
        model: Optional[str] = None,
        thinking: Optional[bool] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        allow_truncation_recovery: bool = True,
        request_timeout: Optional[float] = None,
        request_deadline: Optional[float] = None,
        language: str = "zh",
        response_format: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Call AI and parse response as JSON.

        Args:
            system_prompt: System prompt text
            user_prompt: User prompt text
            temperature: Generation temperature
            max_tokens: Maximum tokens to generate
            model: Optional model override
            thinking: Disable thinking for DeepSeek V4 when False
            allow_truncation_recovery: Whether to recover length-truncated output
            language: Language for continuations inside JSON text values

        Returns:
            Parsed JSON dict, or None if extraction fails
        """
        validation_started_at = time.monotonic()
        content = self.call(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            model=model,
            thinking=thinking,
            generation_tracker=generation_tracker,
            _allow_truncation_recovery=allow_truncation_recovery,
            response_format=response_format,
            language=language,
            request_timeout=request_timeout,
            request_deadline=request_deadline,
        )
        parsed = extract_json(content)
        if parsed is None:
            request = current_request_context()
            validation_context = replace(
                self._telemetry_context(
                    model=model or self.model,
                    attempt=0,
                ),
                operation="json_parse",
                phase="validation",
                request_id=request.request_id if request is not None else "untracked",
                operation_id=request.operation_id if request is not None else None,
            )
            emit_model_call(
                validation_context,
                "failure",
                validation_started_at,
                error=ValueError("invalid JSON output"),
                output_size=len(content),
            )
        return parsed

    # -------------------- Retry with Error Feedback --------------------

    def call_with_retry(
        self,
        system_prompt: str,
        user_prompt: str,
        retry_count: int = 3,
        temperature: float = 0.8,
        max_tokens: int = 2000,
        stream_callback: Optional[Callable[[str], None]] = None,
        model: Optional[str] = None,
        language: str = "zh",
        request_timeout: Optional[float] = None,
        thinking: Optional[bool] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        request_deadline: Optional[float] = None,
    ) -> str:
        """
        Call AI with retry and error feedback injection.

        On retry, injects the previous error message into the prompt
        so the model can learn from its mistake and avoid repeating it.

        Args:
            system_prompt: System prompt text
            user_prompt: User prompt text
            retry_count: Number of retries
            temperature: Generation temperature
            max_tokens: Maximum tokens to generate
            stream_callback: Optional streaming callback (only used on first attempt)
            model: Optional model override
            language: Language code for error feedback message
            thinking: Disable thinking for DeepSeek V4 when False

        Returns:
            AI generated text

        Raises:
            ValueError: If all retries fail
        """
        last_error: Optional[str] = None

        for attempt in range(retry_count):
            try:
                prompt = user_prompt
                if attempt > 0 and last_error:
                    if language == "zh":
                        feedback = (
                            f"\n\n【上次生成失败，原因：{last_error}。"
                            f"请避免同样的问题，确保输出格式正确。】"
                        )
                    else:
                        feedback = (
                            f"\n\n[Previous generation failed. Reason: {last_error}. "
                            f"Please avoid the same issue and ensure correct output format.]"
                        )
                    prompt = user_prompt + feedback

                # Only use stream_callback on first attempt
                cb = stream_callback if attempt == 0 else None

                if generation_tracker is not None:
                    generation_tracker.consume("prose")
                return self.call(
                    system_prompt=system_prompt,
                    user_prompt=prompt,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    stream_callback=cb,
                    model=model,
                    request_timeout=request_timeout,
                    request_deadline=request_deadline,
                    thinking=thinking,
                    generation_tracker=generation_tracker,
                    language=language,
                    _outer_retry_index=attempt,
                )

            except GenerationBudgetError:
                raise
            except openai.APIError as e:
                last_error = retry_feedback_message(e)
                if attempt == retry_count - 1:
                    raise ValueError(
                        f"AI call failed after {retry_count} attempts: {last_error}"
                    )
            except Exception as e:
                last_error = retry_feedback_message(e)
                if attempt == retry_count - 1:
                    raise ValueError(
                        f"AI call failed after {retry_count} attempts: {last_error}"
                    )

        raise ValueError("AI call failed after all retries")
