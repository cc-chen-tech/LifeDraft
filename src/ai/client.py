"""Unified AI calling abstraction layer.

All AI services depend on this client instead of directly accessing
OpenAI SDK or private methods. This ensures:
1. Single point of control for all AI calls
2. Consistent error handling and retry logic
3. Error feedback injection on retries (building-agents best practice)
4. Easy to swap underlying provider
"""

import json
import logging
import re
import threading
import time
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Callable, Dict, Iterator, List, Optional

import openai

from config.feature_flags import get_feature
from config.settings import settings
from src.ai.budgets import GenerationBudgetError, GenerationBudgetExceeded, GenerationCallTracker
from src.ai.model_fallback import ModelFallbackConfig
from src.ai.provider_attempts import (
    AIResponseRefusedError as AIResponseRefusedError,
    AuxiliaryBudget,
    ProviderAttempts,
    ProviderWindow,
    provider_http_client,
    retry_delay,
)
from src.ai.truncation_recovery import (
    AIResponseTruncatedError as AIResponseTruncatedError,
    CompletionPart,
    TruncationRecovery,
)
from src.ai.utils import extract_json
from src.observability.model_telemetry import (
    ModelCallContext,
    ProviderUsage,
    emit_model_call,
    retry_feedback_message,
    sanitize_error_message,
)
from src.observability.request_context import current_request_context
from src.observability.story_policy_shadow import observe_provider_part

logger = logging.getLogger(__name__)

# ★ max_tokens 自动降级配置
MAX_TOKENS_FALLBACK_LEVELS = [8000, 6000, 4000]  # 降级序列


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


def _is_deepseek_v4(model: str) -> bool:
    return model.strip().lower().startswith("deepseek-v4-")


def _is_max_tokens_error(error: BaseException) -> bool:
    """Only a rejected parameter can justify reducing the output allowance."""
    if (
        not isinstance(error, openai.APIStatusError)
        or error.status_code not in (400, 422)
        or error.response.headers.get("x-should-retry") == "false"
    ):
        return False
    error_message = str(error)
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


class InvalidResponseEnvelope(ValueError):
    """A successful HTTP response was not a chat completion."""


class InvalidResponseMessage(ValueError):
    """The provider returned a choice without a usable assistant message."""


class InvalidResponseEmptyText(InvalidResponseMessage):
    """The provider returned no usable text at the start of an answer."""


class _FilteredContinuationError(AIResponseTruncatedError, AIResponseRefusedError):
    """The original draft remains truncated, but the refusal must stop all retries."""


