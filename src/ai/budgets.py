"""Localized narrative budgets and request-scoped provider call accounting.

Product length, model output tokens, provider calls, and wall-clock deadlines
are deliberately separate.  Callers resolve a budget once at request entry and
share one :class:`GenerationCallTracker` with nested repair/recovery services.
"""

from __future__ import annotations

import math
import re
import threading
import time
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Callable, Iterator, Literal, Optional, Union

ABSOLUTE_MAX_NARRATIVE_CHARS = 32_000
RELATIONSHIP_PERSON_ATTEMPTS = 3


class NarrativeKind(str, Enum):
    OPENING = "opening"
    ROUND = "round"
    CONTINUATION = "continuation"


class GenerationOperation(str, Enum):
    GENERATE = "generate"
    REWRITE = "rewrite"
    REGENERATE = "regenerate"
    COMPRESS = "compress"


LengthUnit = Literal["characters", "words"]
CallCategory = Literal["prose", "validation", "option"]


@dataclass(frozen=True)
class LocalizedLengthBand:
    target_min: int
    target_max: int
    compression_threshold: int
    absolute_max_chars: int
    unit: LengthUnit

    @property
    def revision_target(self) -> int:
        """Leave extra headroom when the writer has already overrun the band."""
        return self.target_min + (self.target_max - self.target_min) // 5


@dataclass(frozen=True)
class NarrativeBudget:
    kind: NarrativeKind
    operation: GenerationOperation
    quality_level: str
    language: str
    length: LocalizedLengthBand
    max_output_tokens: int
    prose_call_limit: int
    validation_call_limit: int
    option_call_limit: int
    total_deadline_seconds: Optional[int]
    option_reply_limit: Optional[int] = None
    listening: bool = False

    @property
    def total_call_limit(self) -> int:
        return (
            self.prose_call_limit + self.validation_call_limit + self.option_call_limit
        )

    def exceeds_absolute_limit(self, text: str) -> bool:
        return len(text) > self.length.absolute_max_chars


@dataclass(frozen=True)
class DisplayBudget:
    option_count: int
    target_min: int
    target_max: int
    repair_threshold: int
    option_call_limit: int
    max_display_lines: int
    unit: LengthUnit


@dataclass(frozen=True)
class InformationBudget:
    summary_kind: str
    target_min: int
    target_max: int
    required_coverage: tuple[str, ...]
    compression_threshold: int
    unit: LengthUnit


@dataclass(frozen=True)
class GenerationBudget:
    """One-release adapter for callers of the former round-only budget API.

    Attributes:
        max_tokens: Recommended (soft) token budget. Truncation beyond this is
            acceptable; the provider and post-processing layers will recover
            rather than hard-fail.
        soft_max_tokens: Hard ceiling only used as a final safety net against
            runaway generation. Defaults to ``2 * max_tokens`` so the soft
            budget has room to grow when the LLM produces a longer-than-expected
            draft, while still bounding worst-case cost and latency.
    """

    level: str
    min_length: int
    max_length: int
    max_tokens: int
    allow_quick_regeneration: bool
    allow_ai_consistency: bool
    expected_min_seconds: int
    expected_seconds: int
    soft_max_tokens: int = 0  # 0 = derive as 2 * max_tokens

    def __post_init__(self) -> None:
        # Soft budget must always be ≥ recommended budget; otherwise the soft
        # limit becomes meaningless.
        if self.soft_max_tokens == 0:
            object.__setattr__(self, "soft_max_tokens", self.max_tokens * 2)
        elif self.soft_max_tokens < self.max_tokens:
            object.__setattr__(self, "soft_max_tokens", self.max_tokens * 2)

    def length_requirement(self, language: str) -> str:
        if _normalized_language(language) == "zh":
            return f"故事应该{self.min_length}-{self.max_length}字"
        return f"Story should be {self.min_length}-{self.max_length} words"

    def progress_expectation(self, language: str) -> str:
        if _normalized_language(language) == "zh":
            return f"通常 {self.expected_min_seconds}-{self.expected_seconds} 秒"
        return f"Usually {self.expected_min_seconds}-{self.expected_seconds} seconds"


class GenerationBudgetError(RuntimeError):
    """Base class for request budget exhaustion."""


