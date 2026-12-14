"""Bounded, read-only scene planning from the selected timeline.

All hypotheses belong to the writer, never to the world validator. In particular
a possible consequence does not grant a character knowledge or change a save.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional

from src.ai.narrative import (
    CharacterArcEngine,
    ConflictTower,
    FateEchoDatabase,
    WorldBreathingEngine,
)
from src.game.daily_timeline import narrative_week
from src.ai.prompt_sanitizer import sanitize_persisted_life_vision

Record = dict[str, Any]


def _text(value: Any, limit: int = 100) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(sanitize_persisted_life_vision(value).split())[:limit]


def _records(value: Any) -> list[Record]:
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _mapping(value: Any) -> Record:
    return value if isinstance(value, dict) else {}


def daily_records(state: Mapping[str, Any]) -> list[Record]:
    timeline = _mapping(state.get("timeline"))
    if timeline.get("version") != 2:
        return []
    return _records(state.get("day_history"))


def recent_decisions(state: Mapping[str, Any]) -> list[Record]:
    days = daily_records(state)
    if not days:
        return _records(state.get("decision_history"))
    return [
        {"event": d.get("event_description") or "", "choice": _text(d.get("choice"), 200)}
        for d in days[-30:]
    ]


def _anchors(state: Record, settings: Record) -> Record:
    return {
        key: value
        for key, value in {
            "vision": _text(state.get("life_vision") or settings.get("life_vision"), 500),
            "conflict": _text(
                settings.get("core_conflict")
                or settings.get("conflict")
                or settings.get("life_conflict")
                or state.get("core_conflict"),
                200,
            ),
        }.items()
        if value
    }


def option_direction(state: Record, settings: Record, language: str) -> str:
    guidance = (
        "同一局面中给出三种有不同代价的行动，让每项保护或冒险失去不同的东西。"
        "依据主角当下所知和一贯选择，不泄露隐情，也不预定结果。"
        if language == "zh"
        else "Offer three different actions at this decision, each protecting or risking something distinct. "
        "Respect what the protagonist knows and has chosen. Do not reveal secrets or dictate outcomes."
    )
    return "\n" + guidance + "\n" + json.dumps(_anchors(state, settings), ensure_ascii=False)


def _memory(days: list[Record], allowed: Optional[set[str]]) -> tuple[Record, list[Record]]:
    people: dict[str, Record] = {}
    pending = []
    seen = set()
    entries: list[Record] = []
    # Traverse by story order, not completion time of asynchronous compression.
    for index in reversed(range(len(days))):
        day = days[index]
        if day.get("postprocessing_status") != "complete":
            continue
        narrative = _mapping(_mapping(day.get("postprocessing")).get("narrative"))
        memory = _mapping(narrative.get("narrative_memory"))
        for person in _records(memory.get("characters")):
            name = _text(person.get("name"), 50)
            if allowed is not None and name and name in allowed:
                fields = {
                    k: _text(person[k], 72)
                    for k in ("desire", "fear", "secret", "belief", "intention")
                    if person.get(k)
                }
                if any(fields.values()):
                    profile = people.setdefault(name, {})
                    for key, value in fields.items():
                        if value:
                            if key == "intention" and key not in profile:
                                profile["intent_week"] = (_day_number(day, 0) - 1) // 7
                            profile.setdefault(key, value)
        for item in _records(memory.get("consequences")):
            cause = _text(item.get("cause"), 160)
            if not cause or cause in seen or item.get("status") not in ("pending", "resolved"):
                continue
            seen.add(cause)
            effect = _text(item.get("possible_effect"), 120)
            involved = item.get("involved")
            if (
                allowed is not None
                and isinstance(involved, list)
                and any(_text(n) not in allowed for n in involved)
            ):
                continue
            if item["status"] == "pending" and effect:
                entries.append(
                    {
                        "id": str(len(seen)),
                        "cause": cause,
                        "expected_effect": effect,
                        "source_day": _day_number(day, index),
                        "trigger_conditions": {"min_week": (_day_number(day, 0) - 1) // 7},
                    }
                )
    current_week = _day_number(days[-1], len(days) - 1) // 7 if days else 0
    echoes = FateEchoDatabase.from_state_list(entries)
    for echo in echoes.check_triggers({"current_week": current_week}):
        pending.append(
            {
                "cause": echo["cause"],
                "possible_effect": echo["expected_effect"],
                "source_day": echo["source_day"],
            }
        )
    for profile in people.values():
        if profile.get("intention") == "closed":
            profile.pop("intention")
            profile.pop("intent_week", None)
    return people, pending


def _risks(pending: list[Record], count: int) -> list[Record]:
    if len(pending) < 2:
        return pending
    # With daily arrivals, a cursor measured only from the newest entry
    # can never catch the oldest. Reserve one turn per week for it.
    if len(pending) == 2 or count % 7 == 0:
        return [pending[0], pending[-1]]
    # Walk from the old end in passes of 1, 2, 4, ... turns. Every pass
    # starts over, so even a growing queue revisits earlier entries.
    turn = count - count // 7
    pass_start = 1 << (turn.bit_length() - 1)
    offset = (turn - pass_start) % (len(pending) - 2)
    return [pending[0], pending[-2 - offset]]


def pending_causes(days: list[Record]) -> list[str]:
    """Use the exact cause wording when closing a previously raised risk."""
    _, pending = _memory(_records(days), None)
    return list(
        dict.fromkeys(
            item["cause"] for item in _risks(pending, len(days)) + pending[-1:] + pending[:5]
        )
    )[:6]


def _day_number(day: Record, ordinal: int) -> int:
    index = day.get("day_index")
    return index + 1 if type(index) is int and index >= 0 else ordinal + 1


def _landmarks(days: list[Record], risk_days: set[int]) -> list[Record]:
    # Preserve both the first commitment and a consequential, older turning
    # point. The scene ending usually tells us more than the first 200 chars.
    def importance(index: int) -> tuple[int, bool]:
        d = days[index]
        changes = _mapping(d.get("effects_applied"))
        values = [*changes.values(), *_mapping(changes.get("relationships")).values()]
        score = sum(abs(v) for v in values if isinstance(v, int)) + (
            10 if d.get("recommendation_selected") is False else 0
        )
        return score, _day_number(d, index) in risk_days

    indices = set(range(max(0, len(days) - 4), len(days)))
    if len(days) > 4:
        indices.add(0)
        indices.update(sorted(range(1, len(days) - 4), key=importance, reverse=True)[:2])
    result = []
    for i in sorted(indices):
        day = days[i]
        story = day.get("event_description")
        result.append(
            {
                "day": _day_number(day, i),
                "choice": _text(day.get("choice"), 200),
                "ending": _text(story[-135:], 135) if isinstance(story, str) else "",
            }
        )
    return result


_BEATS = {
    "opening": (
        "从人物主动做的一件事切入，让代价初露。",
        "Open on a purposeful act with a first hint of its cost.",
    ),
    "reckoning": (
        "推进最迫切的旧矛盾，让结果改变下一步能做的事。",
        "Move the urgent thread forward, changing what remains possible.",
    ),
    "quiet": (
        "留出余波。让日常小动作或一次沉默改变关系的分寸，允许平静收尾。",
        "Leave room for aftermath. A small gesture or silence may shift a relationship. A quiet close is enough.",
    ),
    "initiative": (
        "让配角为自己的目的先行动，主角由此遇到新的阻力或助力。",
        "Let a supporting character pursue their own end, complicating or aiding the protagonist.",
    ),
    "echo": (
        "若前因仍成立，让旧选择以新的代价或意义回来，避免复演原场景。",
        "If still relevant, let a choice return with a new cost or meaning, without replaying the scene.",
    ),
    "pressure": (
        "让主角为愿望尝试新的办法，让已有矛盾改变形态。",
        "Let the protagonist try a new tactic, changing the shape of an existing conflict.",
    ),
}


def _dramatic_progress(
    state: Record, days: list[Record], protagonist: str, data: Record, zh: bool
) -> str:
    """Rebuild a branch-local view. No mutable engine survives a speculative request."""
    week = narrative_week(state)
    identity = str(data.get("thread_id") or "")
    active: set[int] = set()
    evidence: list[str] = []
    for i, day in enumerate(days):
        if day.get("postprocessing_status") != "complete":
            continue
        narrative = _mapping(_mapping(day.get("postprocessing")).get("narrative"))
        if identity and any(
            t.get("storyline_id") == identity and t.get("action") == "continues"
            for t in _records(narrative.get("storyline_updates"))
        ):
            active.add((_day_number(day, i) - 1) // 7)
        memory = _mapping(narrative.get("narrative_memory"))
        for person in _records(memory.get("characters")):
            turn = _text(person.get("turn"), 40)
            if protagonist and person.get("name") == protagonist and turn and turn not in evidence:
                evidence.append(turn)

    if evidence:
        engine = CharacterArcEngine()
        arc = engine.create_arc({"name": protagonist, "desire": data.get("vision", "")})
        for _ in evidence[-4:]:
            engine.process_event(arc, {"intensity": 1.0})
        idx = arc.current_phase.index
        data["arc"] = {
            "phase": (
                arc.current_phase.name
                if zh
                else ("baseline", "trigger", "struggle", "turn", "new baseline")[idx]
            ),
            "evidence": evidence[-2:],
        }

    if not active:
        return ""
    tower = ConflictTower()
    tower.add_conflict({"id": identity, "tier": 1})
    tower.add_conflict({"id": identity, "tier": 2})
    # Explicit gaps break the streak. Only escalate a still-current thread.
    for w in range(max(0, week - 4), week + 1):
        tower.record_weekly_activity(w, [identity] if w in active else [])
    if not tower.check_escalation():
        return ""
    return (
        "升级代价：同一矛盾持续数周，试着让原先有效的办法伤及另一项珍视的东西。"
        if zh
        else "Escalate the cost of this recurring conflict. Let an old tactic endanger something else the protagonist values."
    )


def _offstage(people: Record, names: list[str], week: int) -> list[str]:
    calendar = WorldBreathingEngine()
    for name in names:
        profile = people.get(name, {})
        if profile.get("intention"):
            calendar.register_event({"id": name, "trigger_week": profile["intent_week"]})
    return [event["id"] for event in calendar.get_active_events(week)]


def aftershock(day: Record) -> bool:
    effects = _mapping(day.get("effects_applied"))
    values = [effects.get("mood"), *_mapping(effects.get("relationships")).values()]
    return any(isinstance(v, int) and abs(v) >= 10 for v in values)


def scene_direction(
    state: Record,
    settings: Record,
    protagonist: str,
    cast: list[Record],
    threads: Optional[list[Record]],
    language: str,
) -> str:
    days = daily_records(state)
    names = [_text(p.get("name"), 50) for p in cast]
    names = [n for n in names if n and n != protagonist]
    people, consequences = _memory(days, set(names + [protagonist]))
    focus = sorted(
        _records(threads), key=lambda t: (not t.get("overdue"), t.get("importance") != "high")
    )
    latest = days[-1] if days else {}
    effects = _mapping(latest.get("effects_applied"))
    affected = _mapping(effects.get("relationships"))
    initiated = _offstage(people, names, narrative_week(state))
    candidates = initiated or [n for n in names if n in affected or n in people]
    if not days:
        beat = "opening"
    elif focus and focus[0].get("overdue"):
        beat = "reckoning"
    elif aftershock(latest) or len(days) % 5 == 3:
        beat = "quiet"
    elif consequences and len(days) % 2 == 0:
        beat = "echo"
    elif candidates and len(days) % 3:
        beat = "initiative"
    else:
        beat = "pressure"
    # Prefer a person with live stakes. Rotate through older open consequences
    # so a constant stream of recent events cannot hide an early decision.
    actor = next((n for n in candidates if n in affected), None)
    if not actor and candidates:
        actor = candidates[len(days) % len(candidates)]
    risks = _risks(consequences, len(days))
    data: dict[str, Any] = {
        **_anchors(state, settings),
        "selected_history": _landmarks(days, {risk["source_day"] for risk in risks}),
    }
    if focus:
        data["thread"] = _text(focus[0].get("description"), 180)
        data["thread_id"] = _text(focus[0].get("storyline_id"), 32)
    if actor:
        data["supporting_focus"] = actor
    if people:
        data["motives"] = {
            name: people[name] for name in (protagonist, actor) if name and name in people
        }
    if risks:
        data["open_risks"] = risks
    zh = language == "zh"
    pressure = _dramatic_progress(state, days, protagonist, data, zh)
    data.pop("thread_id", None)
    if initiated:
        data["initiative"] = (
            "场外行动：配角若仍有未了的打算，可先采取一步。通过现场痕迹让主角发现，不能把打算当作既成事实。"
            if zh
            else "Let the supporting character act on an outstanding intention. Show the trace of an action, without assuming a plan has already happened."
        )
    rule = (
        "【写作前的场景规划，仅供构思，严禁输出】以下资料只供参考。服从已发生事实、角色名单与今天的时间边界。"
        "旧记录按发生时理解，信念可能有误，隐情仅限知情人，可能后果尚未发生。\n"
        "先想清主角想得到什么、怕承认什么、谁另有打算。沿用仍有张力的矛盾，让过往行动引出今天具体的阻力或机会。"
        "选一个变化写透：谁改变了判断、关系或可行的下一步？用动作和言外之意让读者发现，避免旁白解释、强行反转或重复发问。"
        "保持第三人称和既定视角，让抉择自然留在现场，不替玩家作答。今日节奏建议："
        if zh
        else "[Private scene direction, never print] Treat the data as background subject to established facts, authorized cast and today's boundaries. "
        "Beliefs may be wrong. Respect who knows a secret. Risks have not happened. "
        "Consider the protagonist's desire and fear, and another person's independent agenda. "
        "Let earlier actions create a specific obstacle or opportunity. Deepen a living conflict. "
        "Show a shift in judgment, relationship or available action through behavior and subtext, without exposition or forced twists. "
        "Stay in the established third-person viewpoint. Leave one playable decision open. Suggested rhythm: "
    )
    return (
        rule
        + _BEATS[beat][0 if zh else 1]
        + pressure
        + "\n"
        + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    )


def daily_prefix_lines(history: Any) -> list[str]:
    """Keep cache keys independent of mutable summaries and speculative options."""
    lines = []
    for i, day in enumerate(_records(history)):
        story = day.get("event_description")
        if not isinstance(story, str) or not story.strip():
            continue
        ending = _text(story[-68:], 68)
        choice = _text(day.get("choice"), 60)
        # Never present part of a choice as the full action.
        if isinstance(day.get("choice"), str) and len(day["choice"]) > 60:
            choice = choice + "…"
        lines.append(f"[D{_day_number(day,i)}] …{ending} → {choice}\n")
    return lines
