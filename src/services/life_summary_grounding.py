"""Evidence and timeline boundaries for generated life summaries."""

from __future__ import annotations

from dataclasses import replace
import re
from typing import List, Mapping, Optional, Sequence

from src.ai.budgets import format_information_budget_requirement, resolve_information_budget
from src.ai.professional_risk import apply_professional_risk_guardrail
from src.ai.summary_generator import compact_display_summary, display_summary_overflow_fallback
from src.ai.summary_quality import usable_summary
from src.services.life_summary_parts import EVIDENCE_MAX_CHARS, Evidence, chapter, range_label
from src.utils.financial_narrative import (
    contains_authoritative_financial_state,
    sanitize_authoritative_financial_clauses,
)

StoryItem = Mapping[str, object]
_NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
_METRICS = re.compile(
    r"(?:当前|剩余)?(?:精力|学识|energy|knowledge)|(?:当前|剩余)情绪|"
    r"(?:情绪|mood)\s*(?:值|指数|点数|[+＋\-−:=：\d]|(?:升至|降至|达到|增加|减少)\s*\d)",
    re.I,
)
_LEGAL_ENDORSEMENTS = ("合规路径", "合法合规", "完全合法", "符合法律规定", "compliant path")
_LABEL = re.compile(r"^第\d+(?:-\d+)?周(?:第\d+(?:天|回合))?(?:（[^）\n]+）)?(?=；|：)", re.M)
_WEEK_NUMBER = r"[一二两三四五六七八九十\d]+"
_WEEKS = re.compile(rf"第({_WEEK_NUMBER})(?:[-至到]第?({_WEEK_NUMBER}))?周")
_EN_POSITION = re.compile(
    r"\b(week|day)s?\s+(\d+)(?:\s*(?:[-–—]|to|through)\s*(\d+))?\b|"
    r"\b(\d+)(?:st|nd|rd|th)\s+(week|day)\b", re.I,
)
_EN_DURATION = re.compile(r"\b(\d+)[ -](week|day)s?\b", re.I)
_DATE = re.compile(rf"(\d{{1,4}})[年-]({_WEEK_NUMBER})[月-]({_WEEK_NUMBER})日?")
_DURATION = re.compile(
    r"(?:半|数|几|[零〇一二两三四五六七八九十百\d]+)个?(?:星期|周|月|年|天)|"
    r"half a year|one year|several years",
    re.I,
)
_LIFE_SUMMARY_OUTPUT_MAX_CHARS = resolve_information_budget("life", "zh").target_max


def _as_text(item: StoryItem, key: str) -> str:
    value = item.get(key, "")
    return value if isinstance(value, str) else ""


def _source_text(history: Sequence[StoryItem]) -> str:
    return "\n".join(chapter(item).text for item in history)


def _unsafe_claim(text: str) -> bool:
    return bool(_METRICS.search(text)) or any(
        claim in text.lower() for claim in _LEGAL_ENDORSEMENTS
    )


def _sanitize_fallback_evidence(text: str) -> str:
    if not text.strip():
        return ""
    safe = "".join(s for s in re.split(r"(?<=[。！？!?\n])", text) if not _unsafe_claim(s))
    if not safe.strip():
        return ""
    return sanitize_authoritative_financial_clauses(safe) or "相关经济处境有所变化"


