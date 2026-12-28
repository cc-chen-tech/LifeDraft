"""Evidence and timeline boundaries for generated life summaries."""

from __future__ import annotations

from dataclasses import replace
import re
from typing import List, Mapping, Sequence

from src.ai.budgets import (
    format_information_budget_requirement,
    resolve_information_budget,
)
from src.ai.professional_risk import apply_professional_risk_guardrail
from src.ai.summary_generator import (
    compact_display_summary,
    display_summary_overflow_fallback,
)
from src.utils.financial_narrative import (
    contains_authoritative_financial_state,
    sanitize_authoritative_financial_clauses,
)

StoryItem = Mapping[str, object]
_NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
_REMOVED_METRICS = ("精力", "情绪", "学识", "energy", "mood", "knowledge")
_LEGAL_ENDORSEMENTS = ("合规路径", "合法合规", "完全合法", "符合法律规定", "compliant path")
_INFLATED_DURATION = ("半年", "一年", "数年", "half a year", "one year", "several years")
_LIFE_SUMMARY_EVIDENCE_MAX_CHARS = 24_000
_LIFE_SUMMARY_OUTPUT_MAX_CHARS = resolve_information_budget("life", "zh").target_max


def _as_text(item: StoryItem, key: str) -> str:
    value = item.get(key, "")
    return value if isinstance(value, str) else ""


