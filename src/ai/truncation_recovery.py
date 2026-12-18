"""Output truncation detection and recovery.

Inspired by Claude Code's max_output_tokens escalation and multi-turn recovery.
"""

from __future__ import annotations

import logging
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from src.ai.budgets import GenerationCallTracker

logger = logging.getLogger(__name__)

DEFAULT_CONTINUATION_PROMPT_ZH = (
    "请从中断处继续输出，遵守原有格式和篇幅，尽快完成任务。只返回缺失部分，不要重复或解释。"
)
DEFAULT_CONTINUATION_PROMPT_EN = (
    "Continue output from where it was cut off. Finish the original task concisely "
    "in the same format and within its length limit. Do not restart or explain."
)

# ★ 软限制 cap：续写时 max_tokens 升级的上限。
# 比 max_tokens 默认值大，避免续写也立即被截断（陷入死循环）。
# 8k 是 deepseek 推荐的稳定上限，超过有概率触发 rate limit。
DEFAULT_CONTINUATION_MAX_TOKENS_CAP = 8000

# ★ 续写时 max_tokens 的放大倍数。
# 第一次续写用 1.5x（避免续写也被同样截断），后续轮次用同一值（保持稳定）。
DEFAULT_CONTINUATION_GROWTH_FACTOR = 1.5


class AIResponseTruncatedError(RuntimeError):
    """The provider stopped at the output-token limit without complete output."""

    category = "truncated"

    def __init__(self, max_tokens: int):
        self.max_tokens = max_tokens
        super().__init__(f"AI response truncated at max_tokens={max_tokens}")


@dataclass(frozen=True)
class CompletionPart:
    """One provider response before trimming, parsing or recovery."""

    text: str = field(repr=False)
    finish_reason: Optional[str]
    max_tokens: int


def _json_value_tail(text: str) -> str:
    """Return raw text inside a cut string value, never a key or JSON syntax."""
    containers: list[str] = []
    # Skip complete quoted tokens (including escaped quotes) in one pass.
    # Only an unmatched quote can start the value that needs continuation.
    for match in re.finditer(r'"(?:[^"\\]|\\.)*"|[{}\[\]"]', text):
        symbol = match[0]
        if symbol in ("{", "["):
            containers.append(symbol)
        elif symbol in ("}", "]"):
            if not containers:
                return ""
            containers.pop()
        elif symbol == '"':
            before = text[: match.start()].rstrip()
            if not containers or (containers[-1] == "{" and not before.endswith(":")):
                return ""
            if re.search(r'"(?:\w+_)?id"\s*:$', before, re.IGNORECASE):
                return ""
            value = text[match.end() :]
            # Keep a split escape sequence byte-for-byte, including Unicode.
            if re.search(r'\\(?:u[0-9a-fA-F]{0,3})?\Z', value):
                return ""
            return value
    return ""


def _english_prefixes(text: str, language: str) -> tuple[str, ...]:
    """Return the requested overlap first, then exact JSON replays we can verify."""
    if language != "en" or not text or text[-1].isspace():
        return ()
    stripped = text.lstrip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*", "", stripped, count=1, flags=re.I)
        if not stripped.startswith(("{", "[")):
            return ()
    structured = stripped.startswith(("{", "["))
    if structured:
        text = _json_value_tail(stripped)
    elif stripped.startswith("<"):
        return ()
    # Copy up to four words verbatim. The final one may be a partial word.
    match = re.search(r"(?:^|\s)(\S+(?:[ \t]+\S+){0,3})\Z", text[-100:])
    if not match:
        return ()
    overlap = match.group(1)
    if not structured:
        return (overlap,)
    # JSON-oriented models sometimes return the whole document prefix or wrap
    # the requested words in exactly the same fields up to the open quote.
    return overlap, stripped, stripped[: -len(text)] + overlap


def _confirmed_suffix(text: str, prefixes: tuple[str, ...]) -> Optional[str]:
    """Remove only a verified echo. An ambiguous join needs another attempt."""
    if not prefixes:
        return text
    trimmed = text.lstrip()
    for prefix in prefixes:
        if trimmed.startswith(prefix):
            return trimmed[len(prefix) :]
    if len(prefixes) > 1:  # Inside a JSON value.
        if trimmed.startswith(("{", "[", "```")):
            return None  # The model restarted and changed the existing fields.
        if re.match(r'^"\s*(?:[,}\]]|$)', trimmed):
            return text  # A closing quote needs no word boundary.
    # Neither punctuation ("U.S.") nor familiar words ("in" + "side")
    # establish a space. Require explicit whitespace or an exact echo.
    return text if text[0].isspace() else None


@dataclass
class TruncationRecoveryConfig:
    """Configuration for truncation recovery."""

    max_continuations: int = 3
    continuation_prompt_zh: str = DEFAULT_CONTINUATION_PROMPT_ZH
    continuation_prompt_en: str = DEFAULT_CONTINUATION_PROMPT_EN
    continuation_max_tokens_cap: int = DEFAULT_CONTINUATION_MAX_TOKENS_CAP
    continuation_growth_factor: float = DEFAULT_CONTINUATION_GROWTH_FACTOR


