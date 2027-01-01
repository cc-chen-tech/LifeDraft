"""Authoritative, source-linked narrative continuity ledger.

Narrative prose is display output. This ledger is the durable authority for
identity, chronology, committed events, health, and relationship state.
"""

from __future__ import annotations

import copy
import hashlib
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, Optional

from src.game.relationship_authority import extract_required_key_people
from src.utils.chinese_names import (
    COMMON_SURNAMES as _COMMON_SURNAMES,
    COMPOUND_SURNAMES as _COMPOUND_SURNAMES,
)
from src.utils.financial_narrative import (
    is_authoritative_financial_record,
    sanitize_authoritative_financial_clauses,
)

LEDGER_VERSION = 1
MAX_TIMELINE_ENTRIES = 600
MAX_CONFLICTS = 100

_DECEASED_WORDS = ("已经去世", "已去世", "已故", "去世", "死亡", "身亡", "病逝", "亡故")
_MEMORY_WORDS = (
    "回忆",
    "想起",
    "梦中",
    "梦里",
    "梦境",
    "幻觉",
    "曾经",
    "往事",
    "照片",
    "遗像",
)
# The nearest explicit temporal marker wins (e.g. 当年十九岁，如今三十岁).
_CURRENT_AGE_MARKERS = frozenset({
    "此刻", "现在", "如今", "今年", "眼下", "现年", "今天", "今日",
    "回到现实", "回过神", "收回思绪", "从回忆中醒来", "从回忆中回过神",
})
_AGE_TIME_MARKERS = re.compile("|".join(re.escape(marker) for marker in (
    *_MEMORY_WORDS, "那时", "当时", "当年", "那年", "彼时", "从前", "昔日", "小时候",
    *sorted(_CURRENT_AGE_MARKERS),
)))

# Quoted documents have their own time frame, including words such as 今天.
# Quotes are bounded separately so their temporal markers cannot leak into
# the enclosing narration after the closing quote.
_QUOTE_PAIRS = (("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』"), ('"', '"'))
_QUOTED_TEXT = re.compile("|".join(
    opening + "[^" + closing + (r"\n" if opening == closing else "") + "]*" + closing
    for opening, closing in _QUOTE_PAIRS
))
_QUOTE_ENDINGS = "".join(pair[1] for pair in _QUOTE_PAIRS)
_QUOTE_STARTS = "".join(pair[0] for pair in _QUOTE_PAIRS)
# A caption introducing the text has no speaker of its own. Step back
# exactly one clause, never across a new speaker, sentence or semicolon.
_DOCUMENT_CAPTION = re.compile(
    r"[,，]\s*(?:如下|(?:内容|文字|[原正全]文)(?:\s*[是为])?(?:\s*如下)?)$"
)
_DOCUMENT_SOURCE = re.compile(r"卷宗|封皮|纸上|页上|日记|旧信|书信|信上|档案|碑文|账册|笔记")
_WRITTEN_QUOTE = re.compile(r"[写记标刻字]|笔迹|落款")
_SPOKEN_QUOTE = re.compile(r"(?:[说问答喊](?:道|着|了(?:[^说问答喊]*[句声话])?)|地[说问答喊])$")
_BARE_SPEECH = ("说", "问", "答", "喊", "回答", "补充")


def _spoken_after_document(prefix: str, lead: str) -> bool:
    # Only a second action in the same clause can reassign a written quote.
    # Use the existing offline segmenter for an ambiguous final word (传说
    # versus 说). Unavailable segmentation cannot turn a document into speech.
    if not lead.endswith(_BARE_SPEECH):
        return False
    reading = re.search(r"[看读][完清罢]|[拿指]着", prefix)
    if not reading and not re.search(r"[把在]", prefix):
        return False
    from src.game.world_projection_coverage import _pos_tokens

    tokens = _pos_tokens(lead[-80:])
    if not tokens or tokens[-1][0] not in _BARE_SPEECH:
        return False
    if not reading and not any(
        (tag == "f" and word.endswith("后")) or (tag == "v" and word.endswith("完"))
        for word, tag in tokens[:-1]
    ):
        return False
    # A nominalized answer can be the object of the writing verb, with
    # or without a modifier: 父亲当年的回答 / 父亲当年的低声回答.
    return not (
        tokens[-1][0] in ("回答", "补充")
        and any(tag == "uj" for _, tag in tokens[-3:-1])
    )


def _inside_document_quote(text: str, position: int) -> bool:
    for quote in _QUOTED_TEXT.finditer(text):
        if quote.start() < position < quote.end():
            introduction = re.split(r"[。！？.!?\n]", text[:quote.start()].rstrip())[-1]
            source = _DOCUMENT_SOURCE.search(introduction)
            if not source:
                return False
            lead = introduction[source.end():].rstrip("，,：:— \t")
            lead = _DOCUMENT_CAPTION.sub("", lead).rstrip()
            clause = re.split(r"[，,；;]", lead)[-1]
            prefix = re.split(r"[，,；;]", introduction[:source.start()])[-1]
            writing = _WRITTEN_QUOTE.search(clause)
            # The document can follow its predicate (写在旧信上), or
            # directly contain an attributed answer (旧信上父亲的回答).
            if not writing and not (lead == clause and (
                re.search(r"[写记标刻]在$", prefix)
                or ("的" in clause and clause.endswith(("回答", "补充")))
            )):
                return False
            if _SPOKEN_QUOTE.search(clause):
                return False
            return lead != clause or not _spoken_after_document(prefix, source.group() + lead)
    return False


def _narrative_is_current(text: str, end: int) -> bool:
    # Carry flashbacks across sentences and paragraphs until an explicit
    # current-time or return-to-present marker. Inspect only preceding text:
    # a later memory marker must not hide an earlier real conflict.
    prefix = _QUOTED_TEXT.sub("", text[:end])
    markers = list(_AGE_TIME_MARKERS.finditer(prefix))
    return not markers or markers[-1].group() in _CURRENT_AGE_MARKERS


