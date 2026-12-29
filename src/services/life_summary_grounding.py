"""Evidence and timeline boundaries for generated life summaries."""

from __future__ import annotations

from dataclasses import replace
import re
from typing import List, Mapping, Optional, Sequence

from src.ai.budgets import (
    format_information_budget_requirement,
    measure_narrative_length,
    resolve_information_budget,
)
from src.ai.professional_risk import guard_display_claims
from src.ai.summary_generator import compact_display_summary, display_summary_overflow_fallback
from src.ai.summary_quality import usable_summary
from src.services.life_summary_parts import EVIDENCE_MAX_CHARS, Evidence, chapter, range_label
from src.utils.financial_narrative import (
    contains_authoritative_financial_state,
    sanitize_authoritative_financial_clauses,
)

StoryItem = Mapping[str, object]
_NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
# Ordinary prose can mention energy or knowledge. Reject score labels, deltas
# and values even when the underlying numeral appears elsewhere in the story.
_METRICS = re.compile(
    r"(?:当前|剩余)(?:精力|学识|情绪)|"
    r"(?:精力|学识|情绪)\s*(?:值|指数|点数|分数|[+＋\-−:=：\d]|"
    r"[\u4e00-\u9fff]{0,4}(?:恢复|提高|升|降|增加?|减少?|达|变成|剩下?|为|是|从|至|到|消耗|扣)"
    r"[至到]?了?\s*(?:\d|[零一二两三四五六七八九十百]+(?=[点分，。；\s]|$)))|"
    r"(?:\d+|[零一二两三四五六七八九十百]+)点(?:精力|学识|情绪)|"
    r"\b(?:current|remaining|\d+)\s+(?:energy|knowledge|mood)\b|"
    r"\b(?:energy|knowledge|mood)\b\s*(?:points?\b|level\b|score\b|value\b|"
    r"(?:(?:is|was|at|of|rose|fell|dropped|increased|decreased|reached|to|by)\s+){0,3}"
    r"(?:[+−:=\d]|-\d))",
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
_DATE_NUMBER = r"[一二两三四五六七八九十\d]{1,3}"
_DATE = re.compile(rf"(\d{{1,4}})[年-]({_DATE_NUMBER})[月-]({_DATE_NUMBER})日?")
_MONTH_DAY = re.compile(rf"({_DATE_NUMBER})月({_DATE_NUMBER})日")
_MONTH = re.compile(rf"(?:(\d{{4}})年)?({_DATE_NUMBER})月")
_DURATION_PREFIX = re.compile(r"(?:历时|耗时|持续|经过|长达|整整|花了|用了|等了)$")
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
    story_history: Sequence[StoryItem], start_week: int, end_week: int, *, language: str = "zh",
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
    limit = _summary_output_limit(story_history)
    body_limit = max(1, limit - len(prefix) - len(caution))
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
    # Both the original excerpts and the selected actions can come from
    # old saves. Check their assembled text, including post-correction size.
    guarded = guard_display_claims(result, language)
    # Excerpt selection uses non-space characters in both languages.
    # The absolute response cap still counts every character.
    if (
        not guarded or len(guarded) > _display_limit(language)
        or measure_narrative_length(guarded, "zh") > limit
    ):
        return prefix + display_summary_overflow_fallback(language) + caution
    return guarded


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


def _without_dates(body: str, evidence: str) -> Optional[str]:
    """Validate the most precise calendar expression first, then remove its numbers."""
    dates = {tuple(map(_ordinal_number, date.groups())) for date in _DATE.finditer(evidence)}
    for complete in _DATE.finditer(body):
        if tuple(map(_ordinal_number, complete.groups())) not in dates:
            return None
    body = _DATE.sub("", body)
    month_days = {(month, day) for _, month, day in dates}
    month_days.update(
        (_ordinal_number(month), _ordinal_number(day))
        for month, day in _MONTH_DAY.findall(evidence)
    )
    for written in _MONTH_DAY.finditer(body):
        if (_ordinal_number(written[1]), _ordinal_number(written[2])) not in month_days:
            return None
    body = _MONTH_DAY.sub("", body)
    # A child can legitimately shorten an ISO date to a month. Keep the
    # source year paired with that month so different years cannot be spliced.
    months = {(year, month) for year, month, _ in dates}
    months.update(
        (int(year or 0), _ordinal_number(month))
        for year, month in _MONTH.findall(evidence)
    )
    for match in _MONTH.finditer(body):
        year, month = int(match[1] or 0), _ordinal_number(match[2])
        if not 1 <= month <= 12 or _DURATION_PREFIX.search(body[:match.start()]):
            return None
        if not any(m == month and (not year or y == year) for y, m in months):
            return None
    body = _MONTH.sub("", body)
    for year, _ in months:
        if year:
            body = re.sub(rf"(?<!\d){year}年", "", body)
    for label in re.findall(r"\d{4}年", body):
        if label in evidence:
            body = body.replace(label, "")
    return body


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
    facts = _MONTH.sub("", _MONTH_DAY.sub("", _DATE.sub("", facts)))
    facts = re.sub(r"第\d+(?:天|回合)|\d{4}年", "", facts)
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
    without_dates = _without_dates(body, evidence)
    if without_dates is None:
        return True
    body = without_dates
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


def _display_limit(language: str) -> int:
    return 4096 if language == "en" else _LIFE_SUMMARY_OUTPUT_MAX_CHARS


def validated_summary(summary: str, part: Evidence, *, language: str = "zh") -> Optional[str]:
    """Only a valid provider result may be cached or used by a parent stage."""
    if not isinstance(summary, str):
        return None
    summary = summary.strip()
    limit = _display_limit(language)
    if (
        not summary
        or len(summary) > limit
        or not usable_summary(summary)
        or _unsafe_claim(summary)
        or _unsupported_fact(summary, part)
    ):
        return None
    guarded = guard_display_claims(summary, language=language)
    return guarded if guarded and len(guarded) <= limit else None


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
