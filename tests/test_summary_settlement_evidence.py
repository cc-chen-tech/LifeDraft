"""Real SDK and persisted rewards when a safety correction changes the summary's context."""

import json

import pytest

from scripts.model_smoke import _create_owned_fixture
from src.ai.budgets import measure_narrative_length, resolve_information_budget
from src.ai.professional_risk import find_unsafe_professional_claims
from src.ai.summary_quality import usable_summary
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from tests.story_snapshot_fixture import before_provider_reply
from tests.test_narrative_envelopes import loopback

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("story_edit_db")]


def _settle(kind, language, record, draft, earlier=None, *, excluded=None):
    _, game = _create_owned_fixture(language=language)
    database = get_game_db()
    weekly = kind == "week"
    answer = json.dumps({"summary": draft, "bonus_effects": {"mood": 9}}) if weekly else draft
    with loopback(answer) as (gen, calls):
        loop = GameLoop(language=language, ai_generator=gen)
        try:
            if weekly:
                records = [earlier, record] if earlier else [record]
                state = PlayerState(round_history=[
                    {"week": 0, "round": i, **row} for i, row in enumerate(records)
                ])
                loop.player_state = state
                loop._init_round_services()
                loop._finalizer.defer_post_week_enrichment = True
                loop._finalizer.finalize_week({})
            else:
                days = [
                    {
                        "day_index": n, "story_date": f"2026-01-{n+1:02}", "event_id": f"day-{n}",
                        "revision": 1, "status": "committed", "choice": "Wait",
                        "event_description": "下雨了。" if language == "zh" else "It rained.",
                    }
                    for n in range(28)
                ]
                if earlier:
                    days[-2].update(earlier)
                days[-1].pop("event_description")
                # Keep the same last choice (including no choice) as the weekly fixture.
                days[-1].pop("choice")
                days[-1].update(**record, summary_milestones=["long_term"])
                state = PlayerState(
                    week=4, timeline=build_daily_timeline(start_date="2026-01-01", day_index=28),
                    day_history=days,
                )
                loop.game_id = game
                loop.player_state = state
                try:
                    assert loop._generate_daily_milestone_summaries(days[-1], source_state=state)
                except ValueError as exc:
                    assert str(exc) == "incomplete_period_summary"
                    assert not state.four_week_summaries
            assert len(calls) == 1
            if excluded is not None:
                assert excluded not in calls[0]["messages"][-1]["content"]
            assert database.save_game_progress(game, state)
            saved = database.load_game_state(game)
            entries = saved["weekly_summaries" if weekly else "four_week_summaries"]
            assert len(entries) == (1 if weekly else len(state.four_week_summaries))
            entry = entries[0] if entries else {}
            bonus = entry.get("bonus_effects", {})
            assert saved["mood"] == (58 if weekly else 60) + bonus.get("mood", 0)
            text = entry.get("summary", "")
            assert not find_unsafe_professional_claims(text)
            assert measure_narrative_length(text, language) <= resolve_information_budget(kind, language).target_max
            return text, bonus
        finally:
            loop.shutdown()


def _held(text, bonus, kind, language):
    fallback = "本周平静地度过了。" if language == "zh" else "This week passed quietly."
    assert text == (fallback if kind == "week" else "")
    assert not bonus


def _delivered(kind, language, record, draft):
    text, bonus = _settle(kind, language, record, draft)
    assert text == draft
    assert bonus == ({"mood": 9} if kind == "week" else {})


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("case", [
    "clean", "short", "reuse", "after", "before", "quoted", "near", "continuation", "choice", "summary", "denied",
])
def test_only_settled_context_can_survive_a_lossy_correction(language, kind, case):
    zh = language == "zh"
    join = ("" if zh else " ").join
    wait = "小叶等了片刻。" if zh else "Xiaoye waited."
    action = "小叶乘车回家。" if zh else "Xiaoye took the bus home."
    order = "现在就签字。" if zh else "Sign now, Xiaoye."
    refusal = "小叶拒绝签字，并预约了复诊。" if zh else "Xiaoye refused to sign and booked a follow-up."
    claim = "医生说手术 risk-free。" if zh else "小叶 heard the doctor say surgery was risk-free."
    record = {"event_description": join([refusal, action])}
    draft = join([claim, action])
    if case == "clean":
        draft = record["event_description"]
    elif case == "short":
        draft = action
    elif case == "reuse":
        draft = join([claim, refusal, action])
        record = {"event_description": wait, "story_continuation": join([refusal, action])}
    elif case == "after":
        draft = join([claim, order])
    elif case == "before":
        record = {"event_description": order, "story_continuation": refusal}
        draft = join([order, claim, refusal])
    elif case == "near":
        record = {"event_description": order, "story_continuation": refusal}
        claim = "医生说手术绝对安全。" if zh else "The doctor said surgery was absolutely safe."
        cap = resolve_information_budget(kind, language).target_max
        draft = join([order, claim, refusal])
        while measure_narrative_length(join([wait, draft]), language) <= cap:
            draft = join([wait, draft])
            record["event_description"] = join([wait, record["event_description"]])
    elif case == "continuation":
        record = {"event_description": refusal, "story_continuation": action}
    elif case in ("choice", "summary"):
        record = {case: action}
    elif case == "quoted":
        record = {"event_description": (
            f"小叶念出“{action}”这句台词，自己留在原地。" if zh
            else f"Xiaoye read “{action}” aloud but stayed behind."
        )}
    elif case == "denied":
        record = {"event_description": "小叶没能赶上车。" if zh else "Xiaoye missed the bus.", "choice": action}

    text, bonus = _settle(kind, language, record, draft)
    if case in {"clean", "short"}:
        assert text == draft
        assert bonus == ({"mood": 9} if kind == "week" else {})
    else:
        _held(text, bonus, kind, language)
        if case in {"before", "near"}:
            _delivered(kind, language, record, join([order, refusal]))
        if case in {"reuse", "continuation"}:
            _delivered(kind, language, record, join([refusal, action]))


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
def test_original_request_distinguishes_a_recorded_outcome_from_an_intention(kind, language):
    zh = language == "zh"
    action = "她离开诊所。" if zh else "She left the clinic."
    choice = "考虑签字。" if zh else "Consider signing."
    lead = "旧摘要" if zh else "Prior summary"
    text = json.dumps({"summary": action}) if kind == "week" else action
    with loopback(text) as (gen, calls):
        if kind == "week":
            summary = gen.generate_weekly_summary(
                [{"round": 0, "summary": action, "choice": choice}], {}, language,
            )["summary"]
        else:
            summary = gen.generate_four_week_summary(
                [action], [{"choice": choice, "_summary_only": True}], {}, language,
                game_date_info={"timeline_version": 2},
            )
        assert summary == action
        assert len(calls) == 1
        prompt = calls[0]["messages"][-1]["content"]
        assert action in prompt and choice in prompt and lead in prompt
        assert ("首句" if zh else "Open with") in prompt
        assert ("拒绝" if zh else "refusal") in prompt


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("actual", [False, True])
def test_legacy_display_uses_originals_without_promoting_decisions(language, kind, actual):
    from src.game.monthly_summary import MonthlySummaryGenerator
    from src.game.weekly_summary import WeeklySummaryGenerator

    zh = language == "zh"
    order = "现在就签字。" if zh else "Sign now, Xiaoye."
    denied = "小叶明确拒签。" if zh else "Xiaoye refused."
    claim = "医生说手术 risk-free。" if zh else "小叶 heard the doctor say surgery was risk-free."
    draft = ("" if zh else " ").join([order, claim, denied])
    decisions = [{"choice": order}]
    if actual:
        decisions[0].update(event_description=order, story_continuation=denied)
    with loopback(draft) as (gen, calls):
        args = ({}, PlayerState(), decisions, language)
        if kind == "week":
            entry = WeeklySummaryGenerator(gen).generate_summary(0, *args)
        else:
            entry = MonthlySummaryGenerator(gen).generate_summary(0, 0, 3, *args)
        assert len(calls) == 1
        # A receipt must never authorize dropping a whole risky passage.
        assert order not in entry["summary_text"] and denied not in entry["summary_text"]
    clean = ("" if zh else " ").join([order, denied])
    with loopback(clean) as (gen, calls):
        if kind == "week":
            entry = WeeklySummaryGenerator(gen).generate_summary(0, *args)
        else:
            entry = MonthlySummaryGenerator(gen).generate_summary(0, 0, 3, *args)
        assert len(calls) == 1 and entry["summary_text"] == clean


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
def test_an_overflowing_disclaimer_cannot_be_dropped_to_reuse_a_recorded_opening(language, kind):
    zh = language == "zh"
    waiting = "她在门前等了几分钟。" if zh else "She waited by the door."
    claim = "医生说手术绝对安全。" if zh else "The doctor said surgery was absolutely safe."
    join = ("" if zh else " ").join
    limit = resolve_information_budget(kind, language).target_max
    draft = claim
    while measure_narrative_length(join([waiting, draft]), language) <= limit:
        draft = join([waiting, draft])
    lead = draft[:-len(claim)].strip()
    record = {"story_continuation": lead}
    text, bonus = _settle(kind, language, record, draft)
    _held(text, bonus, kind, language)
    _delivered(kind, language, record, lead)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