class GenerationBudgetExceeded(GenerationBudgetError):
    """A provider call would exceed its category allowance."""


class GenerationDeadlineExceeded(GenerationBudgetError):
    """A provider call would start after the request deadline."""


class RecursiveRecoveryError(GenerationBudgetError):
    """A recovery call attempted to start a nested recovery sequence."""


_ZH_ROUND_BANDS = {
    "fast": (400, 700, 1400),
    "expert": (800, 1400, 2400),
    "master": (1200, 2200, 4000),
}
_EN_ROUND_BANDS = {
    "fast": (250, 450, 900),
    "expert": (500, 900, 1500),
    "master": (800, 1400, 2500),
}
_ZH_KIND_BANDS = {
    NarrativeKind.OPENING: (300, 500, 1000),
    NarrativeKind.CONTINUATION: (400, 700, 1400),
}
_EN_KIND_BANDS = {
    NarrativeKind.OPENING: (200, 350, 700),
    NarrativeKind.CONTINUATION: (250, 450, 900),
}
# fast keeps 4096 output tokens (raised from 2048) so a Chinese daily
# continuation can reach its 1400-char compression threshold without
# truncation. A truncated story fails the constraint harness and leaves no
# fallback draft to promote. The soft ceiling is enforced by
# ``soft_max_tokens`` and the continuation loop in ``TruncationRecovery``.
_ROUND_OUTPUT_TOKENS = {"fast": 4096, "expert": 4096, "master": 4096}
_KIND_OUTPUT_TOKENS = {
    NarrativeKind.OPENING: 1024,
    NarrativeKind.CONTINUATION: 1536,
}
_CALL_LIMITS = {
    # ★ 软化：fast 档从 1 次提到 2 次，给单次失败留一次兜底。
    # 2026-09-05 那次 expert 档 3/3 耗尽，fast 档只有 1 次根本没有任何弹性。
    "fast": (2, 0, 1),
    # Expert needs one initial consistency judgement plus one verification of
    # the targeted repair. These calls are separate from the prose requests.
    # 3 → 5：加 2 次冗余，让 best-of-N 在 3 个原始候选全超长/全质量不足时
    # 仍能继续采样，而不是直接 budget 耗尽。deadline 120s 内 5 次 deepseek
    # 平均 24s 一次，刚好够。API 成本 +67% 但只在软失败路径触发。
    "expert": (5, 2, 2),
    "master": (10, 2, 2),
}
_DEADLINES = {"fast": 60, "expert": 120, "master": 240}
_DISPLAY_SUMMARY_BANDS = {
    "week": {"zh": (80, 160), "en": (50, 100)},
    "month": {"zh": (180, 320), "en": (120, 220)},
    "year": {"zh": (350, 600), "en": (220, 400)},
    "life": {"zh": (500, 900), "en": (320, 600)},
}
_DISPLAY_SUMMARY_ALIASES = {
    "weekly": "week",
    "four_week": "month",
    "monthly": "month",
    "yearly": "year",
    "lifetime": "life",
}
_DISPLAY_SUMMARY_COVERAGE = {
    "week": ("events", "choices", "changes"),
    "month": ("timeline", "turning_points", "choices", "changes"),
    "year": ("timeline", "turning_points", "relationships", "commitments"),
    "life": ("timeline", "turning_points", "relationships", "commitments", "sources"),
}
_EN_WORD_PATTERN = re.compile(r"\b\w+(?:[-'’]\w+)*\b", re.UNICODE)
# Count explicit list markers as formatting, not the numeric facts in prose.
# Chinese punctuation cleanup may have joined numbered lines at "。".
_LIST_PREFIX = re.compile(
    r"(?m)^[ \t]*(?:#{1,6}[ \t]+(\d+)[ \t]*$|(\d+)[.)、][ \t]+)|(?:^|(?<=。))(\d+)。(?=\S)"
)
_LEGACY_GENERATION_BUDGETS = {
    # fast 档 max_tokens 2048 → 4096（与 generation_budget.py 的 _DAILY_BUDGETS
    # 以及 _ROUND_OUTPUT_TOKENS 对齐）。500 字符目标长度需要更大的 token 预算。
    "fast": GenerationBudget("fast", 350, 600, 4096, False, False, 20, 45),
    "expert": GenerationBudget("expert", 800, 1200, 4096, True, True, 45, 90),
    "master": GenerationBudget("master", 1500, 2000, 8192, True, True, 90, 180),
}
_LEGACY_PROMPT_BANDS = {
    NarrativeKind.OPENING: {"zh": (300, 400), "en": (300, 400)},
    NarrativeKind.CONTINUATION: {"zh": (500, 800), "en": (500, 800)},
}