_OTHER_YEAR_PREFIX = re.compile(r"(?:明年|来年|次年|翌年|去年|前年|上年|往年)(?:的)?\s*$")
_MONTH_VALUE = r"(\d{1,2}|[一二两三四五六七八九十]{1,3})月(?:[上中下]旬|[初中底末])?"
_MONTH = r"(?:(\d{4})年)?" + _MONTH_VALUE
_DAY = r"(?:\d{1,2}|[一二三四五六七八九十廿]{1,3})(?:日|号)?"
# Consume the full interval as a single span, even across line breaks. Never
# suppress a second date assertion elsewhere in the sentence.
_INTERVAL = rf"(?P<interval>(?:{_DAY})?\s*(?P<link>到|至|——?|[-–~～])\s*{_MONTH})?"
_SCENE_DATE = re.compile(rf"(?P<point>{_MONTH}){_INTERVAL}")
# Use the same grammar for the date being asserted and either alternative
# in a question, including ordinals, weekdays and clock times.
_CLOCK_NUMBER = r"[\d零〇一二两三四五六七八九十]{1,3}"
_CLOCK = (
    rf"(?:[子丑寅卯辰巳午未申酉戌亥]时|{_CLOCK_NUMBER}[点时]"
    rf"(?:半|[一三]刻|{_CLOCK_NUMBER}分(?:{_CLOCK_NUMBER}秒)?)?"
    r"|\d{1,2}[:：]\d{2}(?:[:：]\d{2})?)"
)
_HORIZONTAL_SPACE = r"[^\S\r\n]*"
_DATE_FIELDS = (
    _DAY,
    r"(?:的)?(?:最后|第)[\d一二三四五六七八九十廿]{1,3}天",
    r"(?:星期|周)[一二三四五六日天]",
    r"(?:的一个)?(?:凌晨|清晨|早晨|早上|上午|中午|下午|傍晚|夜里|晚上|深夜)",
    _CLOCK,
)
# A time immediately after the month starts with an hour, not a bare day.
_CALENDAR_FIELDS = "".join(rf"(?:{_HORIZONTAL_SPACE}{field})?" for field in _DATE_FIELDS)
_DATE_DETAILS = rf"(?:{_HORIZONTAL_SPACE}{_CLOCK}|{_CALENDAR_FIELDS})"
_DATE_TAIL = re.compile(_DATE_DETAILS + rf"了?{_HORIZONTAL_SPACE}")
_DATE_BOUNDARY = re.compile(rf"$|[，,。.!！；;：:\r\n{_QUOTE_ENDINGS}（(…]|——")
_TODAY_WORDING = r"(?:今天|今日|现在|此刻|如今|眼下)(?:已经是?|已是|正是|是|到了|仍是)?"
_DATE_GAP = r"\s*(?:[，,]\s*)?"
_TODAY = re.compile(_TODAY_WORDING + _DATE_GAP + "$")
# A question mark can follow an entire quotation or a choice between two
# dates. In both forms it belongs to the date, not to a later sentence.
_DATE_QUESTION = re.compile(
    rf"[{_QUOTE_ENDINGS}]?[^\S\n]*"
    rf"(?:[，,]\s*还是\s*[{_QUOTE_STARTS}]?(?:{_TODAY_WORDING}\s*)?"
    rf"{_MONTH}{_DATE_DETAILS}[{_QUOTE_ENDINGS}]?\s*)?[？?]"
)
# A dash can introduce a new predicate, but a single ambiguous character
# after the second date is not evidence of a new clause.
_NEXT_DATE_PREDICATE = re.compile(
    _DATE_DETAILS + r"\s*(?:[你我他她]们?)?(?:是|[才将就还再][会要能是可])"
)
_DATE_ANCHOR = re.compile(_TODAY_WORDING)
# Direct policy claims also support years before 1000 and exact numeric days.
_DIRECT_DATE = re.compile(rf"{_DATE_GAP}(?P<point>(?:(\d{{1,4}})年)?{_MONTH_VALUE}){_INTERVAL}")
_NUMERIC_DAY = re.compile(_HORIZONTAL_SPACE + r"(\d{1,2})日")
_DATE_CLAUSE_BOUNDARY = re.compile(r"[。！？.!?\n；;，,]")
_LUNAR_DATE = re.compile(r"(?:农历|阴历)(?:算)?$")


def _uses_lunar_calendar(prefix: str) -> bool:
    # Only the immediately preceding calendar qualifier can change the frame.
    clause = _DATE_CLAUSE_BOUNDARY.split(prefix.rstrip("，, \t\n"))[-1]
    return bool(_LUNAR_DATE.search(clause) and not re.search(r"非|不|并未|没有", clause))


def _is_date_assertion(
    match: re.Match[str], before: str, *, anchored: bool, unquoted: bool = False,
) -> bool:
    text = match.string
    if match["interval"] and not (
        anchored and match["link"] == "——" and _NEXT_DATE_PREDICATE.match(text, match.end())
    ):
        return False
    # Require a complete predicate or a dateline. A date modifying a noun
    # ("今天是三月那笔债的还款日") is not an assertion about today's month.
    # Finish parsing the clock before testing punctuation. Otherwise a
    # rejected modifier can backtrack to a colon inside the clock.
    tail = _DATE_TAIL.match(text, match.end("point"))
    if not tail or not _DATE_BOUNDARY.match(text, tail.end()):
        return False
    if _DATE_QUESTION.match(text, tail.end()):
        return False
    # A symmetric double quote can also open a title modifying the date.
    if text.startswith('"', tail.end()):
        if unquoted or not any(
            quote.start() < match.start("point") and quote.end() == tail.end() + 1
            for quote in _QUOTED_TEXT.finditer(text)
        ):
            return False
    if _uses_lunar_calendar(before):
        return False
    clause = _DATE_CLAUSE_BOUNDARY.split(before)[-1]
    return not re.search(r"假如|假设|如果|倘若|要是|也许|可能|计划|准备|打算|预计", clause)


def _date_parts(match: re.Match[str]) -> tuple[Optional[int], Optional[int]]:
    raw_month = match[3]
    month = int(raw_month) if raw_month.isdecimal() else _chinese_number(raw_month)
    return _int_or_none(match[2]), month