def _summary_output_limit(history: Sequence[StoryItem]) -> int:
    return min(_LIFE_SUMMARY_OUTPUT_MAX_CHARS, max(500, len(_source_text(history)) // 4))


def evidence_prompt(part: Evidence, *, final: bool, language: str = "zh") -> str:
    """One bounded request, never a lossy projection of a larger input."""
    if len(part.text) > EVIDENCE_MAX_CHARS:
        raise ValueError("Split life history before generating a summary")
    if language == "en":
        purpose = (
            "Write a coherent final life summary in chronological order, connecting early "
            "events to later changes. " + format_information_budget_requirement("life", "en")
            if final else "Write an intermediate summary in at most 120 English words."
        )
        return (
            f"Review this part of the story from weeks {part.start_week} to {part.end_week} "
            f"(at most {part.elapsed_days} days). {part.fragment} "
            f"{purpose} Short material can be summarized briefly. "
            "Keep key decisions, consequences, relationships and "
            "unresolved events. Do not invent facts, amounts, metrics or legal outcomes. "
            "Transitions are not facts. The week and day labels are for ordering only.\n\n"
            f"{part.text}"
        )
    label = range_label(part.start_week, part.end_week)
    heading = "阶段摘要" if part.sources else "故事证据"
    purpose = (
        "按时间连贯地写出人生总结，串联早期伏笔、中途转折与最近的变化，避免逐段罗列。"
        if final
        else "为后续汇总写阶段摘要。保留人物、地点、转折、重要选择的动机与后果、关系变化、未兑现的承诺和悬念。"
        "若片段从半句话开始或结束，保留可核实的线索，不要补写结局。"
    )
    budget = format_information_budget_requirement("life", "zh")
    return f"""请为{label}的人生故事生成一段总结。{part.fragment}{purpose}{budget}材料很少时可以更短，不要凑字数。

【事实与时间硬约束】
- 只使用下方{heading}和选择，不得补写未出现的人物身份、事件、数字、法律结论或资源状态。转场不作为新事实。
- 时间范围为“{label}”，覆盖最多{part.elapsed_days}天，首尾周可能不完整。不要将周次、天数或回合编号当作事实中的数量。
- 遇到冲突必须保留为冲突或未决，仅在证据明确时关联因果，不得自行推断。
- 对“规避竞业”、借用亲属名义或类似行为，不得称为合规路径、合法方案或已经解决的法律风险。
- 不要提及精力、情绪、学识等游戏资源指标。不要给出财富、账户余额、存款等精确数字或跟踪状态，可保留定性经济叙事。

【{heading}】
{part.text}

请用第三人称叙述，只返回总结正文。"""


def build_life_summary_prompt(
    story_history: Sequence[StoryItem], start_week: int, end_week: int
) -> str:
    return evidence_prompt(Evidence(start_week, end_week, _source_text(story_history)), final=True)


def build_grounded_fallback(
    story_history: Sequence[StoryItem], start_week: int, end_week: int
) -> str:
    """Create a deterministic summary from complete representative event sentences."""
    entries = list(
        dict.fromkeys(
            (item.get("week"), _as_text(item, "story_text"), _as_text(item, "choice_text"))
            for item in story_history
            if _as_text(item, "story_text").strip() or _as_text(item, "choice_text").strip()
        )
    )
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

    prefix = f"{range_label(start_week, end_week)}："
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


def _ordinal_number(label: str) -> int:
    if label.isdecimal():
        return int(label)
    digits = {c: n for n, c in enumerate("零一二三四五六七八九")}
    label = label.replace("两", "二")
    left, ten, right = label.partition("十")
    if ten:
        if (left and left not in digits) or (right and right not in digits):
            return -1
        return digits.get(left, 1) * 10 + digits.get(right, 0)
    return digits.get(label, -1)


def _unsupported_fact(summary: str, part: Evidence) -> bool:
    for week in _WEEKS.finditer(summary):
        first, last = week.groups()
        if (
            not part.start_week
            <= _ordinal_number(first)
            <= _ordinal_number(last or first)
            <= part.end_week
        ):
            return True
    # Ordinals are metadata. "第1周" must never support "寄出1封信".
    # Parent prompts include time labels inside child prose as well. Neither
    # those ordinals nor generated transition copy is evidence of a quantity.
    evidence = re.sub(r"；转场：[^\n]*", "", part.text)
    facts = _WEEKS.sub("", _LABEL.sub("", evidence))
    facts = re.sub(r"第\d+(?:天|回合)|\d{4}年|\d{1,2}月\d{1,2}日", "", _DATE.sub("", facts))
    facts = _EN_DURATION.sub("", _EN_POSITION.sub("", facts))
    body = _WEEKS.sub("", summary)
    for position in _EN_POSITION.finditer(body):
        unit, start, end, ordinal, suffix = position.groups()
        first, last = int(start or ordinal), int(end or start or ordinal)
        if (unit or suffix).lower() == "week":
            if not part.start_week <= first <= last <= part.end_week:
                return True
        elif not part.days or not part.days[0] < first <= last <= part.days[1] + 1:
            return True
    body = _EN_POSITION.sub("", body)
    for count, unit in _EN_DURATION.findall(body):
        if not 0 < int(count) * (7 if unit.lower() == "week" else 1) <= part.elapsed_days:
            return True
    body = _EN_DURATION.sub("", body)
    body = body.replace("这一天", "").replace("那一天", "")
    for ordinal in re.finditer(rf"第({_WEEK_NUMBER})(天|回合)", body):
        number = _ordinal_number(ordinal[1])
        if ordinal[0] not in evidence and f"第{number}{ordinal[2]}" not in evidence:
            return True
        body = body.replace(ordinal[0], "")
    # Validate entire dates first. Independent year and month/day matches
    # must not authorize moving an event to a different year.
    dates = {tuple(map(_ordinal_number, date.groups())) for date in _DATE.finditer(evidence)}
    for complete in _DATE.finditer(body):
        if tuple(map(_ordinal_number, complete.groups())) not in dates:
            return True
    body = _DATE.sub("", body)
    for written in re.finditer(rf"({_WEEK_NUMBER})月({_WEEK_NUMBER})日", body):
        month, day = (_ordinal_number(label) for label in written.groups())
        if any(date[1:] == (month, day) for date in dates) or written[0] in evidence:
            body = body.replace(written[0], "")
    for year, _, _ in dates:
        body = re.sub(rf"(?<!\d){year}年", "", body)
    for date in re.findall(r"\d{4}年|\d{1,2}月\d{1,2}日", body):
        if date in evidence:
            body = body.replace(date, "")
    for duration in _DURATION.findall(body):
        if duration in facts:
            continue
        if duration.endswith(("周", "天")):
            days = _ordinal_number(duration[:-1]) * (7 if duration.endswith("周") else 1)
            if 0 < days <= part.elapsed_days:
                body = body.replace(duration, "")
                continue
        return True
    return bool(set(_NUMBER_PATTERN.findall(body)) - set(_NUMBER_PATTERN.findall(facts)))


def validated_summary(summary: str, part: Evidence, *, language: str = "zh") -> Optional[str]:
    """Only a valid provider result may be cached or used by a parent stage."""
    if not isinstance(summary, str):
        return None
    summary = summary.strip()
    limit = 4096 if language == "en" else _LIFE_SUMMARY_OUTPUT_MAX_CHARS
    if (
        not summary
        or len(summary) > limit
        or not usable_summary(summary)
        or _unsafe_claim(summary)
        or _unsupported_fact(summary, part)
    ):
        return None
    guarded = apply_professional_risk_guardrail(summary, language=language)
    return guarded if len(guarded) <= limit else None


def validate_or_fallback_life_summary(
    summary: str,
    story_history: Sequence[StoryItem],
    start_week: int,
    end_week: int,
) -> str:
    """Legacy one-shot callers may receive an explicitly grounded fallback."""
    part = Evidence(start_week, end_week, _source_text(story_history))
    return validated_summary(summary, part) or build_grounded_fallback(
        story_history, start_week, end_week
    )