def _normalized_quality(quality_level: str) -> str:
    normalized = str(quality_level or "expert").lower()
    return normalized if normalized in _CALL_LIMITS else "expert"


def _normalized_language(language: str) -> str:
    return "zh" if str(language or "zh").lower().startswith("zh") else "en"


def measure_distinct_narrative_length(text: str, language: str) -> int:
    """Count the first unit and unique adjacent pairs for a whole-draft comparison."""
    # An increasing series of dates or amounts is evidence, even when the
    # punctuation resembles a list. Only strip numbering starting at 0 or 1.
    # A preamble can put item 1 mid-line. Allow the next line to
    # continue the list, but never strip numbers from the preamble.
    first = _LIST_PREFIX.search(text)
    inline_first = first and re.search(r"(?<!\d)1(?:[.)、][ \t]+|。(?=\S))", text[:first.start()])
    expected = 2 if inline_first else 1

    def remove_numbering(match: re.Match[str]) -> str:
        nonlocal expected
        label = match[1] or match[2] or match[3]
        if label in ("0", "1") or label == str(expected):
            expected = int(label) + 1
            return ""
        expected = 1
        return str(match[0])

    text = _LIST_PREFIX.sub(remove_numbering, text)
    if _normalized_language(language) == "zh":
        units = [char for char in text if not char.isspace()]
    else:
        units = _EN_WORD_PATTERN.findall(text.casefold())
    return int(bool(units)) + len(set(zip(units, units[1:])))


def measure_narrative_length(text: str, language: str) -> int:
    """Measure product length without conflating it with model token usage."""
    if _normalized_language(language) == "zh":
        return sum(1 for character in text if not character.isspace())
    return len(_EN_WORD_PATTERN.findall(text))


def resolve_information_budget(summary_kind: str, language: str) -> InformationBudget:
    """Resolve one localized display-summary information budget."""
    normalized_kind = str(summary_kind or "week").strip().lower().replace("-", "_")
    normalized_kind = _DISPLAY_SUMMARY_ALIASES.get(normalized_kind, normalized_kind)
    if normalized_kind not in _DISPLAY_SUMMARY_BANDS:
        raise ValueError(f"unsupported summary kind: {summary_kind}")
    normalized_language = _normalized_language(language)
    target_min, target_max = _DISPLAY_SUMMARY_BANDS[normalized_kind][normalized_language]
    return InformationBudget(
        summary_kind=normalized_kind,
        target_min=target_min,
        target_max=target_max,
        required_coverage=_DISPLAY_SUMMARY_COVERAGE[normalized_kind],
        compression_threshold=target_max,
        unit="characters" if normalized_language == "zh" else "words",
    )


def format_information_budget_requirement(summary_kind: str, language: str) -> str:
    budget = resolve_information_budget(summary_kind, language)
    if budget.unit == "characters":
        return f"总结目标为{budget.target_min}-{budget.target_max}字，必须使用完整句子。"
    return (
        f"Target {budget.target_min}-{budget.target_max} words and use complete sentences."
    )


def measure_option_length(text: str, language: str) -> int:
    """Measure option copy in the same localized units as narrative copy."""
    return measure_narrative_length(text, language)


def resolve_display_budget(
    language: str,
    *,
    option_call_limit: int = 2,
) -> DisplayBudget:
    """Resolve product and rendering limits for one option group."""
    localized_language = _normalized_language(language)
    if localized_language == "zh":
        target_min, target_max, repair_threshold = 8, 24, 40
        unit: LengthUnit = "characters"
    else:
        target_min, target_max, repair_threshold = 3, 12, 16
        unit = "words"
    return DisplayBudget(
        option_count=3,
        target_min=target_min,
        target_max=target_max,
        repair_threshold=repair_threshold,
        option_call_limit=min(2, max(0, option_call_limit)),
        max_display_lines=2,
        unit=unit,
    )