def anchored_date_conflict(clause: re.Match[str], today: date, *, source: str) -> bool:
    """Direct narration only. The caller already excludes quoted and uncertain clauses."""
    text = clause.string
    # Require the temporal subject itself. A date embedded in someone
    # else's report, belief or written text is not a narrator assertion.
    subject = clause.start() + len(clause[0]) - len(clause[0].lstrip())
    anchor = _DATE_ANCHOR.match(text, subject, clause.end())
    if not anchor:
        return False
    # Only the anchor comes from direct narration. A quoted title or
    # alternative can complete the predicate without asserting a date.
    match = _DIRECT_DATE.match(source, anchor.end())
    if not match:
        return False
    year, month = _date_parts(match)
    day = _NUMERIC_DAY.match(source, match.end("point")) if match[2] and match[3].isdecimal() else None
    if (
        year in (None, today.year)
        and month in (None, today.month)
        and (not day or int(day[1]) == today.day)
    ):
        return False
    # Include an adjacent calendar qualifier ("按农历，今天…"), but don't
    # rescan the entire story for each explicit return to the present.
    start = clause.start()
    while start and text[start - 1] in "，, \t\n":
        start -= 1
    while start and not _DATE_CLAUSE_BOUNDARY.match(text, start - 1):
        start -= 1
    return _is_date_assertion(match, text[start:anchor.start()], anchored=True, unquoted=True)


def _is_current_date_claim(text: str, match: re.Match[str]) -> bool:
    start, end = match.span("point")
    prefix = text[:start]
    anchor = _TODAY.search(prefix)
    before = prefix[:anchor.start()] if anchor else prefix
    if not _is_date_assertion(match, before, anchored=anchor is not None):
        return False
    if not anchor and not re.search(r"(?:^|[。！？.!?\n])\s*$", before):
        return False
    if not anchor and _OTHER_YEAR_PREFIX.search(before):
        return False
    return not _inside_document_quote(text, start) and _narrative_is_current(text, end)


_ACTIVE_VERBS = (
    "走",
    "跑",
    "来到",
    "进入",
    "拍",
    "说",
    "问",
    "答",
    "笑",
    "拿",
    "递",
    "决定",
    "参加",
    "主持",
    "工作",
)
_TRANSITION_WORDS = (
    "转任",
    "转行",
    "离职",
    "辞职",
    "退休",
    "晋升",
    "被任命",
    "出任",
    "竞聘",
    "改行",
    "成为",
    "卸任",
)
_ROLLBACK_WORDS = (
    "尚未",
    "还没有",
    "仍未",
    "没有办理",
    "未办理",
    "未完成",
    "重新提交",
    "再去提交",
    "准备办理",
    "计划办理",
)
_ROLE_TITLES = (
    "副校长",
    "校长",
    "老师",
    "教师",
    "教授",
    "医生",
    "律师",
    "产品经理",
    "工程师",
    "创业者",
    "导演",
    "摄影师",
    "剪辑师",
    "记者",
    "护士",
    "会计",
    "警察",
    "军人",
    "导师",
    "社区协调员",
    "同事",
    "父亲",
    "母亲",
)
_CHINESE_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}