class TruncationRecovery:
    """Detects output truncation and automatically continues generation.

    续写时把 max_tokens 提升到原值的 1.5x（封顶到 cap），保证续写不会立即
    被同样的限制再次截断——这是把"硬截断"变成"软限制"的关键。
    """

    def __init__(self, config: Optional[TruncationRecoveryConfig] = None) -> None:
        self._config = config or TruncationRecoveryConfig()

    def detect_truncation(self, response: str, finish_reason: Optional[str]) -> bool:
        """Check if the response was truncated.

        Args:
            response: The generated text
            finish_reason: OpenAI finish_reason field ("stop", "length", etc.)

        Returns:
            True if truncation is detected
        """
        if finish_reason is None:
            return False
        if finish_reason == "length":
            return True
        # Heuristic: response ends with a CJK character but no terminal punctuation
        if response:
            last_char = response.rstrip()[-1:] if response.rstrip() else ""
            terminal_puncts = set("。！？.!?\"'）)】」』\n")
            if last_char and "\u4e00" <= last_char <= "\u9fff" and last_char not in terminal_puncts:
                return True
        return False

    def build_continuation_prompt(
        self, original_prompt: str, partial_response: str, language: str = "zh"
    ) -> str:
        """Build a prompt to continue from truncation point."""
        if not partial_response:
            return original_prompt
        zh = language == "zh"
        label = "上次输出末尾" if zh else "End of previous output"
        instruction = (
            self._config.continuation_prompt_zh if zh else self._config.continuation_prompt_en
        )
        prefixes = _english_prefixes(partial_response, language)
        if prefixes:
            overlap = prefixes[0]
            if len(prefixes) > 1:
                instruction += (
                    " You are continuing inside an open JSON string. Your answer is "
                    "appended there. Finish the string and the remaining JSON fields."
                )
            # Show the required beginning once. Repeating it in the preceding
            # context encourages a model to skip it and trim the leading space.
            partial_response = partial_response[: -len(overlap)]
            instruction += (
                " The excerpt above stops BEFORE the next line. Start your answer "
                "with the exact characters on the last line below, once, then keep "
                "writing. Keep normal word spacing and finish any partial word "
                "without a space. Do not add quotes or labels.\n" + overlap
            )
        elif not zh:
            instruction += " Return only the missing suffix."
        return f"{original_prompt}\n\n{label}\n{partial_response[-500:]}\n\n{instruction}"

    def _compute_continuation_max_tokens(
        self,
        original_max_tokens: Optional[int],
    ) -> int:
        """Compute the max_tokens to use for a continuation call.

        升级原值的 growth_factor 倍，封顶到 cap。如果原值未知或已经超过 cap，
        直接用 cap。
        """
        if original_max_tokens is None:
            return self._config.continuation_max_tokens_cap
        grown = int(original_max_tokens * self._config.continuation_growth_factor)
        # 至少比原值大 256，避免持平
        grown = max(grown, original_max_tokens + 256)
        return min(grown, self._config.continuation_max_tokens_cap)

    def recover(
        self,
        client_call: Callable[..., CompletionPart],
        system_prompt: str,
        original_prompt: str,
        partial_response: str,
        language: str = "zh",
        generation_tracker: Optional[GenerationCallTracker] = None,
        **call_kwargs: Any,
    ) -> str:
        """Append raw fragments until the provider confirms a normal stop.

        The callback issues a single provider request. Only this loop may start
        continuations, and every one is charged to the original operation.
        """
        full_text = partial_response
        limit = self._compute_continuation_max_tokens(call_kwargs.pop("max_tokens", None))
        call_kwargs.pop("stream_callback", None)
        recovery_scope = (
            generation_tracker.recovery_scope() if generation_tracker is not None else nullcontext()
        )
        with recovery_scope:
            for index in range(1, self._config.max_continuations + 1):
                if generation_tracker is not None:
                    generation_tracker.consume_retry()
                logger.info(
                    "Truncation recovery: continuation attempt %d/%d (max_tokens=%s)",
                    index,
                    self._config.max_continuations,
                    limit,
                )
                part = client_call(
                    system_prompt=system_prompt,
                    user_prompt=self.build_continuation_prompt(
                        original_prompt, full_text, language
                    ),
                    max_tokens=limit,
                    continuation_index=index,
                    **call_kwargs,
                )
                if not part.text.strip() or part.finish_reason not in {"length", "stop"}:
                    raise AIResponseTruncatedError(part.max_tokens)
                suffix = _confirmed_suffix(part.text, _english_prefixes(full_text, language))
                if suffix is None:
                    logger.warning("Ambiguous English continuation without requested overlap")
                    continue
                if not suffix.strip():
                    raise AIResponseTruncatedError(part.max_tokens)
                full_text += suffix
                if part.finish_reason == "stop":
                    return full_text

        raise AIResponseTruncatedError(limit)