def resolve_narrative_budget(
    kind: Union[NarrativeKind, str],
    operation: Union[GenerationOperation, str],
    quality_level: str,
    language: str,
    *,
    original_length: Optional[int] = None,
    original_story: Optional[str] = None,
    daily_state: Any = None,
) -> NarrativeBudget:
    """Resolve one immutable request budget from orthogonal product inputs."""
    resolved_kind = NarrativeKind(kind)
    resolved_operation = GenerationOperation(operation)
    quality = _normalized_quality(quality_level)
    localized_language = _normalized_language(language)
    unit: LengthUnit = "characters" if localized_language == "zh" else "words"

    listening = False
    if resolved_kind == NarrativeKind.ROUND and daily_state is not None:
        from src.game.daily_chapter_length import daily_chapter_length

        published = original_story if resolved_operation == GenerationOperation.REWRITE else None
        listening = daily_chapter_length(daily_state, language, published_story=published) == "listen"
    if listening:
        # At the measured normal-speed rate this is about ten minutes.
        # Allow output headroom for tokenization, not another provider call.
        target_min, target_max, compression_threshold = 2800, 3200, 3200
        max_output_tokens = 6144
    elif resolved_kind == NarrativeKind.ROUND:
        target_min, target_max, compression_threshold = (
            _ZH_ROUND_BANDS[quality]
            if localized_language == "zh"
            else _EN_ROUND_BANDS[quality]
        )
        max_output_tokens = _ROUND_OUTPUT_TOKENS[quality]
    else:
        kind_bands = _ZH_KIND_BANDS if localized_language == "zh" else _EN_KIND_BANDS
        target_min, target_max, compression_threshold = kind_bands[resolved_kind]
        max_output_tokens = _KIND_OUTPUT_TOKENS[resolved_kind]

    base_band = LocalizedLengthBand(
        target_min=target_min,
        target_max=target_max,
        compression_threshold=compression_threshold,
        absolute_max_chars=ABSOLUTE_MAX_NARRATIVE_CHARS,
        unit=unit,
    )

    if resolved_operation == GenerationOperation.REWRITE:
        if original_story is not None:
            original_length = measure_narrative_length(original_story, language)
        if original_length is None or original_length < 1:
            raise ValueError("original_length must be positive for rewrite budgets")
        rewrite_min = min(math.floor(original_length * 0.8), compression_threshold)
        rewrite_max = min(math.ceil(original_length * 1.2), compression_threshold)
        base_band = replace(
            base_band,
            target_min=max(1, rewrite_min),
            target_max=max(1, rewrite_max),
        )

    prose_calls, validation_calls, option_calls = _CALL_LIMITS[quality]
    return NarrativeBudget(
        kind=resolved_kind,
        operation=resolved_operation,
        quality_level=quality,
        language=localized_language,
        length=base_band,
        max_output_tokens=max_output_tokens,
        prose_call_limit=prose_calls,
        validation_call_limit=validation_calls,
        option_call_limit=option_calls,
        total_deadline_seconds=_DEADLINES[quality],
        listening=listening,
    )


def resolve_daily_round_budget(state: Any, quality_level: str, language: str) -> NarrativeBudget:
    return resolve_narrative_budget(
        NarrativeKind.ROUND, GenerationOperation.GENERATE, quality_level, language, daily_state=state
    )


def round_provider_budget(budget: NarrativeBudget, *, daily: bool = False) -> NarrativeBudget:
    """Bound implicit option delivery at the legacy display allowance until rollout."""
    from config.feature_flags import get_feature

    if get_feature("unified_narrative_budgets"):
        return budget
    # Previously a transient failure could be recovered inside the SDK. Retries
    # and any option repair now share one counted, request-wide allowance.
    return replace(
        budget,
        option_call_limit=resolve_display_budget(budget.language).option_call_limit,
        # The legacy daily chapter already limited how many model replies it
        # could revise. A transient HTTP failure did not count as such a reply.
        option_reply_limit=budget.option_call_limit if daily else None,
    )