def _excerpt(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    # Mark incomplete evidence and never turn the prefix of a number into a fact.
    prefix = re.sub(r"[\d.,，]+$", "", text[: max(0, limit - 1)])
    return prefix + "…" if limit else ""


def _story_excerpt(story: str, choice: str, limit: int) -> str:
    """Prefer complete original sentences related to the choice, in reading order."""
    if len(story) <= limit:
        return story
    sentences = list(dict.fromkeys(
        part.strip() for part in re.split(r"(?<=[。！？!?])|\n+", story) if part.strip()
    ))
    pairs = set(zip(choice, choice[1:]))

    def relevance(index: int) -> int:
        sentence = sentences[index]
        return len(pairs.intersection(zip(sentence, sentence[1:]))) if pairs else 0

    selected: list[int] = []
    remaining = limit
    for index in sorted(range(len(sentences)), key=relevance, reverse=True):
        size = len(sentences[index]) + bool(selected)
        if size <= remaining:
            selected.append(index)
            remaining -= size
    if not selected:
        return _excerpt(story, limit)
    return "…".join(sentences[index] for index in sorted(selected))


def _source_text(story_history: Sequence[StoryItem]) -> str:
    entries: list[tuple[str, str, str]] = []
    for item in story_history:
        story = _as_text(item, "story_text").strip()
        choice = _as_text(item, "choice_text").strip()
        if not story and not choice:
            continue
        week = item.get("week")
        label = f"第{int(week) + 1}周" if isinstance(week, int) else "未标注周次"
        entries.append((label, story, choice))

    # Reserve room for every completed chapter before spending any on long prose.
    def render(label: str, story: str, choice: str, limit: int) -> str:
        event_tag = "；事件：" if story else ""
        choice_tag = "；选择：" if choice else ""
        space = max(0, limit - len(label + event_tag + choice_tag))
        choice_limit = min(len(choice), max(space // 2, space - len(story)))
        event = _story_excerpt(story, choice, space - choice_limit)
        return label + event_tag + event + choice_tag + _excerpt(choice, space - len(event))

    if not entries:
        return ""
    available = _LIFE_SUMMARY_EVIDENCE_MAX_CHARS - (len(entries) - 1)
    # Short entries give their unused space to longer ones, irrespective of date.
    ordered = sorted(range(len(entries)), key=lambda i: len(entries[i][1]) + len(entries[i][2]))
    lines = [""] * len(entries)
    for count, index in enumerate(ordered):
        limit = available // (len(entries) - count)
        lines[index] = render(*entries[index], limit)
        available -= len(lines[index])
    return "\n".join(lines)


def _sanitize_fallback_evidence(text: str) -> str:
    """Remove exact or tracked money-state clauses before fallback quoting."""
    if not text.strip():
        return ""
    return sanitize_authoritative_financial_clauses(text) or "相关经济处境有所变化"


def _range_label(start_week: int, end_week: int) -> str:
    return f"第{start_week}周" if start_week == end_week else f"第{start_week}-{end_week}周"


def _summary_output_limit(story_history: Sequence[StoryItem]) -> int:
    """Keep a summary compact relative to the source while preserving short histories."""
    source_length = len(_source_text(story_history))
    return min(_LIFE_SUMMARY_OUTPUT_MAX_CHARS, max(500, source_length // 4))


def build_life_summary_prompt(
    story_history: Sequence[StoryItem], start_week: int, end_week: int
) -> str:
    """Build an evidence-only provider prompt for an inclusive week range."""
    label = _range_label(start_week, end_week)
    length_requirement = format_information_budget_requirement("life", "zh")
    return f"""请为{label}的人生故事生成一段总结。{length_requirement}

【事实与时间硬约束】
- 按时间梳理从开端到最近一章的主线，联系各阶段的重要选择与后续变化。省略号表示摘录，不要推断缺失的内容。
- 只使用下方故事证据和选择，不得补写未出现的人物身份、事件、数字、法律结论或资源状态。
- 时间范围只能写成“{label}”或等价的{end_week - start_week + 1}周，不得夸大为半年、数月或更长时期。
- 如果不同回合对身份、病情、招标、注册或其他事实存在冲突，必须明确保留为冲突或未决，不得自行合并成确定事实。
- 对“规避竞业”、借用亲属名义或类似行为，不得称为合规路径、合法方案或已经解决的法律风险。
- 不要提及精力、情绪、学识等游戏资源指标。
- 不要把财富、账户余额或存款写成可追踪资源，也不要给出精确余额或财富门槛；可以保留定性的收入、消费、贫富与经济压力叙事。

【故事证据】
{_source_text(story_history)}

请用第三人称叙述，只返回总结正文。"""


def build_grounded_fallback(
    story_history: Sequence[StoryItem], start_week: int, end_week: int
) -> str:
    """Create a deterministic summary from complete representative event sentences."""
    entries = list(dict.fromkeys(
        (item.get("week"), _as_text(item, "story_text"), _as_text(item, "choice_text"))
        for item in story_history
        if _as_text(item, "story_text").strip() or _as_text(item, "choice_text").strip()
    ))
    caution = ""
    if any(
        marker in story or marker in choice
        for _, story, choice in entries
        for marker in ("规避竞业", "亲属名义", "母亲名义")
    ):
        caution = " 相关做法存在争议与风险，不能据此认定法律或合规问题已经解决。"

    partial = len(entries) > 4
    if partial:
        entries = [entries[round(index * (len(entries) - 1) / 3)] for index in range(4)]

    excerpts: List[tuple[str, str, str]] = []
    for week, story, raw_choice in entries:
        week_label = f"第{int(week) + 1}周" if isinstance(week, int) else "某一周"
        excerpt = _sanitize_fallback_evidence(story)
        choice = _sanitize_fallback_evidence(raw_choice)
        if choice:
            excerpt = f"{excerpt} 相应选择是“{choice}”。".strip()
        excerpts.append((week_label, excerpt, choice))

    prefix = f"{_range_label(start_week, end_week)}："
    if partial:
        prefix += "（历史摘录）"
    body_limit = max(1, _summary_output_limit(story_history) - len(prefix) - len(caution))
    if excerpts:
        excerpt_limit = max(1, body_limit // len(excerpts))
        event_budget = replace(
            resolve_information_budget("life", "zh"),
            target_min=1,
            target_max=excerpt_limit,
            compression_threshold=excerpt_limit,
        )
        bounded_entries: List[str] = []
        for week_label, excerpt, choice in excerpts:
            bounded = compact_display_summary(excerpt, event_budget)
            if bounded == display_summary_overflow_fallback("zh"):
                choice_sentence = f"{week_label}的选择是“{choice}”。" if choice else ""
                bounded = (
                    choice_sentence
                    if choice_sentence and len(choice_sentence) <= excerpt_limit
                    else f"{week_label}的完整事件仍保存在记录中。"
                )
            bounded_entries.append(bounded)
        body = "".join(bounded_entries)
    else:
        body = "这段时间的故事记录仍在整理。"
    result = f"{prefix}{body}{caution}"
    if contains_authoritative_financial_state(result):
        return f"{prefix}相关经济处境有所变化。"
    return result


def _has_unsupported_number(
    summary: str, story_history: Sequence[StoryItem], start_week: int, end_week: int
) -> bool:
    source_numbers = set(_NUMBER_PATTERN.findall(_source_text(story_history)))
    allowed = source_numbers | {str(start_week), str(end_week), str(end_week - start_week + 1)}
    return any(number not in allowed for number in _NUMBER_PATTERN.findall(summary))


def validate_or_fallback_life_summary(
    summary: str,
    story_history: Sequence[StoryItem],
    start_week: int,
    end_week: int,
) -> str:
    """Return provider text only when it respects deterministic safety gates."""
    lowered = summary.lower()
    span = end_week - start_week + 1
    unsafe = (
        not summary.strip()
        or any(metric.lower() in lowered for metric in _REMOVED_METRICS)
        or contains_authoritative_financial_state(summary)
        or any(claim.lower() in lowered for claim in _LEGAL_ENDORSEMENTS)
        or (span <= 8 and any(duration.lower() in lowered for duration in _INFLATED_DURATION))
        or _has_unsupported_number(summary, story_history, start_week, end_week)
    )
    if unsafe:
        return build_grounded_fallback(story_history, start_week, end_week)
    guarded = apply_professional_risk_guardrail(summary.strip(), language="zh")
    compacted = compact_display_summary(
        guarded, resolve_information_budget("life", "zh")
    )
    if compacted == display_summary_overflow_fallback("zh"):
        return build_grounded_fallback(story_history, start_week, end_week)
    if len(compacted) > _summary_output_limit(story_history):
        return build_grounded_fallback(story_history, start_week, end_week)
    return compacted