def _sanitize_timeline_entry(value: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(value, Mapping):
        return None
    entry = copy.deepcopy(dict(value))
    entry["summary"] = sanitize_authoritative_financial_clauses(
        _text(entry.get("summary"))
    )
    entry["choice"] = sanitize_authoritative_financial_clauses(
        _text(entry.get("choice"))
    )
    return entry


def _sanitize_record_map(value: Any) -> Dict[str, Dict[str, Any]]:
    if not isinstance(value, Mapping):
        return {}
    return {
        str(key): copy.deepcopy(dict(record))
        for key, record in value.items()
        if isinstance(record, Mapping) and not is_authoritative_financial_record(record)
    }


@dataclass(frozen=True)
class ContinuityIssue:
    code: str
    category: str
    subject: str
    expected: str
    observed: str
    message: str


@dataclass
class ContinuityValidationResult:
    passed: bool
    issues: List[ContinuityIssue] = field(default_factory=list)

    @property
    def fix_instructions(self) -> str:
        if not self.issues:
            return ""
        lines = ["\n\n【权威事实账本冲突，必须修正后重新生成】"]
        for issue in self.issues:
            lines.append(f"- {issue.subject}：{issue.message}")
        lines.append("不得用新叙事覆盖账本；合法变化必须在故事中明确交代后再提交。")
        return "\n".join(lines)


class ContinuityLedger:
    """Versioned continuity authority stored inside ``PlayerState``."""

    def __init__(self, data: Optional[Mapping[str, Any]] = None):
        raw = copy.deepcopy(dict(data or {}))
        self.version = int(raw.get("version") or LEDGER_VERSION)
        self.immutable_identities: Dict[str, Dict[str, Any]] = dict(
            raw.get("immutable_identities") or {}
        )
        self._writing_days_only = False
        self.timeline = [
            entry
            for value in list(raw.get("timeline") or [])
            if (entry := _sanitize_timeline_entry(value)) is not None
        ]
        self.completed_events = _sanitize_record_map(raw.get("completed_events"))
        mutable = dict(raw.get("mutable_states") or {})
        self.mutable_states: Dict[str, Dict[str, Dict[str, Any]]] = {
            "health": _sanitize_record_map(mutable.get("health")),
            "relationships": _sanitize_record_map(mutable.get("relationships")),
            "facts": _sanitize_record_map(mutable.get("facts")),
        }
        self.corrections: List[Dict[str, Any]] = list(raw.get("corrections") or [])
        self.conflicts: List[Dict[str, Any]] = list(raw.get("conflicts") or [])

    @classmethod
    def from_player_state(cls, player_state: Any) -> "ContinuityLedger":
        stored = _value(player_state, "continuity_ledger", {})
        ledger = cls(stored if isinstance(stored, Mapping) else {})
        ledger.seed_authoritative_identities(player_state)
        ledger.rebuild_timeline_from_round_history(player_state)
        return ledger

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "ContinuityLedger":
        return cls.from_player_state(state)

    def project_current_player(self, player_state: Any) -> bool:
        """Project only who is the player. Never drop a person or their recorded facts."""
        from src.game.profile_name import looks_like_generated_session_name

        saved = _value(player_state, "player_name", "")
        current = saved.strip() if isinstance(saved, str) else ""
        # A prompt may resolve a display label or a character mentioned in
        # prose. Neither is evidence that a saved protagonist has changed.
        source = _value(player_state, "saved_player_name", current)
        if not current or current != source or looks_like_generated_session_name(current):
            return False
        previous = [
            name for name, row in self.immutable_identities.items()
            if name != current and isinstance(row, dict)
            and row.get("canonical_name") == name
            and isinstance(row.get("relationships"), list)
            and "主角" in row["relationships"]
        ]
        if not previous:
            return False

        # A cold legacy snapshot may have filled player_name from the
        # original save. Both the saved field and the prompt must agree.
        from config.prompts.story_prompts import resolve_protagonist_name

        settings = _value(player_state, "character_settings", None)
        if not isinstance(settings, dict) or resolve_protagonist_name(
            {"player_name": current}, settings, None
        ) != current:
            return False

        # The stored row can combine two people. Compare only structured
        # origins and roles, never infer identity from the story text.
        profile = ContinuityLedger()
        profile.seed_authoritative_identities(player_state)
        changed = False
        for name in previous:
            row = self.immutable_identities[name]
            player = row.get("source") == {"kind": "character_settings", "path": "player_state"}
            declared = profile.immutable_identities.get(name)
            if declared and "主角" in declared["relationships"]:
                continue
            if not player and (not declared or declared["source"] != row.get("source")):
                continue
            # Other facts can be shared with a namesake, even a single
            # occupation. Only the player label and its age belong to this edit.
            row["relationships"] = [item for item in row["relationships"] if item != "主角"]
            if player:
                row["age_baseline"] = None
            changed = True
        return changed

    def seed_authoritative_identities(self, player_state: Any) -> None:
        settings = _value(player_state, "character_settings", {}) or {}
        if not isinstance(settings, Mapping):
            settings = {}

        player_name = _text(_value(player_state, "player_name", ""))
        if player_name:
            occupation = settings.get("occupation") or settings.get("background") or {}
            role = ""
            employer = ""
            if isinstance(occupation, Mapping):
                role = _text(occupation.get("occupation") or occupation.get("role"))
                employer = _text(occupation.get("employer"))
            self._seed_identity(
                player_name,
                roles=[role] if role else [],
                relationships=["主角"],
                description=employer,
                age_baseline=_opening_age(settings, player_state),
                life_status="alive",
                source_path="player_state",
            )

        for person in extract_required_key_people(settings):
            self._seed_identity(
                person["name"],
                roles=[person.get("role", "")],
                relationships=[person.get("relationship", "")],
                description="；".join(
                    part
                    for part in [
                        person.get("relationship_desc", ""),
                        person.get("description", ""),
                    ]
                    if part
                ),
                life_status=_life_status(person),
                source_path="character_settings.relationships.key_people",
            )

        family = settings.get("family") or {}
        family_members: Iterable[Any] = []
        if isinstance(family, Mapping):
            family_members = family.get("family_members") or family.get("members") or []
        if isinstance(family_members, list):
            for member in family_members:
                if not isinstance(member, Mapping):
                    continue
                name = _text(member.get("name"))
                if not name:
                    continue
                role = _text(member.get("role") or member.get("relation"))
                relationship = _text(member.get("relationship") or role)
                description = _text(
                    member.get("description") or member.get("relationship_desc")
                )
                self._seed_identity(
                    name,
                    roles=[role],
                    relationships=[relationship],
                    description=description,
                    life_status=_life_status(member),
                    source_path="character_settings.family.family_members",
                )

    def project_writing_days(
        self, days: list[dict[str, Any]], history: Iterable[Any] = (),
    ) -> set[str]:
        """Bind the validation copy to the accepted branch, including migrated rounds."""
        from src.ai.prompt_sanitizer import saved_story_ending
        from src.game.daily_timeline import weekly_slot

        def weekly_id(record: Mapping[str, Any]) -> str:
            week, turn = record.get("legacy_week"), record.get("legacy_round")
            if week is None or turn is None or isinstance(week, bool) or isinstance(turn, bool):
                return ""
            slot = weekly_slot(week, turn)
            return f"w{slot[0]}-r{slot[1]}" if slot is not None and min(slot) >= 0 else ""

        # Facts have no revision. A withdrawn sibling or a reused weekly
        # position still makes the source ambiguous after the timeline rolls off.
        sources: set[str] = set()
        hidden: set[str] = set()
        for record in history or days:
            if not isinstance(record, Mapping):
                continue
            for key in {_text(record.get("event_id")), weekly_id(record)} - {""}:
                if key in sources:
                    hidden.add(key)
                sources.add(key)

        committed = {
            _text(row.get("event_id")): row
            for row in self.timeline
            if row.get("status", "committed") == "committed" and row.get("event_id")
        }
        visible = []
        accepted = {_text(day.get("event_id")) for day in days}
        for day in days:
            event_id = _text(day.get("event_id"))
            if "legacy_week" in day and "legacy_round" in day:
                event_id = weekly_id(day)
                if event_id and day.get("_weekly_slot_reused"):
                    hidden.add(event_id)
                if not event_id or event_id in hidden:
                    continue
                accepted.add(event_id)
            entry = committed.get(event_id)
            if not entry:
                continue
            # A ledger entry predates subsequent text edits and cleared answers.
            # Keep its provenance, never its stale prose or decision.
            visible.append(
                dict(
                    entry,
                    date_info={
                        "story_date": day.get("story_date"),
                        "day_index": day["day_index"],
                    },
                    # Historical terms belong to the ordered thread passages.
                    # A second, independent excerpt can undo a later amendment.
                    summary=(
                        saved_story_ending(_text(day.get("event_description")), 200)
                        if day is days[-1] else ""
                    ),
                    choice=day["choice"],
                )
            )
        hidden.update({
            _text(row.get("event_id")) for row in self.timeline if _text(row.get("event_id"))
        } - {_text(row.get("event_id")) for row in visible})
        hidden.update(sources - accepted)
        self.timeline = visible
        self._writing_days_only = True
        # Only erase facts that can be traced to a hidden entry. The ledger
        # can also hold initial facts and entries older than its timeline.
        if hidden:
            for records in (self.completed_events, *self.mutable_states.values()):
                for key, record in list(records.items()):
                    if _text(record.get("source_event_id")) in hidden:
                        del records[key]
        return hidden

    def rebuild_timeline_from_round_history(self, player_state: Any) -> None:
        """Seed legacy saves from durable completed-round records once.

        Historical prose is evidence, not a newly extracted fact. Rebuilding only the
        committed timeline retains the exact player choice without inventing semantic
        facts from old generated text.
        """
        if self.timeline:
            return

        round_history = _value(player_state, "round_history", [])
        if not isinstance(round_history, list):
            return

        current_week = _int_or_none(_value(player_state, "week", None))
        current_round = _int_or_none(_value(player_state, "current_round", None))
        current_position = (
            (current_week, current_round)
            if current_week is not None and current_round is not None
            else None
        )

        records: List[tuple[int, int, Mapping[str, Any]]] = []
        for item in round_history:
            if not isinstance(item, Mapping):
                continue
            week = _int_or_none(item.get("week"))
            round_number = _int_or_none(item.get("round"))
            if week is None or round_number is None or week < 0 or round_number < 0:
                continue
            if current_position is not None and (week, round_number) >= current_position:
                continue
            records.append((week, round_number, item))

        for week, round_number, record in sorted(records, key=lambda item: item[:2]):
            event_description = _text(record.get("event_description"))
            continuation = _text(record.get("story_continuation"))
            record_date_info = record.get("date_info")
            date_info: Mapping[str, Any] = (
                record_date_info if isinstance(record_date_info, Mapping) else {}
            )
            record_effects = record.get("effects")
            effects: Mapping[str, Any] = (
                record_effects if isinstance(record_effects, Mapping) else {}
            )
            story_text = "\n\n".join(
                part for part in (event_description, continuation) if part
            )
            self.record_committed_event(
                event_id=f"w{week}-r{round_number}",
                week=week,
                round_number=round_number,
                date_info=date_info,
                summary=_text(record.get("summary")),
                choice=_text(record.get("choice")),
                story_text=story_text,
                fact_updates=[],
                effects=effects,
            )

    def _seed_identity(
        self,
        name: str,
        *,
        roles: Iterable[str],
        relationships: Iterable[str],
        description: str,
        life_status: str,
        source_path: str,
        age_baseline: Optional[int] = None,
    ) -> None:
        clean_name = _text(name)
        if not clean_name:
            return
        role_values = _unique_text(roles)
        relationship_values = _unique_text(relationships)
        existing = self.immutable_identities.get(clean_name)
        if existing:
            existing["roles"] = _unique_text(
                list(existing.get("roles") or []) + role_values
            )
            existing["relationships"] = _unique_text(
                list(existing.get("relationships") or []) + relationship_values
            )
            if existing.get("life_status") != "deceased" and life_status == "deceased":
                existing["life_status"] = "deceased"
            return
        self.immutable_identities[clean_name] = {
            "canonical_name": clean_name,
            "aliases": [],
            "roles": role_values,
            "relationships": relationship_values,
            "description": description,
            "life_status": life_status,
            "age_baseline": age_baseline,
            "source": {"kind": "character_settings", "path": source_path},
        }

    def to_dict(self) -> Dict[str, Any]:
        timeline = [
            entry
            for value in self.timeline[-MAX_TIMELINE_ENTRIES:]
            if (entry := _sanitize_timeline_entry(value)) is not None
        ]
        return {
            "version": LEDGER_VERSION,
            "immutable_identities": copy.deepcopy(self.immutable_identities),
            "timeline": timeline,
            "completed_events": _sanitize_record_map(self.completed_events),
            "mutable_states": {
                category: _sanitize_record_map(self.mutable_states.get(category))
                for category in ("health", "relationships", "facts")
            },
            "corrections": copy.deepcopy(self.corrections),
            "conflicts": copy.deepcopy(self.conflicts[-MAX_CONFLICTS:]),
        }

    def persist(self, player_state: Any) -> None:
        data = self.to_dict()
        if isinstance(player_state, dict):
            player_state["continuity_ledger"] = data
        else:
            player_state.continuity_ledger = data

    def build_constraints_text(self, language: str = "zh") -> str:
        if language != "zh":
            return self._build_constraints_en()
        lines = ["\n【权威连续性事实账本 — 叙事不得覆盖，只能通过明确事件变更】"]
        if self.immutable_identities:
            lines.append("不可变身份：")
            for name, identity in self.immutable_identities.items():
                facts = _unique_text(
                    list(identity.get("roles") or [])
                    + list(identity.get("relationships") or [])
                    + (["已去世"] if identity.get("life_status") == "deceased" else [])
                )
                if identity.get("age_baseline") is not None:
                    facts.append(f"初始年龄{identity['age_baseline']}岁")
                lines.append(f"- {name}：{'；'.join(facts) or 'canonical identity'}")
        if self.timeline:
            lines.append(
                "历史片段（以其后变更为准，玩家选择不代表已办成）："
                if self._writing_days_only else "最近已提交时间线："
            )
            for entry in self.timeline[-8:]:
                summary = sanitize_authoritative_financial_clauses(
                    _text(entry.get("summary"))
                )
                choice = sanitize_authoritative_financial_clauses(
                    _text(entry.get("choice"))
                )
                evidence = summary or choice or "已提交事件"
                if self._writing_days_only and not summary and choice:
                    evidence = f"玩家已选择：{choice}"
                elif choice and choice != summary:
                    evidence += f"；玩家已选择：{choice}"
                lines.append(
                    f"- [{entry.get('event_id')}] {_date_label(entry.get('date_info') or {})}："
                    f"{evidence}"
                )
        if self.completed_events:
            lines.append("已完成事件（不得回滚成未办理）：")
            for record in list(self.completed_events.values())[-12:]:
                if is_authoritative_financial_record(record):
                    continue
                lines.append(
                    f"- {record.get('subject')}：{record.get('fact')}"
                    f"（来源 {record.get('source_event_id')}）"
                )
        for category, title in (("health", "当前健康"), ("relationships", "当前关系")):
            records = self.mutable_states.get(category) or {}
            if records:
                lines.append(f"{title}（变化必须有来源事件）：")
                for subject, record in records.items():
                    if is_authoritative_financial_record(record):
                        continue
                    lines.append(
                        f"- {subject}：{record.get('fact')}（来源 {record.get('source_event_id')}）"
                    )
        current_facts = self.mutable_states.get("facts") or {}
        if current_facts:
            lines.append("当前可变事实（变化必须有来源事件）：")
            for record in list(current_facts.values())[-20:]:
                if is_authoritative_financial_record(record):
                    continue
                lines.append(
                    f"- [{record.get('category')}] {record.get('subject')}：{record.get('fact')}"
                    f"（来源 {record.get('source_event_id')}）"
                )
        return "\n".join(lines)

    def _build_constraints_en(self) -> str:
        lines = [
            "\n[Authoritative Continuity Ledger - narrative cannot overwrite these facts]"
        ]
        for name, identity in self.immutable_identities.items():
            facts = list(identity.get("roles") or []) + list(
                identity.get("relationships") or []
            )
            if identity.get("life_status") == "deceased":
                facts.append("deceased")
            lines.append(f"- {name}: {'; '.join(facts) or 'canonical identity'}")
        return "\n".join(lines)

    def validate_story(
        self,
        story_text: str,
        *,
        date_info: Mapping[str, Any],
        week: int,
        round_number: int,
    ) -> ContinuityValidationResult:
        if not story_text:
            return ContinuityValidationResult(passed=True)
        issues: List[ContinuityIssue] = []
        issues.extend(self._validate_dates(story_text, date_info))
        issues.extend(self._validate_ages(story_text, date_info))
        issues.extend(self._validate_identities(story_text))
        issues.extend(self._validate_canonical_role_ownership(story_text))
        issues.extend(self._validate_completed_events(story_text))
        return ContinuityValidationResult(passed=not issues, issues=issues)

    def _validate_dates(
        self, story_text: str, date_info: Mapping[str, Any]
    ) -> List[ContinuityIssue]:
        expected_year = _int_or_none(date_info.get("year"))
        expected_month = _int_or_none(date_info.get("month"))
        issues = []
        for match in _SCENE_DATE.finditer(story_text):
            if not _is_current_date_claim(story_text, match):
                continue
            year, month = _date_parts(match)
            if month is None:
                continue
            observed = match["point"]
            if (
                expected_year is not None and year is not None and year != expected_year
            ) or (expected_month is not None and month != expected_month):
                expected = f"{expected_year or ''}年{expected_month or '?'}月"
                issues.append(
                    ContinuityIssue(
                        code="date_mismatch",
                        category="timeline",
                        subject="当前日期",
                        expected=expected,
                        observed=observed,
                        message=f"账本当前日期为{expected}，正文却写成{observed}",
                    )
                )
        return issues

    def _validate_ages(
        self, story_text: str, date_info: Mapping[str, Any]
    ) -> List[ContinuityIssue]:
        expected_age = _int_or_none(date_info.get("age"))
        if expected_age is None:
            return []
        issues = []
        for name, identity in self.immutable_identities.items():
            # date_info.age belongs to the player, not every named NPC. An
            # NPC baseline is not an authoritative age for the current day.
            if "主角" not in identity.get("relationships", []):
                continue
            patterns = [
                rf"([0-9]{{1,3}}|[一二两三四五六七八九十]{{1,4}})岁的{re.escape(name)}",
                # Only direct assertions; arbitrary intervening text also
                # matches a relative's age, negation, or speculation.
                rf"{re.escape(name)}(?:\s|如今|今年|现在|此刻|现年|眼下|年方|年仅|已经|只有|才|刚满|已满|已是|是|刚|已|那时|当时|当年|曾经)*([0-9]{{1,3}}|[一二两三四五六七八九十]{{1,4}})岁",
            ]
            matches = sorted(
                (match for pattern in patterns for match in re.finditer(pattern, story_text)),
                key=lambda match: match.start(),
            )
            for match in matches:
                # Check local modality before the carried narrative time frame.
                # A recalled age must not stop us checking subsequent current
                # claims, nor may an earlier correct age hide a later drift.
                clause = re.split(
                    r"[。！？.!?\n；;]|但事实上|但实际上|事实上|实际上",
                    story_text[:match.end()],
                )[-1]
                # A current-time word inside an if-clause is still hypothetical.
                # Ambiguous language is not sufficient for a deterministic
                # hard rejection; the semantic consistency pass remains shared.
                if re.search(r"假如|假设|如果|倘若|要是|若是|也许|可能|仿佛|好像|似乎|听说|据说|并非|不是|未满|不到", clause):
                    continue
                if re.match(r"(?:时|以后|之后|之前)", story_text[match.end():]):
                    continue
                if _inside_document_quote(story_text, match.start()):
                    continue
                if not _narrative_is_current(story_text, match.end()):
                    continue
                observed_age = (
                    int(match.group(1))
                    if match.group(1).isdigit()
                    else _chinese_number(match.group(1))
                )
                if observed_age is not None and observed_age != expected_age:
                    issues.append(
                        ContinuityIssue(
                            code="age_mismatch",
                            category="identity",
                            subject=name,
                            expected=str(expected_age),
                            observed=str(observed_age),
                            message=f"权威年龄为{expected_age}岁，正文写成{observed_age}岁",
                        )
                    )
                    break
        return issues

    def _validate_identities(self, story_text: str) -> List[ContinuityIssue]:
        issues: List[ContinuityIssue] = []
        for name, identity in self.immutable_identities.items():
            if name not in story_text:
                continue
            if identity.get(
                "life_status"
            ) == "deceased" and self._has_active_deceased_action(story_text, name):
                issues.append(
                    ContinuityIssue(
                        code="deceased_active",
                        category="identity",
                        subject=name,
                        expected="已去世，只能在回忆/梦境/资料中出现",
                        observed="当前场景主动行为",
                        message="已去世人物在非回忆场景中执行主动行为",
                    )
                )

            current_career = self.mutable_states.get("facts", {}).get(
                f"career:{name}", {}
            )
            roles = _unique_text(
                [current_career.get("fact")]
                if current_career.get("fact")
                else identity.get("roles") or []
            )
            if not roles:
                continue
            segment = _context_window(story_text, name, 28)
            observed_roles = _extract_role_claims(segment, name)
            conflicting = [
                role
                for role in observed_roles
                if not any(role in expected or expected in role for expected in roles)
                and role not in identity.get("relationships", [])
            ]
            if conflicting and not any(word in segment for word in _TRANSITION_WORDS):
                issues.append(
                    ContinuityIssue(
                        code="identity_role_conflict",
                        category="identity",
                        subject=name,
                        expected="、".join(roles),
                        observed="、".join(conflicting),
                        message=(
                            f"账本身份为{'、'.join(roles)}，正文无过渡地改成"
                            f"{'、'.join(conflicting)}"
                        ),
                    )
                )
        return issues

    def _has_active_deceased_action(self, story_text: str, name: str) -> bool:
        for match in re.finditer(re.escape(name), story_text):
            start = max(0, match.start() - 28)
            end = min(len(story_text), match.end() + 28)
            segment = story_text[start:end]
            if any(word in segment for word in _MEMORY_WORDS):
                continue
            after = story_text[match.end() : min(len(story_text), match.end() + 18)]
            if any(verb in after for verb in _ACTIVE_VERBS):
                return True
        return False

    def _validate_canonical_role_ownership(
        self, story_text: str
    ) -> List[ContinuityIssue]:
        """Reject transferring a canonical person's role to a replacement name."""
        issues: List[ContinuityIssue] = []
        for canonical_name, identity in self.immutable_identities.items():
            for role in _unique_text(identity.get("roles") or []):
                if len(role) < 2 or role not in story_text:
                    continue
                # Search each role independently. An ambiguous mention must
                # not consume a later, explicit reassignment.
                for mention in re.finditer(re.escape(role), story_text):
                    match = _ROLE_NAME.match(story_text, mention.end())
                    if not match:
                        continue
                    observed_name = match.group("name")
                    if observed_name == canonical_name or (
                        len(observed_name) < len(canonical_name)
                        and story_text.startswith(canonical_name, match.start("name"))
                    ):
                        continue
                    if not _is_role_name_claim(
                        match, canonical_name, self.immutable_identities
                    ):
                        continue
                    issues.append(
                        ContinuityIssue(
                            code="canonical_name_conflict",
                            category="identity",
                            subject=canonical_name,
                            expected=f"{role}{canonical_name}",
                            observed=observed_name,
                            message=(
                                f"账本规定{role}的 canonical name 是{canonical_name}，"
                                f"正文却把该身份转给{observed_name}"
                            ),
                        )
                    )
        return issues

    def _validate_completed_events(self, story_text: str) -> List[ContinuityIssue]:
        issues = []
        for record in self.completed_events.values():
            subject = _text(record.get("subject"))
            if not subject or subject not in story_text:
                continue
            segment = _context_window(story_text, subject, 40)
            rollback = next((word for word in _ROLLBACK_WORDS if word in segment), "")
            if rollback:
                issues.append(
                    ContinuityIssue(
                        code="completed_event_rollback",
                        category="timeline",
                        subject=subject,
                        expected=_text(record.get("fact")),
                        observed=rollback,
                        message=(
                            f"事件已在{record.get('source_event_id')}提交完成，正文却回滚为“{rollback}”"
                        ),
                    )
                )
        return issues

    def record_committed_event(
        self,
        *,
        event_id: str,
        week: int,
        round_number: int,
        date_info: Mapping[str, Any],
        summary: str,
        choice: str,
        story_text: str,
        fact_updates: Iterable[Mapping[str, Any]],
        effects: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        if any(entry.get("event_id") == event_id for entry in self.timeline):
            return False
        if self.timeline:
            previous = self.timeline[-1]
            if (week, round_number) < (
                int(previous.get("week", 0)),
                int(previous.get("round", 0)),
            ):
                self._append_conflict(
                    code="timeline_regression",
                    subject=event_id,
                    expected=f">= {previous.get('event_id')}",
                    observed=f"w{week}-r{round_number}",
                    source_event_id=event_id,
                    week=week,
                    round_number=round_number,
                    story_text=story_text,
                )
                return False
        self.timeline.append(
            {
                "sequence": len(self.timeline),
                "event_id": event_id,
                "week": week,
                "round": round_number,
                "date_info": dict(date_info),
                "summary": sanitize_authoritative_financial_clauses(summary),
                "choice": sanitize_authoritative_financial_clauses(choice),
                "effects": copy.deepcopy(dict(effects or {})),
                "story_hash": _story_hash(story_text),
                "status": "committed",
            }
        )
        self.timeline = self.timeline[-MAX_TIMELINE_ENTRIES:]
        self.commit_fact_updates(
            event_id=event_id,
            week=week,
            round_number=round_number,
            story_text=story_text,
            fact_updates=fact_updates,
        )
        return True

    def commit_fact_updates(
        self,
        *,
        event_id: str,
        week: int,
        round_number: int,
        story_text: str,
        fact_updates: Iterable[Mapping[str, Any]],
    ) -> List[Dict[str, Any]]:
        accepted: List[Dict[str, Any]] = []
        for update in fact_updates:
            action = _text(update.get("action") or "new")
            subject = _text(update.get("subject"))
            category = _text(update.get("category") or "fact").lower()
            fact = _text(update.get("fact") or update.get("description"))
            if not subject or not fact or action == "remove":
                continue
            if is_authoritative_financial_record(update):
                continue
            if (
                category in {"identity", "immutable_identity", "role"}
                and subject in self.immutable_identities
            ):
                identity = self.immutable_identities[subject]
                canonical = "；".join(
                    _unique_text(
                        list(identity.get("roles") or [])
                        + list(identity.get("relationships") or [])
                    )
                )
                if fact not in canonical and canonical not in fact:
                    self._append_conflict(
                        code="immutable_identity_update",
                        subject=subject,
                        expected=canonical,
                        observed=fact,
                        source_event_id=event_id,
                        week=week,
                        round_number=round_number,
                        story_text=story_text,
                    )
                    continue

            record = {
                "subject": subject,
                "fact": fact,
                "category": category,
                "source_event_id": event_id,
                "effective_week": week,
                "effective_round": round_number,
                "source_story_hash": _story_hash(story_text),
            }
            if category in {"completed", "completed_event", "completion", "milestone"}:
                self.completed_events[subject] = record
            elif category in {"health", "physical_state", "medical"}:
                self.mutable_states["health"][subject] = record
            elif category in {
                "relationship",
                "relationships",
                "relationship_state",
                "social_dynamic",
            }:
                self.mutable_states["relationships"][subject] = record
            else:
                self.mutable_states["facts"][f"{category}:{subject}"] = record
            accepted.append(record)
        return accepted

    def _append_conflict(
        self,
        *,
        code: str,
        subject: str,
        expected: str,
        observed: str,
        source_event_id: str,
        week: int,
        round_number: int,
        story_text: str,
    ) -> None:
        self.conflicts.append(
            {
                "code": code,
                "subject": subject,
                "expected": expected,
                "observed": observed,
                "source_event_id": source_event_id,
                "week": week,
                "round": round_number,
                "source_story_hash": _story_hash(story_text),
            }
        )
        self.conflicts = self.conflicts[-MAX_CONFLICTS:]

    def record_validation_conflicts(
        self,
        issues: Iterable[ContinuityIssue],
        *,
        week: int,
        round_number: int,
        story_text: str,
    ) -> None:
        source_event_id = f"candidate-w{week}-r{round_number}"
        for issue in issues:
            self._append_conflict(
                code=issue.code,
                subject=issue.subject,
                expected=issue.expected,
                observed=issue.observed,
                source_event_id=source_event_id,
                week=week,
                round_number=round_number,
                story_text=story_text,
            )


def _value(source: Any, key: str, default: Any) -> Any:
    if isinstance(source, Mapping):
        return source.get(key, default)
    return getattr(source, key, default)


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _unique_text(values: Iterable[Any]) -> List[str]:
    result: List[str] = []
    for value in values:
        text = _text(value)
        if text and text not in result:
            result.append(text)
    return result


def _opening_age(settings: Mapping[str, Any], player_state: Any) -> Optional[int]:
    """A missing ledger can be rebuilt years after the story began."""
    origin = settings.get("story_origin")
    projected = settings.get("age")
    initial = origin.get("starting_age") if isinstance(origin, Mapping) else None
    legacy = projected.get("age") if isinstance(projected, Mapping) else None
    if isinstance(legacy, str) and re.fullmatch(r"[0-9]{1,3}", legacy.strip()):
        legacy = int(legacy.strip())
    for age in (initial, legacy):
        if type(age) is int and 0 <= age <= 120:
            return age
    # Preserve compatibility with saves that only have the player field.
    return _int_or_none(_value(player_state, "age", None))


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value) if value is not None and str(value).strip() else None
    except (TypeError, ValueError):
        return None


def _life_status(person: Mapping[str, Any]) -> str:
    explicit = _text(person.get("life_status") or person.get("status")).lower()
    if explicit in {"deceased", "dead", "死亡", "去世", "已故"}:
        return "deceased"
    combined = "；".join(_text(value) for value in person.values())
    return "deceased" if any(word in combined for word in _DECEASED_WORDS) else "alive"


def _story_hash(story_text: str) -> str:
    return hashlib.sha256(story_text.encode("utf-8")).hexdigest()[:16]


def _date_label(date_info: Mapping[str, Any]) -> str:
    if date_info.get("story_date"):
        return str(date_info["story_date"])
    year = date_info.get("year", "")
    month = date_info.get("month", "")
    week = date_info.get("week_in_month", "")
    return f"{year}年{month}月第{week}周"


def _context_window(text: str, needle: str, radius: int) -> str:
    index = text.find(needle)
    if index < 0:
        return ""
    return text[max(0, index - radius) : min(len(text), index + len(needle) + radius)]


# Don't cross a vocative comma unless the next phrase explicitly names someone.
_ROLE_NAME = re.compile(
    r"[ \t]*(?:(?:[，,：:][ \t]*)?(?P<label>名叫|叫)[ \t]*|[：:][ \t]*)?"
    r"(?P<name>[\u4e00-\u9fff]{2,4}?)(?=(?P<action>说|走|拿|递|确认|负责)|和|与|[，。、；,.;\s]|$)"
)


def _is_role_name_claim(
    match: re.Match[str], owner: str, identities: Mapping[str, Any]
) -> bool:
    candidate = match.group("name")
    label = match.group("label")
    if label == "名叫":
        return True
    # 叫 can introduce a command (师傅叫陈澄拿表). It does not by itself
    # turn the following phrase into a name.
    if label == "叫" and (
        match.group("action") or (candidate[:-1] in identities and candidate[-1] in "来去")
    ):
        return False
    if candidate in identities:
        return True
    compound = candidate.startswith(_COMPOUND_SURNAMES)
    surname_length = 2 if compound else 1
    if owner.startswith(candidate[:surname_length]) and candidate[surname_length:] in (
        "先生", "女士", "师傅", "老师"
    ):
        return False
    if compound:
        return len(candidate) >= 3
    if candidate[0] not in _COMMON_SURNAMES or len(candidate) > 3:
        return False
    # 那 is a surname and a demonstrative. Punctuation or a conjunction
    # after 师傅那… is insufficient evidence for a new person.
    if candidate.startswith("那") and not label:
        return match.group("action") in ("说", "负责")
    return True


def _extract_role_claims(segment: str, name: str) -> List[str]:
    """Return role titles grammatically asserted about ``name`` in a short segment."""
    claims: List[str] = []
    escaped_name = re.escape(name)
    for title in _ROLE_TITLES:
        escaped_title = re.escape(title)
        # Require a local assertion or a delimited apposition. In
        # “说到顾长明，父亲放下钥匙” the father starts a new clause.
        modifier = (
            r"(?:(?:(?!是)[\u4e00-\u9fff]){1,10}的)?"
            if title in ("父亲", "母亲")
            else r"[\u4e00-\u9fff]{0,12}"
        )
        patterns = (
            rf"{escaped_name}(?:[，,:：]\s*|[\u4e00-\u9fff]{{0,2}}(?<!不))"
            rf"(?:是|作为|担任|出任|成了|成为|转任|身份是)(?!不是)[\u4e00-\u9fff]{{0,14}}"
            rf"{escaped_title}(?!的|[\u4e00-\u9fff]{{1,3}}来的)",
            rf"{escaped_name}[，,:：]\s*{modifier}{escaped_title}(?=[，,:：。；！？\s]|$)",
            rf"{escaped_title}{escaped_name}",
        )
        if any(re.search(pattern, segment) for pattern in patterns):
            claims.append(title)
    return claims


def _chinese_number(text: str) -> Optional[int]:
    if not text:
        return None
    if text == "十":
        return 10
    if "十" in text:
        left, right = text.split("十", 1)
        tens = _CHINESE_DIGITS.get(left, 1) if left else 1
        ones = _CHINESE_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if len(text) == 1:
        return _CHINESE_DIGITS.get(text)
    value = 0
    for char in text:
        digit = _CHINESE_DIGITS.get(char)
        if digit is None:
            return None
        value = value * 10 + digit
    return value