def resolve_scene_budget(
    kind: NarrativeKind, quality_level: str, language: str
) -> NarrativeBudget:
    """Respect the opening and choice limits advertised by the active prompts."""
    from config.feature_flags import get_feature

    budget = resolve_narrative_budget(kind, GenerationOperation.GENERATE, quality_level, language)
    if get_feature("unified_narrative_budgets") or kind == NarrativeKind.ROUND:
        return budget
    low, high = _LEGACY_PROMPT_BANDS[kind][budget.language]
    return replace(
        budget,
        length=replace(budget.length, target_min=low, target_max=high),
        max_output_tokens=4096,
    )


def format_length_requirement(budget: NarrativeBudget) -> str:
    """Render the prompt constraint from the same band used for measurement."""
    if budget.length.unit == "characters":
        return f"故事应该{budget.length.target_min}-{budget.length.target_max}字"
    return (
        f"Story should be {budget.length.target_min}-{budget.length.target_max} words"
    )


def format_length_guard(budget: NarrativeBudget, *, measured: Optional[int] = None) -> str:
    """Leave space for a natural ending without cutting off the model's output."""
    band = budget.length
    aim = (
        band.revision_target if measured is not None
        else band.target_min + (band.target_max - band.target_min) // 3
    )
    if budget.operation == GenerationOperation.REWRITE and measured is not None:
        if band.unit == "characters":
            return (
                f"上一稿实测{measured}字。仅精简所选段落，保留未选正文和用户修改要求。"
                f"全文含标点、忽略空白，最多{band.target_max}字。"
            )
        return (
            f"The draft contains {measured} words. Shorten only the selected passage. "
            f"Keep the requested changes and unselected text. Limit the whole story to {band.target_max} words."
        )
    if band.unit == "characters":
        correction = (
            f"上一稿实测{measured}字。至少删减{measured - band.target_max}字。"
            "删去次要细节和重复，保留设定允许的人物、关键行动和结尾。"
            if measured is not None else ""
        )
        return (
            f"{correction}正文以约{aim}字为目标，含标点、忽略空白，"
            f"绝不超过{band.target_max}字。聚焦一个场景，完整收束。"
        )
    correction = (
        f"The draft contains {measured} words. Cut at least {measured - band.target_max} words. "
        "Remove repetition and minor details, "
        "preserving only approved characters, key actions and the ending. "
        if measured is not None else ""
    )
    return (
        f"{correction}Aim for {aim} words. Never exceed {band.target_max} words. "
        "Focus on one scene and finish it naturally."
    )


def length_correction(text: str, budget: NarrativeBudget) -> str:
    """Check the raw character ceiling independently of the localized target."""
    measured = measure_narrative_length(text, budget.language)
    if measured > budget.length.target_max:
        return format_length_guard(budget, measured=measured)
    if budget.exceeds_absolute_limit(text):
        limit = budget.length.absolute_max_chars
        if budget.language == "zh":
            return f"正文含空白共{len(text)}个字符，最多{limit}个。请去除多余空白并保留情节。"
        return (
            f"The draft has {len(text)} characters including whitespace. "
            f"Keep at most {limit} characters. Remove excess spacing and preserve the plot."
        )
    return ""


