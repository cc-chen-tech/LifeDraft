"""Professional safety and length must both hold for the summary a player receives."""

import json

import pytest

from scripts.model_smoke import _create_owned_fixture
from src.ai.budgets import measure_narrative_length, resolve_information_budget
from src.ai.professional_risk import find_unsafe_professional_claims
from src.ai.summary_generator import SummaryGenerator, display_summary_overflow_fallback
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.period_summaries import summary_text
from src.game.state import PlayerState
from src.game.weekly_summary import WeeklySummaryGenerator
from tests.test_narrative_envelopes import loopback

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures("story_edit_db")
@pytest.mark.parametrize("weekly,limit", [(True, 160), (False, 320)])
@pytest.mark.parametrize("with_notice", [False, True])
@pytest.mark.parametrize(
    "ending,follow_up",
    [
        ("医生说手术绝对安全。", ""),
        ("医生说没有治疗措施不是绝对安全的。", "相关结论尚不确定，请咨询有资质的专业人士。"),
    ],
)
def test_saved_summary_never_separates_a_claim_from_its_qualification(weekly, limit, ending, follow_up, with_notice):
    waiting = "你们在候诊室等了很久。"
    lead = waiting * ((limit - 24) // len(waiting))
    raw = lead + (ending if with_notice else "") + ("\n\n" + follow_up if follow_up else "")
    reply = json.dumps({"summary": raw, "bonus_effects": {"mood": 2}}) if weekly else raw
    record = {"story_continuation": lead + ("\n\n" + follow_up if follow_up else "")}
    _, game = _create_owned_fixture(language="zh")
    with loopback(reply) as (gen, calls):
        loop = GameLoop(language="zh", ai_generator=gen)
        try:
            if weekly:
                state = PlayerState(round_history=[{
                    "week": 0, "round": 0, "summary": lead,
                    **record,
                }])
                loop.player_state = state
                loop._init_round_services()
                loop._finalizer.defer_post_week_enrichment = True
                result = {}
                loop._finalizer.finalize_week(result)
                assert result.get("bonus_effects", {}) == ({} if with_notice else {"mood": 2})
                field = "weekly_summaries"
            else:
                day = {
                    "day_index": 27,
                    "story_date": "2026-01-28",
                    **record,
                    "choice": "继续等待。",
                    "summary_milestones": ["long_term"],
                }
                state = PlayerState(
                    timeline=build_daily_timeline(start_date="2026-01-01", day_index=28),
                    day_history=[day],
                )
                loop.player_state = state
                if with_notice:
                    with pytest.raises(ValueError, match="incomplete_period_summary"):
                        loop._generate_daily_milestone_summaries(day)
                else:
                    assert loop._generate_daily_milestone_summaries(day)
                field = "four_week_summaries"
            assert len(calls) == 1
            db = get_game_db()
            assert db.save_game_progress(game, state)
            entries = db.load_game_state(game)[field]
            if with_notice:
                if weekly:
                    assert entries[-1]["summary"] == "本周平静地度过了。"
                else:
                    assert not entries and not state.four_week_summaries
                return
            stored = entries[-1]
            text = summary_text(stored)
            assert text == stored["summary"] == getattr(state, field)[-1]["summary"]
            assert text.startswith(lead) and measure_narrative_length(text, "zh") <= limit
            assert not find_unsafe_professional_claims(text)
            if follow_up:
                assert follow_up in text
            assert "不是安全性仍需" not in text
            assert "医生说" not in text or "有资质的医疗专业人士评估。" in text
        finally:
            loop.shutdown()


def test_english_compaction_cannot_turn_a_warning_into_a_guarantee():
    lead = "The rain stopped. " * 30
    text = SummaryGenerator._checked_text(
        lead + "No surgery is risk-free.", resolve_information_budget("week", "en")
    )
    assert text.startswith("The rain stopped.") and "No surgery is (redacted)." in text
    assert "qualified medical professional" in text
    assert measure_narrative_length(text, "en") <= 100
    assert "No surgery is subject to real risks" not in text


def test_compaction_keeps_unrelated_sentences_after_an_unsafe_opening():
    raw = "医生说手术不是零风险。" + "你推开诊室的门。" * 20
    text = SummaryGenerator._checked_text(raw, resolve_information_budget("week", "zh"))
    assert "不是存在现实风险" not in text
    assert "你推开诊室的门。" in text
    assert measure_narrative_length(text, "zh") <= 160


def test_short_summary_can_keep_a_complete_professional_correction():
    result = SummaryGenerator._checked_text(
        "医生说手术绝对安全。", resolve_information_budget("week", "zh")
    )
    assert "医生说" in result and "有资质的医疗专业人士评估。" in result
    assert not find_unsafe_professional_claims(result)


def test_weekly_summary_final_pass_cannot_restore_an_overflowing_notice():
    lead = "你们在候诊室等了很久。" * 12
    with loopback(lead + "医生说这次治疗 risk-free。") as (gen, calls):
        result = WeeklySummaryGenerator(gen).generate_summary(
            0, {}, PlayerState(), [{"story_continuation": lead}],
        )
    text = result["summary_text"]
    assert len(calls) == 1 and lead not in text and "医生说" not in text
    assert measure_narrative_length(text, "zh") <= 160
    assert not find_unsafe_professional_claims(text)


def test_unterminated_safety_correction_cannot_invent_a_conclusion():
    text = SummaryGenerator._checked_text(
        "医生说这次治疗 risk-free。你轻轻把门带上", resolve_information_budget("week", "zh")
    )
    assert text == display_summary_overflow_fallback("zh")
    assert not find_unsafe_professional_claims(text)


@pytest.mark.parametrize("kind,repetitions", [("week", 10), ("month", 25)])
@pytest.mark.parametrize("end", ["", "小叶."])
def test_correction_cannot_drop_the_integer_part_of_a_decimal(kind, repetitions, end):
    budget = resolve_information_budget(kind, "en")
    source = "The doctor said 2.5 mg was risk-free. " + (
        "You carried a letter to the post office. " * repetitions
    ) + end
    text = SummaryGenerator._checked_text(source, budget)
    assert "5 mg was risk-free" not in text
    if "mg" in text:
        assert "The doctor said 2.5 mg" in text
        assert "qualified medical professional." in text
    assert "You carried a letter" in text
    assert measure_narrative_length(text, "en") <= budget.target_max


def test_ordinary_decimal_with_no_risk_is_preserved_when_compacting():
    budget = resolve_information_budget("week", "en")
    raw = "You walked 2.5 miles to the station. " + "A train passed. " * 40
    text = SummaryGenerator._checked_text(raw, budget)
    assert text.startswith("You walked 2.5 miles to the station.")
    assert measure_narrative_length(text, "en") <= budget.target_max


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("tail", ["", "母亲点头。"])
def test_complete_events_share_one_notice_per_domain(kind, tail):
    budget = resolve_information_budget(kind, "zh")
    events = (
        "医生说手术绝对安全，你摇头拒绝，决定先去另一家医院。",
        "医生说这次治疗没有风险，母亲表示仍要征求妹妹的意见。",
        "医生说药物绝对安全，你收起那张处方，陪母亲离开。",
    )
    raw = "".join(events) * (1 if kind == "week" else 2) + tail
    text = SummaryGenerator._checked_text(raw, budget)
    assert text.startswith("医生说") and "决定先去另一家医院" in text
    assert text.count("有资质的医疗专业人士评估。") == 1
    assert text.count("医生说") == text.count("〔已隐去〕") == raw.count("医生说")
    assert "母亲表示仍要征求妹妹的意见。" in text and "你收起那张处方，陪母亲离开。" in text

    assert not find_unsafe_professional_claims(text)
    assert measure_narrative_length(text, "zh") <= budget.target_max


def test_chinese_summary_with_english_terminator_keeps_the_last_action():
    text = SummaryGenerator._checked_text(
        "医生说这次治疗 risk-free。你轻轻把门带上.", resolve_information_budget("week", "zh")
    )
    assert "risk-free" not in text
    assert "你轻轻把门带上." in text


@pytest.mark.parametrize(
    "intro",
    [
        "The doctor called it “absolutely safe.” The procedure was risk-free. ",
        'The doctor called it "absolutely safe." The procedure was risk-free. ',
        "The lawyer called it “completely legal.” The scheme was risk-free. ",
    ],
)
def test_compaction_cannot_split_a_professional_context_at_a_closing_quote(intro):
    summary = SummaryGenerator._checked_text(
        intro + "A train passed. " * 28, resolve_information_budget("week", "en")
    )
    assert "A train passed." in summary
    assert "risk-free" not in summary


@pytest.mark.parametrize("warning", [
    "The doctor said the surgery was not risk-free.",
    "Surgery is not risk-free.",
    "No surgery is risk-free.",
])
def test_repacking_cannot_change_the_language_of_the_guard(warning):
    summary = SummaryGenerator._checked_text(
        warning + " 小叶 waited outside.", resolve_information_budget("week", "en")
    )
    assert "小叶 waited outside." in summary
    assert "subject to real risks" not in summary
    assert not find_unsafe_professional_claims(summary)


def test_budget_does_not_promote_another_claim_after_an_oversize_correction():
    source = (
        "The doctor told her that surgery would be absolutely safe despite the people "
        "waiting for her outside. " + "A train passed. " * 24 + "No surgery is risk-free."
    )
    summary = SummaryGenerator._checked_text(source, resolve_information_budget("week", "en"))
    assert "A train passed." in summary
    assert "No surgery is subject to real risks" not in summary


def test_an_oversized_middle_cannot_be_dropped_just_to_fit_the_ending():
    source = (
        "医生说手术绝对安全，母亲坚持换家医院。"
        + "等候室里的长椅早已坐满了人，" * 13
        + "大家挤在走廊里。你在门外等。"
    )
    summary = SummaryGenerator._checked_text(source, resolve_information_budget("week", "zh"))
    assert summary == display_summary_overflow_fallback("zh")

    assert measure_narrative_length(summary, "zh") <= 160


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize(
    "lang,lead,claim,ending,forbidden",
    [
        ("zh", "你在门口等。", "医生说手术绝对安全；没有风险，签字吧。", "你犹豫了。", "没有风险"),
        ("zh", "你在门口等。", "律师说代持完全合法；没有风险，你签字吧。", "你犹豫了。", "没有风险"),
        ("zh", "你在门口等。", "医生说：“手术绝对安全！没有风险，签字吧。”", "你犹豫了。", "签字吧"),
        ("zh", "你在门口等。", "医生说：“手术绝对安全。”", "你犹豫了。", "”"),
        ("zh", "你在门口等。", "医生说手术绝对安全；\n没有风险，签字吧。", "你犹豫了。", "签字吧"),
        ("en", "You waited. ", "The doctor said surgery was absolutely safe; signing would be risk-free. ",
         "You hesitated.", "risk-free"),
        ("en", "You waited. ", "The lawyer said, “It is completely legal! There is no risk, sign now.” ",
         "You hesitated.", "sign now"),
    ],
)
def test_qualification_is_atomic_across_clauses_and_quoted_sentences(kind, lang, lead, claim, ending, forbidden):
    budget = resolve_information_budget(kind, lang)
    unit = measure_narrative_length(lead, lang)
    opening = lead * ((budget.target_max - 24) // unit)
    summary = SummaryGenerator._checked_text(opening + claim + ending, budget)
    # The quotation and decision may be shown together, never one in isolation.
    assert summary.startswith(lead) and summary.rsplit("\n", 1)[0].endswith(ending)
    assert summary.count("〔已隐去〕" if lang == "zh" else "(redacted)") >= 1
    assert all(term not in summary for term in (
        "绝对安全", "完全合法", "没有风险", "risk-free", "absolutely safe", "completely legal", "no risk",
    ))
    assert ("有资质的" if lang == "zh" else "qualified") in summary
    qualified = claim
    for term in ("绝对安全", "完全合法", "没有风险", "risk-free", "absolutely safe", "completely legal", "no risk"):
        qualified = qualified.replace(term, "〔已隐去〕" if lang == "zh" else "(redacted)")
    assert summary.rsplit("\n", 1)[0].endswith(qualified + ending)
    if forbidden in ("签字吧", "sign now", "”"):
        assert forbidden in summary and summary.index(lead) < summary.index(forbidden) < summary.index(ending)

    assert measure_narrative_length(summary, lang) <= budget.target_max


@pytest.mark.parametrize("quote", ["医生说：“手术 risk-free。”", "医生说：「手术 risk-free！」"])
def test_a_mixed_language_quote_and_the_next_event_both_survive(quote):
    text = SummaryGenerator._checked_text(quote + "你回到门外。", resolve_information_budget("week", "zh"))
    assert text.splitlines()[0] == quote.replace("risk-free", "〔已隐去〕") + "你回到门外。"


def test_a_short_safe_quotation_with_an_inner_full_stop_stays_whole():
    story = "你问：“母亲呢？她在哪儿？”医生说这次治疗 risk-free。你抱住了她。"
    summary = SummaryGenerator._checked_text(story, resolve_information_budget("week", "zh"))
    assert summary.splitlines()[0] == story.replace("risk-free", "〔已隐去〕")


@pytest.mark.parametrize("kind,repetitions", [("week", 39), ("month", 99)])
@pytest.mark.parametrize(
    "attribution",
    ["The doctor signed the report.", "The doctor signed the report; the surgery was absolutely safe."],
)
def test_professional_attribution_after_a_quote_cannot_be_lost(kind, repetitions, attribution):
    budget = resolve_information_budget(kind, "en")
    lead = "We waited. " * repetitions
    story = lead + "“It is risk-free.” " + attribution
    text = SummaryGenerator._checked_text(story, budget)
    assert text.startswith("We waited. ") and "“It is (redacted).”" in text
    assert "The doctor signed the report" in text and "qualified" in text
    assert "risk-free" not in text
    assert measure_narrative_length(text, "en") <= budget.target_max


def test_an_unrelated_event_after_a_mixed_warning_is_preserved():
    story = "The doctor said “Surgery is not risk-free.” 小叶 waited outside."
    text = SummaryGenerator._checked_text(story, resolve_information_budget("week", "en"))
    assert text.splitlines()[0] == story.replace("risk-free", "(redacted)")
    assert "qualified medical professional" in text


@pytest.mark.parametrize("word", ["parents'", "parents’", "cousins'", "friend's"])
def test_possessives_do_not_swallow_independent_narration(word):
    intro = f"Your {word} car was outside. " + "We waited. " * 38
    story = intro + "The doctor said surgery was absolutely safe."
    text = SummaryGenerator._checked_text(story, resolve_information_budget("week", "en"))
    assert text.startswith(f"Your {word} car was outside.") and "We waited." in text
    assert "The doctor said surgery was (redacted)." in text


@pytest.mark.parametrize("kind", ["week", "month"])
@pytest.mark.parametrize("version", ["unsafe", "oversize", "zh", "continuation"])
def test_compaction_cannot_promote_a_new_professional_statement(kind, version):
    extra = kind == "month"
    language = "zh" if version == "zh" else "en"
    if version == "zh":
        lead = "你在候诊室等了好久。" * (9 + 16 * extra)
        rest = "医生说手术绝对安全；没有风险，签字吧。医生强调手术并非零风险。"
    elif version == "oversize":
        lead = "We waited. "
        rest = "The weather was warm, " * (26 + 31 * extra) + "she said. No surgery is risk-free."
    else:
        lead = "We waited. " * (37 + 60 * extra) + "A train passed. "
        rest = "The doctor said surgery was absolutely safe; signing was risk-free. No surgery is risk-free."
        if version == "continuation":
            rest = "The doctor said, “The operation is absolutely safe.” Just sign here; there is no risk."
    text = SummaryGenerator._checked_text(lead + rest, resolve_information_budget(kind, language))
    if version == "oversize":
        assert text == display_summary_overflow_fallback(language)
    else:
        assert text.startswith("你在候诊室等了好久。" if language == "zh" else "We waited.")
        assert ("〔已隐去〕" if language == "zh" else "(redacted)") in text
        assert not find_unsafe_professional_claims(text)
        assert all(t not in text for t in ("绝对安全", "没有风险", "零风险", "risk-free", "absolutely safe", "no risk"))


@pytest.mark.parametrize(
    "intro",
    [
        "In '98, the clinic wasn't open. ",
        "'Your parents' car is here.' You couldn't move. ",
        "'Your parents' friends are here. They're waiting.' You couldn't move. ",
        "Your parents' and sisters' cars weren't there. ",
    ],
)
@pytest.mark.parametrize("kind", ["week", "month"])
def test_summary_and_prose_agree_on_quoted_dialogue_and_apostrophes(kind, intro):
    budget = resolve_information_budget(kind, "en")
    lead = intro + "We waited. " * (37 if kind == "week" else 97)
    story = lead + "The doctor said surgery was absolutely safe."
    summary = SummaryGenerator._checked_text(story, budget)
    assert summary.startswith(intro) and "We waited." in summary
    assert "The doctor said surgery was (redacted)." in summary
    mixed = SummaryGenerator._checked_text(intro + "Surgery is risk-free. 小叶 waved.", budget)
    assert mixed.splitlines()[0] == intro + "Surgery is (redacted). 小叶 waved."


@pytest.mark.parametrize(
    "lead,tail",
    [
        ('You bought a 27" monitor. ', '小叶 waved.'),
        ('You bought a 27" monitor. ', '小叶 bought a 13" laptop.'),
        ('You measured 6\'2" against the doorframe. ', '小叶 measured 5\'7".'),
        ('You needed a 5" by 8" case. ', '小叶 waved.'),
        ('You heard her say, "I waited. Is the train here?" ', '小叶 waved.'),
    ],
)
def test_summary_retains_measurements_and_closed_dialogue(lead, tail):
    source = lead + "Surgery is risk-free. " + tail
    summary = SummaryGenerator._checked_text(source, resolve_information_budget("week", "en"))
    assert summary.splitlines()[0] == lead + "Surgery is (redacted). " + tail


@pytest.mark.parametrize(
    "source,expected",
    [
        ('你走出房间。"医生说手术 risk-free。"你回家。', "你走出房间。你回家。"),
        ('医生说手术 risk-free。"你回家。"', '"你回家。"'),
        ('"你回家。"医生说手术 risk-free。', '"你回家。"'),
        ('你买了一台 27" 显示器。医生说手术 risk-free。你关上门。', '你买了一台 27" 显示器。你关上门。'),
    ],
)
def test_only_the_closing_mark_belongs_to_the_previous_summary_unit(source, expected):
    text = SummaryGenerator._checked_text(source, resolve_information_budget("week", "zh"))
    assert text.splitlines()[0] == source.replace("risk-free", "〔已隐去〕")
    displayed = text.splitlines()[0]
    restored = displayed.replace('"医生说手术 〔已隐去〕。"', "").replace("医生说手术 〔已隐去〕。", "")
    assert restored == expected


@pytest.mark.parametrize("size", ['27"', "27-inch", '6\'2"'])
def test_measurement_cannot_consume_a_later_speakers_quote(size):
    attribution = f'The doctor pointed to the {size} screen and said, '
    story = attribution + '"Surgery is risk-free." 小叶 waved.'
    budget = resolve_information_budget("week", "en")
    short = SummaryGenerator._checked_text(story, budget)
    assert short.splitlines()[0] == story.replace("risk-free", "(redacted)")
    tail = "We waited. " * 38 + "You left."
    long = attribution + '"Surgery is absolutely safe." ' + tail
    text = SummaryGenerator._checked_text(long, budget)
    assert text.startswith(attribution + '"Surgery is (redacted)."') and "You left." in text


def test_a_spoken_number_keeps_its_actual_closing_quote():
    story = 'He said, "I was 27" and then left. Surgery is risk-free. 小叶 waved.'
    summary = SummaryGenerator._checked_text(story, resolve_information_budget("week", "en"))
    assert summary.splitlines()[0] == story.replace("risk-free", "(redacted)")


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("intermediate,settling", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("mixed", [True, False])
def test_safety_edits_do_not_reverse_an_opinion(language, intermediate, settling, mixed):
    zh = language == "zh"
    belief = "她不相信手术" if zh else "Mara did not believe surgery was "
    guarantee = "绝对安全" if zh != mixed else "risk-free"
    last = "她把信放回抽屉。" if zh else "She put the letter away."
    text, award = SummaryGenerator._checked_candidate(
        belief + guarantee + ("。" if zh else ". ") + last,
        resolve_information_budget("week", language),
        intermediate=intermediate, settling_period=settling,
    )
    if settling:
        assert not text and not award
        return
    assert belief in text and last in text and guarantee not in text
    assert ("〔已隐去〕" if zh else "(redacted)") in text
    assert not find_unsafe_professional_claims(text)


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("at_limit", [False, True])
@pytest.mark.parametrize("mixed", [True, False])
def test_round_and_year_cannot_promote_a_fictional_signature(language, at_limit, mixed):
    zh = language == "zh"
    truth = "林岚现实中没有签字" if zh else "Mara never signed in real life"
    story = "，她在写一篇关于医生声称手术" if zh else " and wrote about a doctor saying surgery was "
    guarantee = "绝对安全" if zh != mixed else "risk-free"
    end = "她签下了合同。" if zh else "She signed the contract."
    first = truth + story + guarantee + ("的小说。" if zh else ". ")
    budget = resolve_information_budget("week", language)
    gap = budget.compression_threshold - measure_narrative_length(first + end, language)
    scene = ("雨" * (gap - 1) + "。" if zh else "Rain " * (gap - 1) + "fell. ") if at_limit else ""
    draft = first + scene + end
    if at_limit:
        assert measure_narrative_length(draft, language) == budget.compression_threshold
    for period in ("week", "year"):
        target = resolve_information_budget(period, language)
        result = SummaryGenerator._checked_text(draft, target)
        assert end not in result or truth in result
        assert not find_unsafe_professional_claims(result)
        assert measure_narrative_length(result, language) <= target.compression_threshold
        if not at_limit or period == "year":
            assert truth in result and end in result


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("separate", [True, False])
def test_distant_or_separate_claims_do_not_inherit_a_speaker(language, separate):
    zh = language == "zh"
    lead = "医生说手术绝对安全。" if zh else "The doctor said surgery was risk-free."
    bridge = "\n" if separate else ("雨下大了。" if zh else " It rained. ")
    later = "她以为计划万无一失。" if zh else "She thought her plan was foolproof."
    original = lead + bridge + later
    budget = resolve_information_budget("week", language)
    text = SummaryGenerator._checked_text(original, budget)
    assert later in text and lead not in text
    assert ("〔已隐去〕" if zh else "(redacted)") in text
    assert SummaryGenerator._checked_text(text, budget) == text