@dataclass
class _Completion:
    response: Any = field(repr=False)
    model: str
    max_tokens: int
    window: ProviderWindow
    output_size: int = 0
    finish_reason: Optional[str] = None
    usage: ProviderUsage = field(default_factory=ProviderUsage)
    error: Optional[Exception] = None

    def terminal_error(self, *, has_text: bool, continuation: bool = False) -> Optional[Exception]:
        # A continuation requires an actual prefix. Empty success is
        # neither a story nor permission to publish a detached suffix.
        if not continuation and self.finish_reason in ("stop", "length") and not has_text:
            return InvalidResponseEmptyText("Invalid response: empty output")
        if continuation and self.finish_reason == "content_filter":
            return _FilteredContinuationError(self.max_tokens)
        if self.finish_reason == "length" or (continuation and (self.finish_reason != "stop" or not has_text)):
            return AIResponseTruncatedError(self.max_tokens)
        if self.finish_reason != "stop":
            error = AIResponseRefusedError if self.finish_reason == "content_filter" else InvalidResponseMessage
            return error("AI response missing a normal finish reason")
        return None

    def chunks(self, *, raw: bool = False) -> Iterator[Any]:
        has_text = False
        refused = filtered = False
        try:
            for chunk in self.response:
                self.window.remaining()
                self.usage.record(getattr(chunk, "usage", None))
                choices = getattr(chunk, "choices", None)
                if choices:
                    if not isinstance(choices, list) or choices[0] is None:
                        raise InvalidResponseEnvelope("Invalid response choices")
                    choice = choices[0]
                    delta = getattr(choice, "delta", None)
                    reason = getattr(choice, "finish_reason", None)
                    value = getattr(delta, "content", None)
                    # Remember refusal before inspecting a possibly malformed
                    # delta or a conflicting terminal frame.
                    refused = refused or bool(getattr(delta, "refusal", None))
                    filtered = filtered or reason == "content_filter"
                    # Never turn a filtered or truncated stream into a successful
                    # one on a second stop. Save terminal evidence before parsing.
                    if self.finish_reason and (value or (reason and reason != self.finish_reason)):
                        raise InvalidResponseMessage("Invalid response after finish")
                    if reason:
                        self.finish_reason = reason
                    if delta is None:
                        # Terminal frames and separate moderation annotations need
                        # not carry text. Other empty choices are malformed.
                        if not reason and not isinstance(
                            getattr(choice, "content_filter_results", None), dict
                        ):
                            raise InvalidResponseMessage("Invalid response delta")
                    elif not hasattr(delta, "content") or (
                        value is not None and not isinstance(value, str)
                    ):
                        raise InvalidResponseMessage("Invalid response delta")
                    self.output_size += len(value or "")
                    if raw and not has_text and value:
                        has_text = not value.isspace()
                if raw or not (refused or filtered):
                    yield chunk
        except (InvalidResponseMessage, InvalidResponseEnvelope, json.JSONDecodeError) as exc:
            if isinstance(exc, json.JSONDecodeError):
                error = AIResponseRefusedError if refused or filtered else InvalidResponseEnvelope
                raise error("Invalid response stream JSON") from None
            if refused or filtered:
                raise AIResponseRefusedError(str(exc)) from None
            raise
        except (GenerationBudgetError, CancelledError, TimeoutError):
            raise
        except Exception:
            # The SDK may raise while draining usage after a refusal. Retrying
            # on that later transport error would resubmit the refused request.
            if refused or filtered:
                raise AIResponseRefusedError("AI provider refused the request") from None
            raise
        self.window.remaining()
        # Drain usage-only frames while withholding all refused output.
        if refused and not raw:
            raise AIResponseRefusedError("AI provider refused the request")
        if raw:
            # A raw caller owns all frames, including stop and usage. Only
            # classify the attempt after exhaustion, without replay or repair.
            self.error = self.terminal_error(has_text=has_text)