def resolve_prompt_length_requirement(
    kind: Union[NarrativeKind, str],
    quality_level: str,
    language: str,
    *,
    operation: Union[GenerationOperation, str] = GenerationOperation.GENERATE,
    original_length: Optional[int] = None,
    daily: bool = False,
    first_day: bool = False,
    daily_state: Any = None,
) -> str:
    """Resolve prompt wording without duplicating product ranges in templates."""
    from config.feature_flags import get_feature

    resolved_kind = NarrativeKind(kind)
    localized_language = _normalized_language(language)
    if daily or get_feature("unified_narrative_budgets"):
        budget = resolve_narrative_budget(
            resolved_kind,
            operation,
            quality_level,
            localized_language,
            original_length=original_length,
            daily_state=daily_state if daily else None,
        )
        if budget.listening and budget.operation != GenerationOperation.REWRITE:
            band = budget.length
            aim = (band.target_min + band.target_max) // 2
            # Leave room for punctuation in dialogue. The actual product limit
            # always counts punctuation and ignores whitespace.
            return (
                f"这是约十分钟的完整一章，目标{band.target_min}-{band.target_max}字，含标点、忽略空白。"
                f"按约{aim}字构思同一件事。写足行动、回应和后果，每部分约{aim * 3 // 10}字，用余量衔接，按情节调配。"
                "尽早写出主角的行动和对方的反应。让双方各自的打算改变事情走向，给一件悬着的事情一个可信的结果。"
                "用余下篇幅写这个结果眼下给谁带来了什么。留一件因它才值得犹豫的事。"
                "收笔前核对日期、约定、物件去向和人物称谓。"
                "不要反复核对、另起支线或替玩家作下一次决定。不输出提纲、小标题或字数。"
                f"按语意自然分段，段落间留空行。全文最多{band.target_max}字。"
            )
        if (
            daily and first_day
            and budget.kind == NarrativeKind.ROUND
            and budget.operation == GenerationOperation.GENERATE
            and budget.language == "zh"
            and budget.quality_level == "master"
            and get_feature("compact_daily_opening_prompt")
        ):
            # One planning target. The actual limits and measured repair stay unchanged.
            return (
                f"按约{budget.length.target_min}字的短篇构思，聚焦一个场景，抉择出现就完整收束。"
                f"含标点、忽略空白，绝不超过{budget.length.target_max}字。"
            )
        requirement = format_length_requirement(budget)
        if daily:
            return f"{requirement} ({format_length_guard(budget)})"
        return requirement

    if resolved_kind == NarrativeKind.ROUND:
        return get_generation_budget(quality_level).length_requirement(
            localized_language
        )

    return format_length_requirement(
        resolve_scene_budget(resolved_kind, quality_level, localized_language)
    )


_OPTION_LENGTH_REQUIREMENTS = {
    "zh": "目标8-24字",
    "en": "3-12 words",
}


def resolve_option_length_requirement(language: str) -> str:
    """Single-source option length wording so prompt templates embed no ranges."""
    return _OPTION_LENGTH_REQUIREMENTS.get(
        _normalized_language(language), _OPTION_LENGTH_REQUIREMENTS["en"]
    )


def get_generation_budget(level: str) -> GenerationBudget:
    """Return the compatibility round budget for migrated and legacy callers."""
    from config.feature_flags import get_feature

    quality = _normalized_quality(level)
    if not get_feature("unified_narrative_budgets"):
        return _LEGACY_GENERATION_BUDGETS[quality]

    budget = resolve_narrative_budget(
        NarrativeKind.ROUND,
        GenerationOperation.GENERATE,
        quality,
        "zh",
    )
    # Keep the advertised 90–180 s master estimate and the shorter
    # per-request timeout independent of its total safety deadline.
    estimate = budget.total_deadline_seconds
    if quality == "master" or estimate is None:
        estimate = _LEGACY_GENERATION_BUDGETS[quality].expected_seconds
    return GenerationBudget(
        level=quality,
        min_length=budget.length.target_min,
        max_length=budget.length.target_max,
        max_tokens=budget.max_output_tokens,
        allow_quick_regeneration=budget.prose_call_limit > 1,
        allow_ai_consistency=budget.validation_call_limit > 0,
        expected_min_seconds=estimate // 2,
        expected_seconds=estimate,
    )


class _Reservation:
    """Owned by its tracker. Copied contexts can only redeem it once."""


# Nested services may reserve with independent trackers before either dispatches.
# Holding weak references here keeps abandoned tasks out of long-lived workers.
_pending: ContextVar[tuple[weakref.ReferenceType[_Reservation], ...]] = ContextVar(
    "generation_call_reservations", default=()
)