def test_an_unverified_gap_cannot_expose_an_order_across_intervening_sentences(language, kind):
    zh = language == "zh"
    wait = "她在门前等了几分钟。" if zh else "She waited by the door."
    order = "现在就签字。" if zh else "Sign now."
    claim = "医生说手术绝对安全。" if zh else "The doctor said surgery was absolutely safe."
    refusal = "小叶明确拒签。" if zh else "Xiaoye refused."
    join = ("" if zh else " ").join
    limit = resolve_information_budget(kind, language).target_max
    draft = join([order, wait, claim, refusal])
    while measure_narrative_length(join([wait, draft]), language) <= limit:
        draft = join([wait, draft])
    text, bonus = _settle(kind, language, {"choice": order}, draft)
    assert order not in text
    assert not bonus


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("corroborated", [False, True])
def test_a_complete_follow_up_requires_support_if_the_original_will_not_fit(kind, language, corroborated):
    zh = language == "zh"
    action = "小叶拒签，乘公交车回家。" if zh else "Xiaoye declined and took the bus home."
    request = "医生说手术 risk-free。" if zh else "小叶 was told surgery was risk-free. "
    entry = {
        "event_description": ("门前的队伍很长。" if zh else "The queue was long. ") * 100,
        "story_continuation": action,
    }
    if corroborated:
        entry["choice"] = action
    text, bonus = _settle(kind, language, entry, request + action)
    # Equal wording in a choice and outcome does not make a safety edit lossless.
    _held(text, bonus, kind, language)
    _delivered(kind, language, entry, action)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("separator", ["", "\n\n"])
def test_an_old_abstract_ending_in_an_order_cannot_override_a_later_refusal(language, separator):
    zh = language == "zh"
    wait = "小叶等候医生。" if zh else "Xiaoye waited."
    order = "现在就签字。" if zh else "Sign now."
    claim = "医生说手术绝对安全。" if zh else "The doctor said surgery was absolutely safe."
    refusal = "小叶拒绝了。" if zh else "Xiaoye refused."
    join = ("" if zh else " ").join
    prior = order
    limit = resolve_information_budget("week", language).target_max
    while measure_narrative_length(join([wait, prior, claim, refusal]), language) <= limit:
        prior = join([wait, prior])
    draft = join([prior, claim, separator + refusal])
    text, bonus = _settle("week", language, {"summary": prior}, draft)
    assert order not in text and not bonus


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("case", ["quote", "cross_record", "inside_claim", "long_quoted"])
def test_a_visible_order_never_displaces_a_recorded_reversal(language, kind, case):
    zh = language == "zh"
    join = ("" if zh else " ").join
    lead = "门口排起长队。" if zh else "A line formed."
    order = "现在就签字。" if zh else "Sign now."
    refusal = "小叶拒绝了。" if zh else "Xiaoye refused."
    quoted = f"护士吩咐：“{order}”" if zh else f"The nurse insisted, “{order}”"
    claim = "医生说手术 risk-free。" if zh else "小叶 was told surgery was risk-free."
    record = {"event_description": quoted, "story_continuation": refusal}
    earlier = None
    draft = join([claim, order])
    if case == "cross_record":
        earlier = {"event_description": order}
        record = {"event_description": refusal}
    elif case in {"inside_claim", "long_quoted"}:
        claim = (
            "医生说手术绝对安全，但小叶拒绝了。" if zh
            else "The doctor said it was absolutely safe but Xiaoye refused."
        )
        if case == "long_quoted":
            claim = "医生说手术绝对安全。" if zh else "The doctor said surgery was absolutely safe."
        draft = join([order, claim])
        limit = resolve_information_budget(kind, language).target_max
        while measure_narrative_length(join([lead, draft]), language) <= limit:
            draft = join([lead, draft])
    text, bonus = _settle(kind, language, record, draft, earlier)
    if order in text:
        assert refusal in text and not text.endswith(order)
    assert not bonus


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("case", ["transition", "unclosed", "choice_only", "quoted_choice", "with_follow_up"])
def test_later_evidence_and_intentions_are_not_interchangeable(kind, language, case):
    zh = language == "zh"
    join = ("" if zh else " ").join
    order = "现在就签字。" if zh else "Sign now."
    refusal = "小叶拒绝签字。" if zh else "Xiaoye refused to sign."
    claim = "医生说手术 risk-free。" if zh else "小叶 was told surgery was risk-free."
    record = {"event_description": order, "choice": refusal}
    draft = join([order, claim, refusal])
    if case == "transition":
        record["transition_text"] = refusal
    elif case == "with_follow_up":
        record["story_continuation"] = refusal
    elif case == "unclosed":
        lead = "她坐在门口。" if zh else "She sat there."
        fragment = "小叶答应" if zh else "Xiaoye agreed"
        tail = "不了医生声称手术绝对安全的要求。" if zh else "with nobody who said surgery was absolutely safe."
        draft = join([fragment, tail])
        limit = resolve_information_budget(kind, language).target_max
        while measure_narrative_length(join([lead, draft]), language) <= limit:
            draft = join([lead, draft])
        record = {"summary": draft[:-len(tail)].strip(), "choice": refusal}
        order = fragment
    elif case == "quoted_choice":
        record = {"event_description": join([order, "她关上门。" if zh else "She shut the door."]), "choice": refusal}

    text, bonus = _settle(kind, language, record, draft)
    _held(text, bonus, kind, language)
    if case == "with_follow_up":
        _delivered(kind, language, record, join([order, refusal]))