class AIClient:
    """Base AI calling abstraction. All AI services depend on this."""

    # C-04: 并发限制，最多5个并发AI调用
    _semaphore = threading.Semaphore(5)

    @staticmethod
    def _telemetry_context(
        *,
        model: str,
        attempt: int,
        fallback_from: Optional[str] = None,
    ) -> ModelCallContext:
        request = current_request_context()
        return ModelCallContext(
            request_id=request.request_id if request is not None else "untracked",
            operation_id=request.operation_id if request is not None else None,
            feature=(
                request.feature if request is not None and request.feature else "text_generation"
            ),
            operation=(
                request.operation
                if request is not None and request.operation
                else "chat_completion"
            ),
            phase="provider",
            provider="openai-compatible",
            model=model,
            attempt=attempt + 1,
            retry_index=attempt,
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

        # Budgeted calls must not follow redirects or retry inside the SDK.
        self.client = openai.OpenAI(
            **client_kwargs,
            http_client=provider_http_client(),
            max_retries=0,
        )

    def require_openai_client(self) -> openai.OpenAI:
        """Return the OpenAI client, or fail when an AI call is actually requested."""
        if self.client is None:
            raise ValueError("OpenAI API key is required")
        return self.client

    @contextmanager
    def _completion(
        self,
        *,
        attempts: ProviderAttempts,
        generation_tracker: Optional[GenerationCallTracker],
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int,
        thinking: Optional[bool],
        streamed: bool,
        request_timeout: Optional[float],
        request_deadline: Optional[float] = None,
        continuation_index: int = 0,
        **options: Any,
    ) -> Iterator[_Completion]:
        """Account for each HTTP attempt, including retries before a stream opens."""
        deadline = request_deadline
        if request_timeout is not None:
            absolute = attempts.started_at + request_timeout
            deadline = absolute if deadline is None else min(absolute, deadline)
        auxiliary = AuxiliaryBudget.auxiliary(attempts) if generation_tracker is None else None
        if auxiliary is not None and auxiliary.deadline is not None:
            deadline = min(deadline, auxiliary.deadline) if deadline is not None else auxiliary.deadline
        owner = auxiliary.tracker if auxiliary else generation_tracker
        window = ProviderWindow(
            owner, deadline,
            allow_redirect=owner is None and deadline is None and attempts.limit is None,
        )
        if generation_tracker is not None and (attempts.category is None or continuation_index):
            attempts.category = generation_tracker.take_provider_category()
        # A continuation starts a new completion after a successful HTTP request.
        # It must consume the same explicit allowance as retries and model switches.
        if attempts.limit is not None and attempts.sent >= attempts.limit:
            raise GenerationBudgetExceeded("Provider attempt allowance exhausted")
        category = attempts.category or "prose"
        client = self.require_openai_client()
        # The caller may supply an SDK instance configured with its own retries.
        sdk_retries = getattr(client, "max_retries", 0)
        if isinstance(sdk_retries, int) and sdk_retries:
            client = client.with_options(max_retries=0)

        config = ModelFallbackConfig(
            primary_model=attempts.model,
            fallback_models=[m for m in _DEFAULT_FALLBACK_MODELS if m != attempts.model],
        )
        fallback = iter(config.fallback_models[: config.max_fallback_attempts - 1])
        tokens = iter(t for t in MAX_TOKENS_FALLBACK_LEVELS if t < max_tokens)
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        while True:
            model = attempts.model
            params = {**options, **_thinking_request_params(model, thinking)}
            if streamed:
                params["stream"] = True
                if _is_deepseek_v4(model):
                    params["stream_options"] = {"include_usage": True}
            context = self._telemetry_context(
                model=model,
                attempt=auxiliary.sent if auxiliary else attempts.sent,
                fallback_from=attempts.fallback_from,
            )
            delay: Optional[float] = None
            with window.slot(self._semaphore, category if generation_tracker else None):
                # Queuing and continuation can outlive the requesting save. Check
                # this call's owner before counting or dispatching any request.
                if attempts.is_current is not None and not attempts.is_current():
                    raise GenerationBudgetError("Provider request is no longer current")
                timeout = window.timeout(request_timeout)
                if timeout is not None:
                    params["timeout"] = timeout
                current_max_tokens = max_tokens
                if generation_tracker is not None:
                    generation_tracker.consume(category, dispatched=True)
                started_at = time.monotonic()
                attempts.sent += 1
                if auxiliary:
                    auxiliary.sent += 1
                completion = None
                error: Optional[BaseException] = None
                try:
                    try:
                        with window.sending():
                            response = client.chat.completions.create(
                                model=model,
                                messages=messages,  # type: ignore[arg-type]
                                temperature=temperature,
                                max_tokens=current_max_tokens,
                                **params,
                            )
                    except json.JSONDecodeError:
                        # A malformed 200 response is not story text or a transport retry.
                        raise InvalidResponseEnvelope("Invalid response JSON") from None
                    completion = _Completion(response, model, max_tokens, window)
                    window.remaining()
                    yield completion
                    error = completion.error
                    return
                except BaseException as exc:
                    error = exc
                    if window.rejected is not None:
                        attempts.sent -= 1
                        if auxiliary:
                            auxiliary.sent -= 1
                        if generation_tracker is not None:
                            generation_tracker.release_unsent(category)
                        raise window.rejected from None
                    token_error = _is_max_tokens_error(exc)
                    if isinstance(exc, openai.APIError):
                        # Service loggers and feedback prompts must never receive
                        # an upstream message that might echo the story.
                        exc.message = sanitize_error_message(exc)
                        exc.args = (exc.message,)
                        exc.body = exc.code = exc.param = exc.type = None
                        # A deadline-bound caller may negotiate only in a later
                        # reservation. Retain our classification, never upstream text.
                        if token_error and request_deadline is not None:
                            exc.code = "invalid_max_tokens"
                    if isinstance(exc, openai.APIConnectionError):
                        # A deadline raised by the HTTP hooks can be wrapped by
                        # the SDK. Preserve the aggregate timeout classification.
                        try:
                            window.remaining()
                        except (GenerationBudgetError, TimeoutError) as expired:
                            error = expired
                            raise
                    if completion is not None or request_deadline is not None:
                        raise
                    if attempts.limit is not None and attempts.sent >= attempts.limit:
                        raise
                    if token_error:
                        reduced = next(tokens, None)
                        if reduced is None:
                            raise
                        max_tokens = reduced
                        continue
                    if continuation_index or attempts.sent >= (attempts.limit or 3):
                        raise
                    delay = retry_delay(exc, attempts.sent - 1)
                    if delay is None or delay > 60:
                        raise
                    if (
                        get_feature("model_fallback")
                        and getattr(exc, "status_code", None) in config.retry_on_status_codes
                    ):
                        replacement = next(fallback, None)
                        if replacement is None:
                            raise
                        attempts.fallback_from = model
                        attempts.model = replacement
                finally:
                    if window.rejected is None:
                        emit_model_call(
                            context,
                            "failure" if error is not None else "success",
                            started_at,
                            error=error,
                            usage=completion.usage.counts if completion else None,
                            streamed=streamed,
                            finish_reason=completion.finish_reason if completion else None,
                            output_size=completion.output_size if completion else None,
                            max_tokens=current_max_tokens,
                            continuation_index=continuation_index,
                            budget_category="auxiliary" if auxiliary else attempts.category,
                        )
                    if streamed and completion is not None:
                        close = getattr(completion.response, "close", None)
                        if close is not None:
                            close()
            if generation_tracker is not None:
                generation_tracker.assert_available(category)
            if delay is not None:
                window.backoff(delay)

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
        """Open eagerly so callers can handle an outage before showing any text."""

        def iter_with_telemetry() -> Iterator[Any]:
            with self._completion(
                attempts=ProviderAttempts(model or self.model),
                generation_tracker=generation_tracker,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                temperature=temperature,
                max_tokens=max_tokens,
                thinking=thinking,
                streamed=True,
                request_timeout=request_timeout,
            ) as completion:
                # Prime the generator so even close() before the first chunk
                # releases the provider slot and records cancellation.
                yield None
                yield from completion.chunks(raw=True)

        stream = iter_with_telemetry()
        next(stream)
        return stream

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
        _attempts: Optional[ProviderAttempts] = None,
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
            system_prompt,
            user_prompt=user_prompt,
            narrative_budget=generation_tracker.budget if generation_tracker else None,
        )
        if e2e_response is not None:
            if stream_callback is not None:
                stream_callback(e2e_response)
            return e2e_response

        # Keep model choice and attempt numbering across all fragments.
        attempts = _attempts or ProviderAttempts(model or self.model)
        request_part = partial(
            self._request_part,
            attempts=attempts,
            temperature=temperature,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            request_timeout=request_timeout,
            request_deadline=request_deadline,
            usage_callback=usage_callback,
            thinking=thinking,
            generation_tracker=generation_tracker,
        )
        # A continuation can start inside a JSON string or an array.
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
            category=attempts.category,
            language=language,
            generation_tracker=generation_tracker,
        )
        if stream_callback is not None:
            stream_callback(text[len(first.text) :])
        return text.strip()

    def _request_part(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        attempts: ProviderAttempts,
        temperature: float,
        max_tokens: int,
        frequency_penalty: float,
        presence_penalty: float,
        request_timeout: Optional[float],
        request_deadline: Optional[float],
        usage_callback: Optional[Callable[[AIUsage], None]],
        thinking: Optional[bool],
        generation_tracker: Optional[GenerationCallTracker],
        stream_callback: Optional[Callable[[str], None]] = None,
        response_format: Optional[Dict[str, Any]] = None,
        continuation_index: int = 0,
    ) -> CompletionPart:
        """Request one part, preserving finish reason and boundary whitespace."""
        options: Dict[str, Any] = {}
        if frequency_penalty > 0:
            options["frequency_penalty"] = frequency_penalty
        if presence_penalty > 0:
            options["presence_penalty"] = presence_penalty
        if response_format is not None:
            options["response_format"] = response_format
        streamed = stream_callback is not None
        with self._completion(
            attempts=attempts,
            generation_tracker=generation_tracker,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            temperature=temperature,
            max_tokens=max_tokens,
            thinking=thinking,
            streamed=streamed,
            request_timeout=request_timeout,
            request_deadline=request_deadline,
            continuation_index=continuation_index,
            **options,
        ) as part:
            if stream_callback is not None:
                content = ""
                for chunk in part.chunks():
                    choices = getattr(chunk, "choices", None) or []
                    delta = getattr(choices[0], "delta", None) if choices else None
                    chunk_text = getattr(delta, "content", None)
                    if chunk_text is not None:
                        content += chunk_text
                        attempts.published = True
                        stream_callback(chunk_text)
            else:
                part.usage.record(getattr(part.response, "usage", None))
                # The SDK can return plain text, or a partial completion for a
                # 200 error envelope. Keep any usage but never publish the body.
                choices = getattr(part.response, "choices", None)
                if not isinstance(choices, list) or not choices or choices[0] is None:
                    raise InvalidResponseEnvelope("Invalid response choices")
                choice = choices[0]
                part.finish_reason = getattr(choice, "finish_reason", None)
                message = getattr(choice, "message", None)
                value = getattr(message, "content", None)
                if part.finish_reason == "content_filter":
                    # A filtered completion may omit the whole message. Keep
                    # its terminal reason for telemetry and the refusal decision.
                    content = value if isinstance(value, str) else ""
                elif getattr(message, "refusal", None):
                    raise AIResponseRefusedError("AI provider refused the request")
                elif not hasattr(message, "content") or (value is not None and not isinstance(value, str)):
                    raise InvalidResponseMessage("Invalid response message")
                else:
                    content = value or ""
                part.output_size = len(content)

            part.error = part.terminal_error(
                has_text=bool(content.strip()), continuation=bool(continuation_index)
            )
            if isinstance(part.error, InvalidResponseEmptyText):
                raise part.error

        self._emit_usage(part.usage.counts, part.model, streamed, usage_callback)
        if part.finish_reason in ("length", "content_filter"):
            observe_provider_part(
                content, part.finish_reason, generation_tracker, part.model, attempts.category
            )
        if part.error is not None and part.finish_reason != "length":
            raise part.error
        return CompletionPart(content, part.finish_reason, part.max_tokens)

    @staticmethod
    def _emit_usage(
        usage: Optional[Dict[str, int]],
        model: str,
        streamed: bool,
        callback: Optional[Callable[[AIUsage], None]],
    ) -> None:
        if usage is None:
            return
        telemetry = AIUsage(
            model=model,
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
            total_tokens=usage.get("total_tokens"),
            prompt_cache_hit_tokens=usage.get("prompt_cache_hit_tokens"),
            prompt_cache_miss_tokens=usage.get("prompt_cache_miss_tokens"),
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
            response_format: Opt into a structured provider response with strict finish checks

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

        attempts = ProviderAttempts(model or self.model, limit=retry_count)
        if generation_tracker is not None:
            attempts.category = generation_tracker.take_provider_category()
            generation_tracker.assert_available(attempts.category)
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
                    _attempts=attempts,
                )

            except (GenerationBudgetError, CancelledError, TimeoutError, AIResponseRefusedError):
                raise
            except (openai.APIStatusError, openai.APIConnectionError) as e:
                # The transport has already exhausted its bounded retry policy.
                raise ValueError(
                    f"AI call failed after {attempts.sent} attempts: {sanitize_error_message(e)}"
                ) from e
            except Exception as e:
                if attempts.published or not attempts.sent:
                    raise
                last_error = retry_feedback_message(e)
                if attempts.sent >= retry_count or attempt == retry_count - 1:
                    raise ValueError(f"AI call failed after {retry_count} attempts: {last_error}")

        raise ValueError("AI call failed after all retries")