class GenerationCallTracker:
    """Mutable, request-owned accounting for otherwise immutable budgets."""

    def __init__(
        self,
        budget: NarrativeBudget,
        *,
        clock: Callable[[], float] = time.monotonic,
        deadline: Optional[float] = None,
    ) -> None:
        self.budget = budget
        self._clock = clock
        self._started_at = clock()
        # An opening producer may have waited in a queue before a tracker exists.
        # Both deadlines use the same monotonic clock.
        self._deadline = deadline
        if budget.total_deadline_seconds is not None:
            limit = self._started_at + budget.total_deadline_seconds
            self._deadline = min(limit, deadline) if deadline is not None else limit
        self.prose_calls = 0
        self.validation_calls = 0
        self.option_calls = 0
        self._recovery_active = False
        self._last_category: Optional[CallCategory] = None
        self._reservations: dict[_Reservation, CallCategory] = {}
        self._lock = threading.RLock()

    @property
    def total_calls(self) -> int:
        return self.prose_calls + self.validation_calls + self.option_calls

    @property
    def last_category(self) -> Optional[CallCategory]:
        """The next recovery request inherits this category and its allowance."""
        return self._last_category

    @property
    def elapsed_seconds(self) -> float:
        return self._clock() - self._started_at

    @property
    def remaining_seconds(self) -> Optional[float]:
        """Wall-clock time still available to the whole narrative request."""
        if self._deadline is None:
            return None
        return max(0.0, self._deadline - self._clock())

    def cap_timeout(self, maximum: Optional[float] = None) -> Optional[float]:
        """Cap one provider timeout without inventing an aggregate deadline."""
        remaining = self.remaining_seconds
        if remaining is None:
            return maximum
        if maximum is None:
            return max(0.001, remaining)
        return max(0.001, min(maximum, remaining))

    def _assert_before_deadline(self) -> None:
        if self.remaining_seconds == 0.0:
            raise GenerationDeadlineExceeded(
                f"Narrative deadline exhausted after {self.elapsed_seconds:.3f}s"
            )

    def assert_before_provider_call(self) -> None:
        """Reject a physical provider call that starts after queueing past deadline."""
        self._assert_before_deadline()

    def _available_counter(self, category: CallCategory) -> tuple[str, int]:
        self._assert_before_deadline()
        limits = {
            "prose": self.budget.prose_call_limit,
            "validation": self.budget.validation_call_limit,
            "option": self.budget.option_call_limit,
        }
        if category not in limits:
            raise ValueError(f"Unknown generation call category: {category}")
        attribute = f"{category}_calls"
        current = int(getattr(self, attribute))
        limit = limits[category]
        if current >= limit:
            raise GenerationBudgetExceeded(
                f"{category} call allowance exhausted ({current}/{limit})"
            )
        return attribute, current

    def consume(self, category: CallCategory, *, dispatched: bool = False) -> int:
        """Reserve at the service boundary or charge an actual transport attempt."""
        with self._lock:
            attribute, current = self._available_counter(category)
            setattr(self, attribute, current + 1)
            self._last_category = category
            if not dispatched:
                reservation = _Reservation()
                self._reservations[reservation] = category
                live = tuple(ref for ref in _pending.get() if ref() is not None)
                _pending.set((*live, weakref.ref(reservation)))
            return current + 1

    def take_provider_category(self) -> CallCategory:
        """Move one service reservation to the physical send, after the queue.

        Direct AIClient callers without a reservation start a new prose request.
        A queued request which never leaves the process must not spend a call.
        """
        with self._lock:
            for ref in reversed(_pending.get()):
                reservation = ref()
                if reservation is not None and reservation in self._reservations:
                    category = self._reservations.pop(reservation)
                    self.release_unsent(category)
                    return category
            return "prose"

    def release_unsent(self, category: CallCategory) -> None:
        """Undo a reservation when a request is stopped before the transport."""
        with self._lock:
            attribute = f"{category}_calls"
            setattr(self, attribute, getattr(self, attribute) - 1)

    def assert_available(self, category: CallCategory) -> None:
        """Avoid queuing or backing off for an attempt we cannot afford."""
        with self._lock:
            self._available_counter(category)

    def consume_retry(self, category: Optional[CallCategory] = None) -> int:
        """Preserve the category even if another call completed in a callback."""
        category = category or self._last_category
        if category is None:
            raise GenerationBudgetError(
                "Cannot charge retry before an initial provider call"
            )
        return self.consume(category)

    @contextmanager
    def recovery_scope(self) -> Iterator[None]:
        """Prevent a continuation response from recursively starting recovery."""
        if self._recovery_active:
            raise RecursiveRecoveryError("Truncation recovery cannot recurse")
        self._recovery_active = True
        try:
            yield
        finally:
            self._recovery_active = False