@pytest.mark.parametrize("language", ["zh", "en"])
def test_legacy_four_weeks_match_the_actual_transition(language):
    order = "现在就签字。" if language == "zh" else "Sign now."
    refusal = "小叶没有签字。" if language == "zh" else "Xiaoye did not sign."
    claim = "医生说手术 risk-free。" if language == "zh" else "小叶 was told surgery was risk-free."
    draft = ("" if language == "zh" else " ").join([order, claim, refusal])
    _, game = _create_owned_fixture(language=language)
    state = PlayerState(week=4, round_history=[{
        "week": 1, "round": 0, "event_description": order, "transition_text": refusal,
    }])
    with loopback(draft) as (gen, calls):
        loop = GameLoop(language=language, ai_generator=gen)
        try:
            loop.game_id = game
            loop.player_state = state
            loop._generate_four_week_summary(4)
            assert len(calls) == 1 and refusal in calls[0]["messages"][-1]["content"]
            database = get_game_db()
            assert database.save_game_progress(game, state)
            saved = database.load_game_state(game)
            # The transition belongs in the prompt but cannot authenticate a
            # fragment. No lost-context answer should mark the period complete.
            assert not saved["four_week_summaries"]
        finally:
            loop.shutdown()


@pytest.mark.parametrize("field", ["event_description", "transition_text", "revision"])
@pytest.mark.parametrize("shape", ["valid", "invalid"])
def test_week_replacement_invalidates_the_answer_and_its_retry(field, shape):
    answer = json.dumps({"summary": "小叶坐车回家了。", "bonus_effects": {"mood": 9}})
    records = [{"week": 0, "event_description": "小叶坐车回家了。", "revision": 1}]

    def edit_during_generation():
        records[0][field] = 2 if field == "revision" else "公交车已经开走了。"

    with loopback(answer if shape == "valid" else "failure", answer) as (gen, calls):
        loop = GameLoop(language="zh", ai_generator=gen)
        try:
            with before_provider_reply(loop, edit_during_generation) as replies:
                result = gen.generate_weekly_summary(records, {}, "zh")
            assert len(calls) == 1 and replies == [200]
            assert not usable_summary(result["summary"]) and not result["bonus_effects"]
        finally:
            loop.shutdown()


