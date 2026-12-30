"""Output truncation detection and recovery.

Inspired by Claude Code's max_output_tokens escalation and multi-turn recovery.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from src.ai.budgets import (
    CallCategory,
    GenerationCallTracker,
    GenerationOperation,
    NarrativeBudget,
    NarrativeKind,
    measure_narrative_length,
)
from src.ai.narrative_body import narrative_body
from src.observability.story_delivery import note_unanchored_replay

logger = logging.getLogger(__name__)

DEFAULT_CONTINUATION_PROMPT_ZH = (
    "请从中断处继续输出，遵守原有格式和篇幅，尽快完成任务。只返回缺失部分，不要重复或解释。"
)
DEFAULT_CONTINUATION_PROMPT_EN = (
    "Continue output from where it was cut off. Finish the original task concisely "
    "in the same format and within its length limit. Do not restart or explain."
)
_ENGLISH_SCENE_ECHO = (
    "\nYour reply MUST start with an exact copy of the last line of the user's message, "
    "even if those words already appear in the saved text. "
    "This short overlap is required to join the fragments."
)
_ENGLISH_PREFIX_RETRY = (
    "\n[MUST] Your last reply could not be joined. Begin this reply by copying the final line "
    "of the user's message character for character, even if it ends a sentence. "
    "Then write the missing text. Do not add a heading, quote or explanation."
)

# ★ 软限制 cap：续写时 max_tokens 升级的上限。
# 比 max_tokens 默认值大，避免续写也立即被截断（陷入死循环）。
# 8k 是 deepseek 推荐的稳定上限，超过有概率触发 rate limit。
DEFAULT_CONTINUATION_MAX_TOKENS_CAP = 8000

# ★ 续写时 max_tokens 的放大倍数。
# 第一次续写用 1.5x（避免续写也被同样截断），后续轮次用同一值（保持稳定）。
DEFAULT_CONTINUATION_GROWTH_FACTOR = 1.5

# Include earlier exchanges so the writer can see which story and dialogue
# requirements have already been satisfied. Keep structured tasks separate.
PROSE_EXCERPT_CHARS = 8_000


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


_STORY_FIELD = re.compile(r'^\s*\{\s*"story_continuation"\s*:\s*"')


def _story_anchor(text: str, language: str) -> str:
    """Replay a JSON envelope only when there are no preceding fields to rewrite."""
    field = _STORY_FIELD.match(text)
    if not field or _json_value_tail(text) != text[field.end() :]:
        return ""
    # Never ask the model to repeat a preceding paragraph or half an escape.
    value = text[field.end() :]
    # At a paragraph break the separator itself belongs to the saved prefix.
    body = re.sub(r"(?:\\n|\\r|\s)+\Z", "", value)
    separator = value[len(body) :]
    line = body.rsplit(r"\n", 1)[-1]
    if language == "zh":
        return line[-12:] + separator if line and "\\" not in line[-12:] else ""
    prefixes = _english_prefixes(line, language)
    return prefixes[0] + separator if prefixes else ""


def _tracks_story_length(budget: NarrativeBudget) -> bool:
    if budget.kind == NarrativeKind.ROUND:
        return budget.operation in {GenerationOperation.GENERATE, GenerationOperation.REGENERATE}
    return budget.kind in {NarrativeKind.OPENING, NarrativeKind.CONTINUATION}


def _chinese_prose_anchor(text: str, budget: Optional[NarrativeBudget]) -> str:
    if budget and budget.language == "zh" and _tracks_story_length(budget):
        # A comma or sentence mark can be the cut too. Ask for the
        # same six characters there, so a paragraph replay can be verified.
        tail = text[-6:]
        if re.fullmatch(r"\S{4}(?:\S[\u4e00-\u9fff]|[\u4e00-\u9fff][，。；：！？、…])", tail):
            return tail
    return ""


def _replayed_prose_suffix(
    previous: str, part: str, anchor: str, *, whole_words: bool = False
) -> Optional[str]:
    """Accept a replay from an earlier sentence only if it matches through the cut."""
    # The prompt supplies up to one prose excerpt followed by the echo.
    # Try only positions where the requested echo actually ends, longest first.
    limit = min(PROSE_EXCERPT_CHARS + len(anchor), len(part), len(previous))
    while (start := part.rfind(anchor, 0, limit)) >= 0:
        size = start + len(anchor)
        limit = size - 1
        if whole_words and size < len(previous) and not previous[-size - 1].isspace():
            continue
        if previous.endswith(part[:size]):
            return part[size:]
    return None


def _recovery_suffix(
    previous: str, part: str, language: str, budget: Optional[NarrativeBudget]
) -> Optional[str]:
    anchor = _story_anchor(previous, language)
    if anchor:
        field = _STORY_FIELD.match(part)
        if field:
            # Whitespace around the first key may change, never the saved text.
            value = part[field.end() :]
            for echo in (_STORY_FIELD.sub("", previous, count=1), anchor):
                if value.startswith(echo):
                    return value[len(echo) :]
            return None
        if part.startswith(anchor):
            return part[len(anchor) :]
        if part.lstrip().startswith(("{", "[", "```")):
            return None
    prose_anchor = _chinese_prose_anchor(previous, budget)
    if prose_anchor:
        label = re.match(r"^\s*(?:（接上文）|\(接上文\))\s*", part)
        rest = part[label.end() :] if label else part
        suffix = _replayed_prose_suffix(previous, rest, prose_anchor)
        if suffix is not None:
            return suffix
        # A partial echo such as "像是" could also be intentional repetition.
        # Ask again within the same budget instead of guessing at a deletion.
        if label or any(previous.endswith(rest[:n]) for n in range(2, len(prose_anchor))):
            return None
    prefixes = _english_prefixes(previous, language)
    if (
        budget and _tracks_story_length(budget)
        and not anchor and not prose_anchor and not prefixes and previous.strip()
    ):
        # An intentional refrain and a restart can be identical. Never trim on this signal.
        note_unanchored_replay(part.startswith(previous))
    if budget and _tracks_story_length(budget) and len(prefixes) == 1:
        suffix = _replayed_prose_suffix(previous, part.lstrip(), prefixes[0], whole_words=True)
        if suffix is not None:
            return suffix
    return _confirmed_suffix(part, prefixes)


def _invalid_json_join(text: str) -> bool:
    """A normal JSON parser silently uses the last copy of a repeated key."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, count=1, flags=re.I).removesuffix("```")
    if not text.startswith(("{", "[")):
        return False
    duplicate = False

    def check(pairs: list[tuple[str, Any]]) -> None:
        nonlocal duplicate
        if len(dict(pairs)) != len(pairs):
            duplicate = True

    try:
        json.loads(text, object_pairs_hook=check)
    except json.JSONDecodeError:
        # The first-field replay promises a complete object. Other formats
        # (including bracketed prose) keep their caller's parsing policy.
        return _STORY_FIELD.match(text) is not None
    return duplicate


def _prose_progress(text: str, budget: Optional[NarrativeBudget]) -> str:
    """Count all saved prose before shortening the excerpt for the prompt."""
    if budget is None or not _tracks_story_length(budget):
        return ""
    used = measure_narrative_length(text, budget.language)
    remaining = budget.length.target_max - used
    needed = budget.length.target_min - used
    if budget.kind == NarrativeKind.ROUND:
        if budget.language == "zh":
            if needed <= 0:
                return (
                    f"\n[MUST] 全文已写{used}字，本篇故事的篇幅已达标。"
                    "只补完原定结尾，最多两句，收好引号就停。不要另起场景或对话。"
                )
            return (
                f"\n[MUST] 篇幅和对话要求针对整篇故事，已写{used}字。"
                f"接着当前场景再写{needed}至{remaining}字，尽量靠近下限，收好引号并完成原定结尾。"
                "不要重写已有情节或引入名单外人物。"
            )
        if needed <= 0:
            return (
                f"\n[MUST] With {used} words already saved, the minimum story length is met."
                " Preserve required sections and the specified ending. Close the current scene"
                " in at most two sentences and stop. Do not begin another scene or exchange."
            )
        return (
            f"\n[MUST] The length and dialogue goals cover the whole story. You have written {used} words."
            f" Write {needed} to {remaining} more words, aiming near the lower bound."
            " Finish the required ending, close any open quotation and stop. Stay within the original cast."
        )
    opening = budget.kind == NarrativeKind.OPENING
    if budget.language == "zh":
        scene = "开场" if opening else "选择结果"
        saved = f"\n[MUST] {scene}已写{used}字。"
        if needed <= 0:
            limit = ""
            if opening:
                limit = f"除回显外最多再写{remaining}字。" if remaining > 0 else "已达上限，不要扩写。"
            return saved + "篇幅已达标。只收完当前句就停，补齐标点。" + limit + "不加新段落、情节或对白。"
        return (
            saved + f"篇幅和对话要求针对全文。再写约{needed}字，最多再写{remaining}字。"
            "完成原有场景并收尾，不另起一轮对话。"
        )
    scene = "opening" if opening else "choice scene"
    saved = f"\n[MUST] The {scene} has {used} words already saved."
    if needed <= 0:
        limit = ""
        if opening:
            limit = (
                f" Beyond any repeated text, write at most {remaining} new word{'s' if remaining != 1 else ''}."
                if remaining > 0 else " The opening is already at the limit. Do not expand it."
            )
        return (
            saved + " Finish the current sentence and stop. Only its closing words and punctuation "
            f"are needed.{limit} Do not add another paragraph, event or exchange."
        )
    return (
        saved + f" The length and dialogue goals cover the entire {scene}."
        f" Aim for {needed} more words. End this scene in at most {remaining} more words."
        " Do not start another exchange."
    )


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
        self,
        original_prompt: str,
        partial_response: str,
        language: str = "zh",
        *,
        budget: Optional[NarrativeBudget] = None,
    ) -> str:
        """Build a prompt to continue from truncation point."""
        if not partial_response:
            return original_prompt
        zh = language == "zh"
        label = "上次输出末尾" if zh else "End of previous output"
        instruction = (
            self._config.continuation_prompt_zh if zh else self._config.continuation_prompt_en
        )
        anchor = _story_anchor(partial_response, language)
        if anchor:
            # A bare prose fragment often leaves the quote open or starts a
            # second object for effects. Ask for one complete JSON response.
            excerpt = partial_response[: -len(anchor)][-500:]
            instruction = (
                r"正文前段已经保存。只用最后一段收尾并补全剩余字段。返回符合原格式的完整 JSON，"
                r"引号和换行写成 \" 和 \n。严格以下一行开头，接着写到对象闭合。"
                if zh
                else r"Continue the saved story in one short final paragraph, then include the remaining fields. "
                r"Return one valid JSON object in the original schema. Escape quotes as \" and newlines as \n. "
                r"Start with the exact line below, complete any partial word and finish the JSON."
            )
            return (
                f"{original_prompt}\n\n{label}\n{excerpt}\n\n{instruction}\n"
                '{"story_continuation":"' + anchor
            )
        progress = _prose_progress(partial_response, budget)
        instruction += progress
        excerpt_chars = 500
        if progress:
            excerpt_chars = PROSE_EXCERPT_CHARS
            label = "已完成的正文（已计入篇幅）" if zh else "Story already saved (counts toward length)"
        prefixes = _english_prefixes(partial_response, language)
        # A JSON string can also break on whitespace or in Chinese, where
        # there is no English word overlap. Its closing quote is mandatory.
        inside_value = len(prefixes) > 1 or (
            not prefixes
            and partial_response.lstrip().startswith(("{", "[", "```"))
            and bool(_json_value_tail(partial_response))
        )
        if inside_value:
            instruction += (
                r" 当前位于 JSON 字符串中，正文中的引号和换行必须写成 \" 和 \n。"
                "写完正文后用双引号闭合字符串，后续字段用逗号连接，补全同一份 JSON。不要另起对象。"
                if zh
                else r" Continue inside the open JSON string. Escape quotes as \" and newlines as \n."
                " End the string with a double quote, then a comma before any remaining fields."
                " Close the original JSON. Do not start a separate object."
            )
        prose_anchor = _chinese_prose_anchor(partial_response, budget)
        if prose_anchor:
            partial_response = partial_response[: -len(prose_anchor)]
            instruction += (
                " 从最后一行的原文开始，原样抄这六个字符一次，只补缺失的部分，不加任何标签。\n"
                + prose_anchor
            )
        elif prefixes:
            overlap = prefixes[0]
            # Show the required beginning once. Repeating it in the preceding
            # context encourages a model to skip it and trim the leading space.
            if (
                budget and budget.kind in {NarrativeKind.OPENING, NarrativeKind.CONTINUATION}
                and measure_narrative_length(partial_response, language) >= budget.length.target_min
            ):
                instruction += (
                    " First copy this exact line, then finish that sentence. Output nothing else.\n"
                    + overlap
                )
            else:
                instruction += (
                    " The excerpt above stops BEFORE the next line. Start your answer "
                    "with the exact characters on the last line below, once, then supply "
                    "only the missing suffix. Keep normal word spacing and finish any partial word "
                    "without a space. Do not put a label or opening quote before it.\n" + overlap
                )
            partial_response = partial_response[: -len(overlap)]
        elif not zh:
            instruction += " Return only the missing suffix."
        return f"{original_prompt}\n\n{label}\n{partial_response[-excerpt_chars:]}\n\n{instruction}"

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
        category: Optional[CallCategory] = None,
        **call_kwargs: Any,
    ) -> str:
        """Append raw fragments until the provider confirms a normal stop.

        The callback issues a single provider request. Only this loop may start
        continuations, and every one is charged to the original operation.
        """
        full_text = partial_response
        if generation_tracker is not None:
            category = category or generation_tracker.last_category
        # The same tracker can also be used for validation or custom-choice
        # JSON. Neither is a scene, even when charged to the prose allowance.
        budget = (
            generation_tracker.budget
            if generation_tracker
            and category == "prose"
            and not full_text.lstrip().startswith(("{", "[", "```", "<"))
            else None
        )
        limit = self._compute_continuation_max_tokens(call_kwargs.pop("max_tokens", None))
        call_kwargs.pop("stream_callback", None)
        recovery_scope = (
            generation_tracker.recovery_scope() if generation_tracker is not None else nullcontext()
        )
        retry_hint = ""
        with recovery_scope:
            for index in range(1, self._config.max_continuations + 1):
                if generation_tracker is not None:
                    generation_tracker.consume_retry(category)
                logger.info(
                    "Truncation recovery: continuation attempt %d/%d (max_tokens=%s)",
                    index,
                    self._config.max_continuations,
                    limit,
                )
                # The joining rule belongs here. Never promote model text to a system message.
                join_hint = retry_hint
                if (
                    not join_hint
                    and budget and budget.kind in {NarrativeKind.OPENING, NarrativeKind.CONTINUATION}
                    and _english_prefixes(full_text, language)
                ):
                    join_hint = _ENGLISH_SCENE_ECHO
                part = client_call(
                    system_prompt=system_prompt + _prose_progress(full_text, budget) + join_hint,
                    user_prompt=self.build_continuation_prompt(
                        original_prompt,
                        full_text,
                        language,
                        budget=budget,
                    ),
                    max_tokens=limit,
                    continuation_index=index,
                    **call_kwargs,
                )
                if not part.text.strip() or part.finish_reason not in {"length", "stop"}:
                    raise AIResponseTruncatedError(part.max_tokens)
                fragment = part.text
                if budget and _tracks_story_length(budget):
                    fragment = narrative_body(fragment, "story_continuation", fragment=True)
                    if not fragment:
                        raise AIResponseTruncatedError(part.max_tokens)
                suffix = _recovery_suffix(full_text, fragment, language, budget)
                if suffix is None:
                    logger.warning("Ambiguous continuation without requested overlap")
                    # After a sentence boundary the model may keep skipping
                    # the echo. Clarify it without promoting prose to system text.
                    if len(_english_prefixes(full_text, language)) == 1:
                        retry_hint = _ENGLISH_PREFIX_RETRY
                    continue
                if not suffix.strip():
                    # A cut inside the requested echo left no new text. Keep
                    # the same draft, charging the next attempt as usual.
                    if part.finish_reason == "length":
                        continue
                    # A writer may copy the requested overlap (or a longer
                    # passage ending there) and stop. The draft is still cut.
                    # Retry from the same boundary within the original limits.
                    if budget and _tracks_story_length(budget):
                        retry_hint = (
                            "\n[MUST] 上次只重复了已保存的正文。原样抄写最后一行一次，"
                            "然后补上缺失的文字或标点，不要仅返回原文。"
                            if language == "zh"
                            else "\n[MUST] You only repeated saved text. Copy the last line once, "
                            "then add the missing words or closing punctuation. Do not stop after the copy."
                        )
                        continue
                    raise AIResponseTruncatedError(part.max_tokens)
                if part.finish_reason == "stop" and _invalid_json_join(full_text + suffix):
                    logger.warning("Discarding invalid JSON continuation")
                    continue
                full_text += suffix
                retry_hint = ""
                if part.finish_reason == "stop":
                    return full_text

        raise AIResponseTruncatedError(limit)