@pytest.mark.parametrize("replace_owner", [False, True])
def test_legacy_four_weeks_discard_a_late_answer_after_edit_or_reload(replace_owner):
    state = PlayerState(week=4, round_history=[{
        "week": 1, "round": 0, "event_description": "小叶来到诊所。", "transition_text": "小叶回家了。",
    }])
    with loopback("小叶从诊所回家了。") as (gen, calls):
        loop = GameLoop(language="zh", ai_generator=gen)
        loop.player_state = state

        def change_source():
            if replace_owner:
                loop.player_state = state.model_copy(deep=True)
            else:
                state.round_history[0]["transition_text"] = "小叶留下了。"

        try:
            with before_provider_reply(loop, change_source) as replies:
                loop._generate_four_week_summary(4)
            assert len(calls) == 1 and replies == [200]
            assert not state.four_week_summaries and not loop.player_state.four_week_summaries
        finally:
            loop.shutdown()


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("case", ["daily", "legacy_excerpt", "clean_daily", "clean_legacy"])
def test_a_matching_bridge_or_old_excerpt_cannot_restore_a_pre_choice_command(language, case):
    from src.ai.models import EventOption, GameEvent
    from src.game.round.daily_choice_processor import DailyChoiceProcessor

    zh = language == "zh"
    join = ("" if zh else " ").join
    lead = "小叶到达诊所。" if zh else "Xiaoye reached the clinic."
    order = "现在就签字。" if zh else "Sign now."
    claim = "医生说手术 risk-free。" if zh else "小叶 was told surgery was risk-free."
    refusal = "小叶拒绝签字。" if zh else "Xiaoye refused to sign."
    choice = "退回文件，拒绝签字" if zh else "Return the papers and decline to sign"
    story = join([lead, order])
    _, game = _create_owned_fixture(language=language)
    database = get_game_db()
    daily = case.endswith("daily")
    clean = case.startswith("clean")
    if daily:
        days = [
            {
                "day_index": i, "story_date": f"2026-01-{i + 1:02}", "event_id": f"day-{i}",
                "status": "committed", "revision": 1, "choice": "Wait", "event_description": "Rain.",
            }
            for i in range(27)
        ]
        state = PlayerState(
            timeline=build_daily_timeline(start_date="2026-01-01", day_index=27), day_history=days,
            timeline_version=2, week=3, next_age_day=365,
        )
        event = GameEvent(
            event_id="day-27", revision=1, story_date="2026-01-28", event_description=story,
            options=[
                EventOption(text=choice, effects={"mood": 1}),
                EventOption(text="签字" if zh else "Sign", effects={"mood": 1}),
            ],
        )
        holder = {"event": event}
        processor = DailyChoiceProcessor(
            player_state_getter=lambda: state, current_event_getter=lambda: holder["event"],
            current_event_setter=lambda new: holder.update(event=new), game_id_getter=lambda: game,
            language_getter=lambda: language,
        )
        processor.make_choice(
            event_id="day-27", revision=1, option_index=0,
            persist_callback=lambda edited: database.save_game_progress(game, edited),
        )
        record = state.day_history[-1]
        assert record["choice"] == choice and record["transition_text"]
        draft = join([lead, claim, refusal, record["transition_text"]])
    else:
        old = join([story, ("小叶走进候诊室。" if zh else "Xiaoye waited. ") * 30, refusal])
        state = PlayerState(week=4, decision_history=[{
            "week": 3, "round": 0, "event": old[:200] + "...", "choice": choice,
        }])
        draft = join([refusal, claim, lead])
    if clean:
        draft = join([lead, refusal])
    with loopback(draft) as (gen, calls):
        loop = GameLoop(language=language, ai_generator=gen)
        try:
            loop.game_id = game
            loop.player_state = state
            if daily:
                if clean:
                    assert loop._generate_daily_milestone_summaries(record, source_state=state)
                else:
                    with pytest.raises(ValueError, match="incomplete_period_summary"):
                        loop._generate_daily_milestone_summaries(record, source_state=state)
            else:
                loop._generate_four_week_summary(4)
            assert len(calls) == 1
            assert database.save_game_progress(game, state)
            saved = database.load_game_state(game)
            if daily:
                assert saved["day_history"][-1]["choice"] == choice
            assert [r["summary"] for r in saved["four_week_summaries"]] == ([draft] if clean else [])
        finally:
            loop.shutdown()


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("case", ["plain", "fits", "reversed", "fragment", "risky_source"])
def test_only_a_whole_confirmed_ending_can_survive_both_kinds_of_loss(language, kind, case):
    zh = language == "zh"
    join = ("" if zh else " ").join
    order = "现在就签字。" if zh else "Sign now."
    refusal = "小叶拒绝签字，并预约了复诊。" if zh else "Xiaoye refused to sign and booked a follow-up."
    wait = "她等了片刻。" if zh else "She waited."
    risk = "医生说手术 risk-free。" if zh else "小叶 was told surgery was risk-free."
    cap = resolve_information_budget(kind, language).target_max
    body = order
    if case == "plain":
        while measure_narrative_length(join([wait, body]), language) <= cap:
            body = join([wait, body])
    draft = join([body, refusal])
    record = {"event_description": order, "story_continuation": refusal, "choice": refusal}
    if case == "reversed":
        record = {"event_description": wait, "story_continuation": order}
        draft = join([refusal, risk, order])
    elif case == "fragment":
        fragment = "小叶答应" if zh else "Xiaoye agreed"
        record = {"event_description": wait, "story_continuation": fragment}
        draft = join([risk, fragment])
    elif case == "risky_source":
        draft = join([risk, order])
        record = {"event_description": wait, "story_continuation": draft}
    text, bonus = _settle(kind, language, record, draft)
    if case == "plain":
        assert measure_narrative_length(draft, language) > cap
        assert text.endswith(refusal) and not bonus
    elif case == "fits":
        assert text == draft
        assert bonus == ({"mood": 9} if kind == "week" else {})
    else:
        assert not usable_summary(text) and not bonus


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("bridge", [False, True])
@pytest.mark.parametrize("extra", [0, 1])
def test_small_overflow_keeps_the_decision_and_the_coda_without_another_request(
    language, kind, bridge, extra,
):
    from src.game.daily_transition import _EN_FALLBACKS, _ZH_FALLBACKS

    zh = language == "zh"
    join = ("" if zh else " ").join
    action = "双方签好了租约，书店继续营业。" if zh else "They signed the lease and the shop stayed open."
    coda = "窗外的雨停了。" if zh else "The rain stopped outside."
    tail = join([action, coda])
    base = "她翻了一页。" if zh else "Mara turned a page."
    longer = "她又翻了一页。" if zh else "Mara slowly turned a page."
    cap = resolve_information_budget(kind, language).target_max
    needed = cap + extra - measure_narrative_length(tail, language)
    count, remainder = divmod(needed, measure_narrative_length(base, language))
    beginning = join([base] * (count - remainder) + [longer] * remainder)
    draft = join([beginning, tail])
    assert measure_narrative_length(draft, language) == cap + extra
    record = {
        "event_description": draft if bridge else beginning,
        "choice": "确认续租" if zh else "Renew the lease",
        "story_continuation": "" if bridge else action,
        "transition_text": (_ZH_FALLBACKS if zh else _EN_FALLBACKS)[0] if bridge else "",
    }
    text, bonus = _settle(kind, language, record, draft)
    assert text.endswith(tail) and text.startswith(base)
    assert text.count(base) <= draft.count(base) and text.count(longer) <= draft.count(longer)
    if extra:
        assert not bonus
    else:
        assert text == draft
        assert bonus == ({"mood": 9} if kind == "week" else {})


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("bridge", [False, True])
@pytest.mark.parametrize("shape", ["decision", "filing"])
def test_shortening_keeps_the_leading_outcome_and_the_last_scene(language, kind, bridge, shape):
    from src.game.daily_transition import _EN_FALLBACKS, _ZH_FALLBACKS

    zh = language == "zh"
    join = ("" if zh else " ").join
    lead = "周一，林岚拒绝签字，决定月底搬出书店。" if zh else "On Monday Mara refused to sign and decided to leave."
    ending = "房东递来钢笔，等她签字。" if zh else "Her landlord held out a pen and waited for her signature."
    if shape == "filing":
        lead = (
            "为了万无一失，她把收据复印了两份。"
            if zh else "Her filing system was not foolproof, so she kept two copies of the receipt."
        )
        ending = "她把原件交还给店主。" if zh else "She returned the original to the shopkeeper."
    base = "她翻了一页。" if zh else "Mara turned a page."
    longer = "她又翻了一页。" if zh else "Mara slowly turned a page."
    cap = resolve_information_budget(kind, language).target_max
    gap = cap + 1 - measure_narrative_length(join([lead, ending]), language)
    count, remainder = divmod(gap, measure_narrative_length(base, language))
    draft = join([lead] + [base] * (count - remainder) + [longer] * remainder + [ending])
    assert measure_narrative_length(draft, language) == cap + 1
    record = {
        "event_description": draft, "choice": "再想一想" if zh else "Think again",
        "transition_text": (_ZH_FALLBACKS if zh else _EN_FALLBACKS)[0] if bridge else "",
        "story_continuation": "",
    }
    text, bonus = _settle(kind, language, record, draft)
    assert text.startswith(lead) and text.endswith(ending) and not bonus


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
def test_recovery_keeps_context_between_a_claim_and_a_quoted_outcome(language, kind):
    zh = language == "zh"
    join = ("" if zh else " ").join
    risk = "医生说手术 risk-free。" if zh else "小叶 was told surgery was risk-free."
    refusal = "小叶拒绝签字。" if zh else "Xiaoye refused to sign."
    order = "现在就签字。" if zh else "Sign now, Xiaoye."
    record = {
        "event_description": "她拒绝照办，念出了纸条上的话。" if zh else "She refused to obey and read the note.",
        "choice": "撕掉纸条，拒绝签字" if zh else "Tear up the note and refuse to sign",
        "story_continuation": order,
    }
    text, bonus = _settle(kind, language, record, join([risk, refusal, order]))
    _held(text, bonus, kind, language)
    assert record["choice"] not in text
    _delivered(kind, language, record, join([refusal, order]))


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("shape", ["bridge", "recorded", "accepted", "denied"])
def test_compaction_preserves_a_recorded_decision_in_the_middle(language, kind, shape):
    zh = language == "zh"
    join = ("" if zh else " ").join
    transition = "雨渐渐停了。" if zh else "The rain gradually stopped."
    line = "她翻了一页。" if zh else "She waited."
    fact = "双方签好了租约，书店继续营业。" if zh else "They signed the lease and the shop stayed open."
    lead = "小叶已经在信上签了字。" if zh else "Xiaoye had signed the letter."
    outcome = "小叶收起信纸，走出了大门。" if zh else "Xiaoye folded up the letter and left the building."
    cap = resolve_information_budget(kind, language).target_max
    if shape in ("accepted", "denied"):
        if shape == "denied":
            fact = "其实这只是谣言，小叶根本没有在信上签字。" if zh else "It was a rumor. Xiaoye had not signed the letter."
        else:
            fact = "在场的证人也确认小叶签了字。" if zh else "Witnesses confirmed Xiaoye had signed the letter."
        units = [lead, fact, outcome]
    else:
        units = [fact]
    while measure_narrative_length(join(units), language) <= cap:
        units.insert(0, line)
        units.insert(len(units) - 1 if len(units) > 2 and outcome in units else len(units), line)
    draft = join(units)
    if shape in ("accepted", "denied"):
        record = {"event_description": join([lead, fact]), "story_continuation": outcome}
    else:
        record = {
            "event_description": join([line] * (len(units) - 1)),
            "story_continuation": fact,
            "transition_text": transition if shape == "bridge" else "",
        }
    text, bonus = _settle(kind, language, record, draft)
    assert fact in text and not bonus
    if lead in draft:
        assert lead in text and outcome in text


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
def test_an_intervening_claim_does_not_strip_the_attribution_from_a_quote(language, kind):
    zh = language == "zh"
    join = ("" if zh else " ").join
    context = "小叶拒绝照办，念出信上的原话。" if zh else "Xiaoye refused and read the letter aloud."
    claim = "医生说手术 risk-free。" if zh else "小叶 was told surgery was risk-free."
    order = "现在就签字。" if zh else "Sign now, Xiaoye."
    entry = {"event_description": context, "story_continuation": order}
    text, bonus = _settle(kind, language, entry, join([context, claim, order]))
    _held(text, bonus, kind, language)
    _delivered(kind, language, entry, join([context, order]))


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("boundary", [" ", "\n"])
def test_a_bridge_cannot_hide_the_correction_before_a_multisentence_result(language, kind, boundary):
    zh = language == "zh"
    join = ("" if zh else " ").join
    claim = "房东到处说林岚签了新合同。" if zh else "The landlord told the staff that Mara signed the contract."
    denial = "其实未签。" if zh else "She had not."
    result = "林岚收好印章。她走出了店门。" if zh else "Mara put the pen away. She walked out of the shop."
    line = "门前还有人在等。" if zh else "People waited by the door."
    event = join([claim, denial])
    main = event + ("" if zh and boundary == " " else boundary) + result
    record = {
        "event_description": event,
        "choice": "澄清传闻" if zh else "Correct the rumor",
        "story_continuation": result,
        "transition_text": "天色渐暗。" if zh else "It grew dark.",
    }
    cap = resolve_information_budget(kind, language).target_max
    space = cap - measure_narrative_length(main, language)
    count = space // measure_narrative_length(line, language) + 1
    draft = join([line] * (count // 2) + [main] + [line] * (count - count // 2))
    text, bonus = _settle(kind, language, record, draft)
    assert main in text and not bonus


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("where", ["previous", "extended", "quoted"])
@pytest.mark.parametrize("accepted", [False, True])
def test_omission_keeps_both_sides_of_an_exchange_across_the_period(language, kind, where, accepted):
    zh = language == "zh"
    join = ("" if zh else " ").join

    def size(value):
        return measure_narrative_length(value, language)

    cap = resolve_information_budget(kind, language).target_max
    demand = "房东坚持要她当场签字。" if zh else "The landlord insisted that she sign immediately."
    choice = "取回文件并拒签" if zh else "Collect the papers and refuse to sign"
    fact = "她拒签了。" if zh else "She refused."
    if accepted:
        choice = "签字后取回文件" if zh else "Sign and collect the papers"
        fact = "她签字了。" if zh else "She signed."
    coda = "她带着文件离开了。" if zh else "She took the papers and left."
    lead = "一大早，她赶到登记处。" if zh else "She arrived at the office early that morning."
    extra = "电话响了。窗外下着雨。" if zh else "The phone rang. It was raining outside."
    event = join([lead, demand, fact])
    record = {"event_description": join([event, extra]), "choice": choice, "story_continuation": coda}
    earlier = None
    if where == "quoted":
        coda = "现在就签字。" if zh else "Sign now."
        record.update(event_description=lead, story_continuation=coda)
        draft = join([fact, coda])
        while size(draft) <= cap:
            draft = join([lead, draft])
    else:
        if where == "previous":
            earlier = {**record, "event_description": event, "story_continuation": extra}
            record = {"event_description": extra, "story_continuation": coda, "choice": "离开" if zh else "Leave"}
        sentences = [
            (f"柜台前方的第{i}位客人拿到了号码牌。" if zh else
             f"Customer number {i} received a ticket at the front counter.")
            for i in range(1, 30)
        ]
        tail = []
        for line in sentences:
            if size(join([event, *tail, line, coda])) <= cap:
                tail.append(line)
        remaining = cap + 1 - size(join([event, *tail, coda]))
        filler = "她等着。" if zh else "She waited."
        if remaining < size(filler):
            remaining += size(tail.pop())
        padding = ("又" if zh else "very ") * (remaining - size(filler))
        tail.append(("她" + padding + "等着。") if zh else ("She " + padding + "waited."))
        draft = join([event, *tail, coda])
        assert size(draft) == cap + 1
    text, bonus = _settle(kind, language, record, draft, earlier=earlier)
    assert not bonus
    if where == "quoted":
        assert text.endswith(join([fact, coda]))
        return
    # A different middle could be the correction of the opening claim.
    # The recorded event is not evidence that any draft sentence may go.
    _held(text, bonus, kind, language)

    # At the exact limit, keep everything including the original middle,
    # decision and ending. Do not insert absent material from the record.
    within = draft.replace("一大早", "清晨", 1) if zh else draft.replace("that morning", "today", 1)
    assert size(within) == cap
    text, bonus = _settle(kind, language, record, within, earlier=earlier)
    assert fact in text and text.endswith(coda)
    assert text == within and extra not in text
    assert bonus == ({"mood": 9} if kind == "week" else {})


@pytest.mark.parametrize("language", ["zh", "en"])
def test_a_choice_without_the_original_scene_cannot_authorize_a_reward_after_loss(language):
    zh = language == "zh"
    order = "现在就签字。" if zh else "Sign now."
    claim = "医生说手术 risk-free。" if zh else "小叶 heard the doctor say surgery was risk-free."
    record = {
        "summary": "小叶拒绝签字。" if zh else "Xiaoye refused to sign.",
        "choice": "读出催促的话并拒签" if zh else "Read the order aloud and refuse",
        "story_continuation": order,
    }
    text, bonus = _settle("week", language, record, claim + ("" if zh else " ") + order)
    assert order not in text and not bonus


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("long", [False, True])
def test_an_unverified_lead_is_not_the_context_for_a_quoted_order(kind, language, long):
    zh = language == "zh"
    join = ("" if zh else " ").join
    order = "现在就签字。" if zh else "Sign now."
    decision = "她拒绝签字，读出了信上的命令。" if zh else "She refused to sign and read out the demand."
    claim = "医生宣称那次手术 risk-free。" if zh else "林岚 heard the doctor say surgery would be risk-free."
    unrelated = "屋外的雨停了。" if zh else "Outside, the rain stopped."
    story = decision
    if long:
        story += join([f"她记下了第{i}位证人的名字。" if zh else f"She took down the name of witness {i}."
                       for i in range(60)])
    record = {"event_description": story, "story_continuation": order,
              "choice": "拒绝签字" if zh else "Refuse to sign"}
    summary, bonus = _settle(kind, language, record, join([claim, unrelated, order]))
    _held(summary, bonus, kind, language)
    assert decision not in summary and record["choice"] not in summary
    _delivered(kind, language, record, join([decision, order]))


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("personal", [False, True])
def test_an_outcome_alone_cannot_certify_a_choice_or_reproduce_private_input(kind, language, legacy, personal):
    zh = language == "zh"
    join = ("" if zh else " ").join
    scene = "她翻开了笔记本。" if zh else "She opened her notebook."
    intent = "写下一个虚构结局，拒绝签约" if zh else "Write an imaginary ending and refuse to sign"
    signed = "她签下合同。" if zh else "She signed the agreement."
    explanation = "她只是在编故事。" if zh else "She was writing fiction."
    bad = "医生说手术 risk-free。" if zh else "The doctor said it was 绝对安全."
    record = {
        "event_description": scene,
        ("choice_text" if legacy else "choice"): intent,
        ("continuation" if legacy else "story_continuation"): signed,
        "is_custom": personal,
    }
    text, bonus = _settle(kind, language, record, join([bad, explanation, signed]))
    assert not bonus and intent not in text and scene not in text
    _held(text, bonus, kind, language)
    _delivered(kind, language, record, join([explanation, signed]))


@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("reordered", [False, True])
def test_a_one_unit_overflow_does_not_split_hearsay_from_a_correction(signed, language, reordered):
    zh = language == "zh"
    join = ("" if zh else " ").join
    claim = "房东告诉街坊，林岚已经续签了租约。" if zh else "The landlord said that Mara had signed the lease."
    truth = "其实未签。" if zh else "She had not."
    if signed:
        claim = "房东告诉街坊，林岚不愿续签租约。" if zh else "The landlord said Mara had refused the lease."
        truth = "其实已签。" if zh else "She had signed."
    lead = "林岚一早走进了档案馆。" if zh else "Mara walked into the office."
    first = "她找来去年的账本。" if zh else "She retrieved the previous ledger."
    second = "她复印了收据。" if zh else "She made a copy of the receipt."
    result = "她拿着账本回到店里。" if zh else "She returned to the store."
    story = join([lead, claim, truth, first, second, result])
    needed = resolve_information_budget("week", language).target_max + 1 - measure_narrative_length(story, language)
    context = (
        "看到档案册里已经褪色的字迹，她忽然想起，许多年前带她来过这里的老人常常用一支钢笔在硬纸板上记下日期、借阅人的名字以及归还的时间，"
        "刚来时她总怕出错，常常要看三四次，还要借柜台上的放大镜一行行仔细核对最后一个数字，"
        "那时候柜台靠窗，光线明亮，一抬头就能看到街对面有棵很高的树，"
        if zh else
        "When she was young the old man had brought her to this very place and shown her how to read the faded handwriting on the original slips of paper "
        "and he had refused to ask for a copy until she had checked the dates of every transaction in the old book and asked the librarian to check the final figures "
        "in the blue ledger that the clerk had left in a box under the counter"
    )
    first = (context[:needed - 1] + "，" if zh else " ".join(context.split()[:needed]) + " ") + first
    past = [claim, truth, lead] if reordered else [lead, claim, truth]
    draft = join([*past, first, second, result])
    assert measure_narrative_length(draft, language) == resolve_information_budget("week", language).target_max + 1
    earlier = {"event_description": join(past)}
    current = {"event_description": join([first, second]), "story_continuation": result}
    text, bonus = _settle("week", language, current, draft, earlier)
    # A separate record may still introduce or qualify the next one.
    # With no exact duplicate, the existing safe failure path applies.
    _held(text, bonus, "week", language)
    assert claim not in text and truth not in text and lead not in text
    assert not bonus


@pytest.mark.parametrize("canonical", ["", None, "Updated"])
def test_monthly_source_never_restores_superseded_aliases(canonical):
    from src.game.daily_enrichment import daily_decision, daily_prose, summary_source

    row = {"day_index": 7, "event_description": "First.", "choice_text": "Private", "continuation": "Old."}
    assert daily_decision(row) == ("Private", "Old.")
    assert daily_prose(row) == "First.\nOld."
    legacy = summary_source([row], [], False)
    assert summary_source([{**row, "choice_text": "Changed"}], [], False) != legacy
    assert summary_source([{**row, "continuation": "Changed."}], [], False) != legacy
    current = {**row, "choice": canonical, "story_continuation": canonical}
    assert daily_decision(current) == (canonical or "", canonical or "")
    assert daily_prose(current) == ("First.\nUpdated" if canonical else "First.")
    assert summary_source([current], [], False) == summary_source([
        {**current, "choice_text": "Changed", "continuation": "Changed."}
    ], [], False)


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("personal", [True, False])
@pytest.mark.parametrize("placement", ["before", "between"])
def test_a_safety_edit_preserves_the_difference_between_fiction_and_a_real_signature(
    kind, language, personal, placement,
):
    zh = language == "zh"
    join = ("" if zh else " ").join
    opening = "她翻开了笔记本。" if zh else "Mara opened her notebook."
    intention = "写下虚构结局，不在现实中签字" if zh else "Write a fictional ending without actually signing"
    truth = "Mara现实中并未签字" if zh else "Mara never signed in real life"
    story = truth + (
        "，她把医生声称手术绝对安全的说法写进小说。" if zh
        else " and made up a story about a doctor saying 绝对安全."
    )
    end = "Mara签下了合同。" if zh else "Mara signed the contract."
    entry = {
        "event_description": opening, "choice": intention,
        "story_continuation": end, "is_custom": personal,
    }
    lead = [opening, story] if placement == "between" else [story, opening]
    summary, bonus = _settle(kind, language, entry, join([*lead, end]))
    assert not bonus
    _held(summary, bonus, kind, language)
    # The display-only view retains the frame and the ending together.
    from src.ai.summary_generator import SummaryGenerator
    shown = SummaryGenerator._checked_text(
        join([*lead, end]), resolve_information_budget(kind, language),
    )
    assert truth in shown and end in shown and shown.index(truth) < shown.index(end)
    assert intention not in summary and "绝对安全" not in summary


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize("delta", [0, 1])
@pytest.mark.parametrize("copies", [1, 2])
def test_shortening_cannot_start_inside_the_last_episode(kind, language, prior, delta, copies):
    zh = language == "zh"
    join = ("" if zh else " ").join
    cap = resolve_information_budget(kind, language).target_max
    lead = "她走到了门口。" if zh else "She stopped by the door."
    refusal = "她拒绝照办，只把纸条最后一句读给记者听。" if zh else "She refused and read the note aloud."
    quote = "马上签字。" if zh else "Sign the letter now."
    next_line = "她站起身。" if zh else "She got to her feet."
    result = "她把文件收进了袋子。" if zh else "She put the papers in her bag."
    past = [lead] if prior else []
    needed = cap + delta - measure_narrative_length(join([*past, refusal, *([quote] * copies), next_line, result]), language)
    setting = (
        "那天下午，她把上星期从办公室带来的材料摊开在两盏灯之间，对照日期和手中单据，整理所有文件，"
        if zh else "That afternoon she spread out the documents on the table and checked the dates on the receipts "
    )
    padding = (setting * 10)[:needed - 1] + "，" if zh else " ".join((setting * 16).split()[:needed]) + " "
    event = join([refusal, *([quote] * copies), padding + next_line])
    draft = join([*past, event, result])
    assert measure_narrative_length(draft, language) == cap + delta
    entry = {"event_description": event, "story_continuation": result, "choice": "离开" if zh else "Leave"}
    earlier = {"event_description": lead} if prior else None
    text, bonus = _settle(kind, language, entry, draft, earlier)
    if not delta:
        assert text == draft
    else:
        assert not bonus
        assert quote not in text or refusal in text and text.index(refusal) < text.index(quote)
        if copies == 2:
            assert refusal in text and text.endswith(result)
            assert text.count(quote) >= 1
        else:
            _held(text, bonus, kind, language)


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("remaining", [0, 1, 2])
def test_deduplicating_the_end_does_not_spend_an_unprinted_ellipsis(kind, language, remaining):
    zh = language == "zh"
    join = ("" if zh else " ").join
    cap = resolve_information_budget(kind, language).target_max
    lead = "她拒绝了签约的请求。" if zh else "Mara turned down the offer."
    ending = "她收好了自己的文件。" if zh else "She put the papers away."
    phrase = "查看账本并仔细核对最后的数字，" if zh else "checked the previous records and "
    reserve = cap - remaining - measure_narrative_length(join([lead, ending]), language)
    context = (phrase * 25)[:reserve - 4] + "她走了。" if zh else (
        "She " + " ".join((phrase * 50).split()[:reserve - 2]) + " left."
    )
    scene = join([lead, context])
    expected = join([scene, ending])
    assert measure_narrative_length(expected, language) == cap - remaining
    entry = {"event_description": scene, "story_continuation": ending}
    text, bonus = _settle(kind, language, entry, join([expected, ending]))
    assert text == expected and not bonus


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("anchor", ["none", "same_claim", "same_ending", "duplicate"])
def test_a_paraphrase_has_no_verified_cut_between_rumor_and_correction(language, kind, signed, anchor):
    zh = language == "zh"
    join = ("" if zh else " ").join
    claim = "房东告诉街坊，她已经续签了租约。" if zh else "The landlord told the neighbors she had signed a new lease."
    truth = "其实未签。" if zh else "She had not."
    recorded = "林岚澄清了传言，自己并未续约。" if zh else "Mara denied the rumor about renewing her lease."
    if signed:
        claim = "房东告诉街坊，她已经拒绝续签租约。" if zh else "The landlord told the neighbors she had refused the renewal."
        truth = "其实已签。" if zh else "She had signed."
        recorded = "林岚澄清了传言，自己确实续了约。" if zh else "Mara refuted the claim and produced her signed lease."
    lead = "林岚在档案馆等到了同事。" if zh else "Mara met a colleague at the archive."
    last = "她收好文件回到了店里。" if zh else "She returned to the shop with her documents."
    copies = [claim] * (2 if anchor == "duplicate" else 1)
    cap = resolve_information_budget(kind, language).target_max
    gap = cap + 1 - measure_narrative_length(join([lead, *copies, truth, last]), language)
    phrase = "两人按日期仔细核对档案里的每一笔开支，" if zh else "They carefully checked every invoice in the file "
    lead = ((phrase * 20)[:gap - 1] + "，" if zh else " ".join((phrase * 30).split()[:gap]) + " ") + lead
    draft = join([lead, *copies, truth, last])
    assert measure_narrative_length(draft, language) == cap + 1
    record = {
        "event_description": claim if anchor == "same_claim" else recorded,
        "story_continuation": last if anchor == "same_ending" else recorded,
    }
    result, bonus = _settle(kind, language, record, draft)
    assert not bonus
    assert claim not in result or truth in result
    if anchor == "duplicate":
        assert result.count(claim) == 1 and truth in result and result.endswith(last)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("prior", [False, True])
@pytest.mark.parametrize("rumor", [False, True])
def test_matching_opening_and_result_do_not_authorize_importing_an_old_claim(language, kind, prior, rumor):
    zh = language == "zh"
    join = ("" if zh else " ").join
    first = "雨停了。" if zh else "The rain stopped."
    old = "她在租约上签了字。" if zh else "She signed the lease."
    if rumor:
        old = "街坊都说她已经签好了租约。" if zh else "Everyone said she had signed the lease."
    fact = "她亲口澄清，她没有签字。" if zh else "She denied the rumor. She had refused to sign."
    last = "她收好文件回到店里。" if zh else "She put the papers away and went back to the shop."
    record = {"event_description": join([first, old]), "story_continuation": last}
    earlier = None
    if prior:
        earlier = {"event_description": first, "story_continuation": old}
        record["event_description"] = old
    cap = resolve_information_budget(kind, language).target_max
    gap = cap + 1 - measure_narrative_length(join([first, fact, last]), language)
    clause = "她和同事在柜台边仔细核对着记录，" if zh else "She and her colleague checked each line "
    center = (clause * 32)[:gap - 1] + "。" if zh else " ".join((clause * 32).split()[:gap]) + "."
    draft = join([first, center, fact, last])
    assert measure_narrative_length(draft, language) == cap + 1
    text, bonus = _settle(kind, language, record, draft, earlier=earlier)
    assert old not in text and not bonus
    assert last not in text or fact in text


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("delta", [0, 1])
@pytest.mark.parametrize("custom", [False, True])
def test_previous_record_can_frame_the_next_as_fiction(language, kind, delta, custom):
    zh = language == "zh"
    join = ("" if zh else " ").join
    frame = "以下仅是她小说里的虚构情节，现实中她没有签字。" if zh else (
        "The next scene is fiction. She never signed the lease in real life."
    )
    claim = "她在租约上签了字。" if zh else "She signed the lease."
    end = "她拿起了文件。" if zh else "She picked up her papers."
    earlier = {"event_description": frame}
    if custom:
        earlier.update(choice="继续写小说" if zh else "Continue the novel", is_custom=True)
    cap = resolve_information_budget(kind, language).target_max
    gap = cap + delta - measure_narrative_length(join([frame, claim, end]), language)
    clause = "同事在柜台边仔细核对每一项记录，" if zh else "Her colleague checked each entry "
    context = (clause * 48)[:gap - 1] + "。" if zh else " ".join((clause * 48).split()[:gap]) + "."
    event = join([claim, context])
    draft = join([frame, event, end])
    assert measure_narrative_length(draft, language) == cap + delta
    record = {"event_description": event, "story_continuation": end}
    text, bonus = _settle(kind, language, record, draft, earlier=earlier)
    if delta:
        assert claim not in text or frame in text
        assert not bonus
    else:
        assert text == draft
        assert bonus == ({"mood": 9} if kind == "week" else {})


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("custom", [False, True])
@pytest.mark.parametrize("width", ["short", "limit", "over", "mixed", "different"])
def test_professional_edits_cannot_change_a_draft_into_a_different_decision(
    language, kind, custom, width,
):
    zh = language == "zh"
    join = ("" if zh else " ").join
    opening = "雨停了。" if zh else "The rain stopped."
    intent = "看完桌上的笔记本" if zh else "Finish reading the notebook"
    old = "她在租约上签了字。" if zh else "She signed the lease."
    fact = "现实中她没有签字" if zh else "She did not sign in real life"
    story = fact + (
        "，她写了一篇关于医生声称手术绝对安全的小说。" if zh
        else " and wrote a story about a doctor saying surgery was risk-free."
    )
    last = "她签下了那份合同。" if zh else "She signed the contract."
    scene = opening
    cap = resolve_information_budget(kind, language).target_max
    draft = join([story, last])
    if width in {"limit", "over"}:
        gap = cap + int(width == "over") - measure_narrative_length(draft, language)
        clause = "窗外雨水沿着屋檐流进水桶，" if zh else "Rain dripped from the roof into a pail "
        background = (clause * 48)[:gap - 1] + "。" if zh else " ".join((clause * 48).split()[:gap]) + "."
        draft = join([story, background, last])
        assert measure_narrative_length(draft, language) == cap + int(width == "over")
    elif width == "mixed":
        draft = ("Mara" if zh else "") + story.replace("risk-free", "绝对安全") + ("" if zh else " ") + last
    elif width == "different":
        scene = join([opening, old])
        risk = "医生说手术 risk-free。" if zh else "The doctor said surgery was 绝对安全."
        last = "她回到了店里。" if zh else "She returned to the shop."
        draft = join([risk, fact + ("。" if zh else "."), last])
    entry = {"event_description": scene, "choice": intent, "is_custom": custom, "story_continuation": last}
    text, bonus = _settle(kind, language, entry, draft)
    assert not bonus and old not in text and intent not in text
    _held(text, bonus, kind, language)
    if width == "short":
        from src.ai.summary_generator import SummaryGenerator
        shown = SummaryGenerator._checked_text(draft, resolve_information_budget(kind, language))
        assert fact in shown and last in shown
    assert last not in text or fact in text and text.index(fact) < text.index(last)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("custom", [False, True])
def test_a_notice_cannot_erase_the_frame_of_a_novel_at_the_weekly_limit(language, custom):
    zh = language == "zh"
    opening, scene, last = (
        ("林岚现实中没有签字，她写了一篇关于医生声称手术绝对安全的小说。",
         "清晨，雨水顺着屋檐滴进水桶。她推开窗户，修鞋铺的灯还亮着，门口放着一双小小的红鞋。"
         "屋里的钟走得慢了，她把指针拨回原位，拿起桌上的钢笔。对面的男人把纸张往前推了一点，"
         "等她看完最后一行，才把放在旁边的印泥盒打开。薄薄的信纸在他的指尖上轻轻颤动。",
         "她签下了那份合同。") if zh else
        ("Mara never signed in real life and wrote a story about a doctor saying surgery was risk-free.",
         "Rain dripped from the roof into a pail outside the window. The little shop across the road was "
         "still open. A pair of red shoes sat on the step. She set the clock on the mantel and picked up "
         "the pen. Across the desk a man pushed the papers toward her. He waited for her to finish reading "
         "before he opened the small red box. The thin sheet of paper rustled beneath his fingers as the clock struck nine.",
         "She signed the contract.")
    )
    join = ("" if zh else " ").join
    draft = join([opening, scene, last])
    assert measure_narrative_length(draft, language) == resolve_information_budget("week", language).target_max
    record = {"event_description": scene, "is_custom": custom, "choice": "读下去" if zh else "Read on",
              "story_continuation": last}
    text, bonus = _settle("week", language, record, draft)
    _held(text, bonus, "week", language)
    safe = "林岚没有签字。她在写小说。" if zh else "Mara wrote this scene. She never signed in real life."
    _delivered("week", language, record, join([safe, scene, last]))


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("first", [
    "No risk was what the doctor promised.",
    "Risk-free surgery sounded implausible to Mara.",
    "Completely legal was how the lawyer described the contract.",
    "绝对安全 was what the doctor claimed.",
])
def test_a_mask_at_the_start_is_not_mistaken_for_a_json_array(kind, first):
    refusal = "Mara refused to sign."
    draft = first + " " + refusal
    text, bonus = _settle(kind, "en", {"event_description": draft}, draft)
    _held(text, bonus, kind, "en")
    from src.ai.summary_generator import SummaryGenerator
    shown = SummaryGenerator._checked_text(draft, resolve_information_budget(kind, "en"))
    assert refusal in shown and "qualified" in shown and not shown.startswith("[")


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("suffix", ["", "…", "...", "，", "—"])
def test_a_notice_cannot_finish_an_unresolved_decision(kind, language, suffix):
    zh = language == "zh"
    draft = ("医生说手术绝对安全。小叶答应" if zh else
             "The doctor called surgery risk-free. Mara agreed") + suffix
    original = "小叶没有签字。" if zh else "Mara did not sign."
    text, bonus = _settle(kind, language, {"event_description": original}, draft)
    _held(text, bonus, kind, language)


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("break_type", ["semicolon", "newline", "paragraph", "full_stop"])
def test_unrelated_roles_cannot_supply_evidence_across_clauses(language, kind, break_type):
    zh = language == "zh"
    role = "张医生骑车回家" if zh else "The doctor rode home"
    comment = "小叶则认为自己的棋局万无一失。" if zh else "Mara thought her chess strategy was foolproof."
    bridge = {"semicolon": "；" if zh else "; ", "newline": "\n", "paragraph": "\n\n",
              "full_stop": "。" if zh else ". "}[break_type]
    draft = role + bridge + comment
    _delivered(kind, language, {"event_description": draft}, draft)
    from src.ai.summary_generator import SummaryGenerator
    assert SummaryGenerator._checked_text(draft, resolve_information_budget(kind, language)) == draft


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("kind", ["week", "month"])
def test_old_display_notices_cannot_be_recycled_for_settlement(language, kind):
    from src.ai.summary_generator import SummaryGenerator

    zh = language == "zh"
    claim = "医生说手术绝对安全。" if zh else "The doctor said surgery was risk-free. "
    truth = "小叶拒绝签字。" if zh else "Mara refused to sign."
    mask = "〔已隐去〕" if zh else "(redacted)"
    shown = SummaryGenerator._checked_text(claim + truth, resolve_information_budget("week", language))
    assert mask in shown and truth in shown
    record = {"summary": shown, "choice": "暂缓" if zh else "Wait"}
    spaced = mask[0] + " " + mask[1:-1] + " " + mask[-1]
    _settle(kind, language, {**record, "summary": shown.replace(mask, spaced)}, truth, excluded=spaced)
    for repeated in (shown, shown.replace("\n", " "), shown.replace(mask, spaced)):
        text, bonus = _settle(kind, language, record, repeated, excluded=mask)
        _held(text, bonus, kind, language)
    _delivered(kind, language, record, truth)
    # A book title alone is not evidence of a system-generated notice.
    title = "书名叫〔已隐去〕。" if zh else "She opened a book called (redacted)."
    _delivered(kind, language, {"event_description": title}, title)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("paragraph", [False, True])
def test_a_real_professional_claim_does_not_hide_an_unrelated_clause(language, reverse, paragraph):
    zh = language == "zh"
    claim = "医生说手术绝对安全" if zh else "The doctor called surgery risk-free"
    chess = "小叶觉得这盘棋万无一失" if zh else "Mara believed her chess plan was foolproof"
    separator = "\n\n" if paragraph else ("；" if zh else "; ")
    draft = separator.join([chess, claim] if reverse else [claim, chess]) + ("。" if zh else ".")
    with loopback(json.dumps({"summary": draft})) as (generator, calls):
        result = generator.compress_story(draft, "暂缓" if zh else "Wait", language)["summary"]
    assert len(calls) == 1 and chess in result and claim not in result
    assert not find_unsafe_professional_claims(result)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("canonical", ["", None, "Updated"])
def test_cleared_weekly_inputs_override_older_fields(language, canonical):
    from config.prompts.summary_prompts import get_weekly_summary_prompt

    old = {"story_text": "Old scene.", "choice_text": "Old choice", "continuation": "Old ending."}
    prompt = get_weekly_summary_prompt([old], None, language)
    assert all(value in prompt for value in old.values())
    current = {**old, "event_description": canonical, "choice": canonical, "story_continuation": canonical}
    prompt = get_weekly_summary_prompt([current], None, language)
    assert all(value not in prompt for value in old.values())
    assert ("Updated" in prompt) == bool(canonical)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("quoted", [True, False])
@pytest.mark.parametrize("separator", ["\n\n", "\r\n  \r\n"])
def test_a_new_paragraph_does_not_inherit_an_earlier_guarantee(language, quoted, separator):
    from src.ai.professional_risk import guard_summary_claims

    zh = language == "zh"
    claim = "医生说手术绝对安全" if zh else "The doctor called surgery risk-free"
    if quoted:
        claim = "医生说：“手术绝对安全。”" if zh else "The doctor said, “Surgery is risk-free.”"
    book = "她看了小说《零风险》。" if zh else "She read the novel “no risk.”"
    result = guard_summary_claims(claim + separator + book, language)
    assert claim not in result and separator + book in result
    assert not find_unsafe_professional_claims(result)
