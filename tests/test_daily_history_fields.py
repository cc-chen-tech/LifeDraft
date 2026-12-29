"""Old daily keys remain usable only when the corresponding current field is absent."""

from copy import deepcopy

import pytest

from scripts.model_smoke import _create_owned_fixture
from src.database.singletons import get_game_db
from src.game.daily_enrichment import daily_decision, daily_prose, summary_source, summary_window
from src.game.daily_timeline import build_daily_timeline, migrate_legacy_state
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from src.services.life_history import completed_days, life_history
from tests.test_narrative_envelopes import loopback

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures("story_edit_db")
@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("yearly", [False, True])
@pytest.mark.parametrize("case", ["old", "empty", "null", "edited"])
def test_daily_history_survives_save_and_summary_without_restoring_cleared_text(language, yearly, case):
    zh = language == "zh"
    old = ("她在南门下车。", "签订租约", "她签了字。") if zh else ("South gate.", "Sign the lease", "She signed.")
    new = ("她在北门下车。", "拒绝签约", "她没有签字。") if zh else ("North gate.", "Decline the lease", "She refused.")
    summary = "天空放晴了。" if zh else "The sky cleared."
    end = 364 if yearly else 27
    day = {
        "day_index": end, "event_id": "final", "story_date": "2026-12-31" if yearly else "2026-01-28",
        "summary_milestones": ["yearly" if yearly else "long_term"],
        "story_text": old[0], "choice_text": old[1], "continuation": old[2],
    }
    if case != "old":
        values = new if case == "edited" else (None if case == "null" else "",) * 3
        day.update(event_description=values[0], choice=values[1], story_continuation=values[2])
    expected = old if case == "old" else new if case == "edited" else ("", "", "")
    state = PlayerState(
        timeline=build_daily_timeline(start_date="2026-01-01", day_index=end + 1), timeline_version=2,
        day_history=[{"day_index": 0, "event_description": summary}, deepcopy(day)],
    )
    _, game = _create_owned_fixture(language=language)
    database = get_game_db()
    assert database.save_game_progress(game, state)
    with loopback(summary) as (generator, calls):
        loop = GameLoop(language=language, ai_generator=generator)
        loop.game_id = game
        try:
            loaded = loop.load_game(database.load_game_state(game), resume_workers=False)
            assert loop._generate_daily_milestone_summaries(loaded.day_history[-1], source_state=loaded)
            assert len(calls) == 1
            prompt = calls[0]["messages"][-1]["content"]
            assert all((value in prompt) == (value in expected) for value in old + new)
            assert database.save_game_progress(game, loaded)
            restored = database.load_game_state(game)
            assert restored["day_history"][-1] == loaded.day_history[-1] == day
            assert restored["yearly_summaries" if yearly else "four_week_summaries"][0]["summary"] == summary
            view = summary_window(loaded, 0, end, yearly)[0][-1]
            assert daily_decision(view) == expected[1:]
            text = "\n".join(filter(None, (expected[0], expected[2])))
            assert daily_prose(view) == text
            history = life_history(restored, for_review=True)
            assert len(history) == (2 if text else 1)
            if text:
                assert (history[-1]["story_text"], history[-1]["choice_text"]) == (text, expected[1])
        finally:
            loop.shutdown()


@pytest.mark.parametrize("migrated", [False, True])
@pytest.mark.parametrize("clear", ["", None])
def test_cleared_day_is_not_rebuilt_from_weekly_mirrors(migrated, clear):
    old = {"week": 0, "round": 0, "event_description": "她在南门下车。", "choice": "签订租约",
           "story_continuation": "她签了字。"}
    data = migrate_legacy_state({"round_history": [old]})
    if not migrated:
        data["day_history"] = [{"day_index": 0}]
    day = data["day_history"][0]
    day.update(event_description=clear, choice=clear, story_continuation=clear)
    before = deepcopy(data)
    assert life_history(data) == life_history(data, for_review=True) == []
    state = PlayerState.from_dict(data)
    view, = summary_window(state, 0, 0, False)[0]
    assert (daily_prose(view), daily_decision(view)) == ("", ("", ""))
    assert data == before


def test_alias_only_continuation_is_retained_but_a_cleared_choice_cannot_settle_today():
    data = {"day_history": [{"day_index": 0, "event_description": "到达。", "continuation": "休息。"}]}
    assert life_history(data)[0]["story_text"] == "到达。\n休息。"
    data["timeline"] = build_daily_timeline(start_date="2026-01-01", day_index=0)
    data["day_history"][0].update(legacy_week=0, choice="", choice_text="旧决定")
    assert not completed_days(data)


def test_clearing_one_field_does_not_suppress_unrelated_aliases_or_track_stale_values():
    row = {"day_index": 0, "event_description": "", "story_text": "旧正文", "choice_text": "等待", "continuation": "雨停了。"}
    state = PlayerState(day_history=[row])

    def source():
        return summary_source(*summary_window(state, 0, 0, False), False)

    first = source()
    state.day_history[0]["story_text"] = "另一旧正文"
    assert first == source()
    state.day_history[0]["continuation"] = "雨还在下。"
    assert first != source()
    item, = life_history(state)
    assert (item["story_text"], item["choice_text"]) == ("雨还在下。", "等待")


def test_untouched_v1_projection_can_still_fill_missing_fields_once():
    data = migrate_legacy_state({"round_history": [
        {"week": 0, "story_text": "旧屋。", "choice_text": "进门", "continuation": "开灯。"},
        {"week": 0, "event_description": "来信。"},
    ], "decision_history": [{"week": 0}, {"week": 0, "choice": "回信"}]})
    before = deepcopy(data)
    items = life_history(data)
    assert [(item["story_text"], item["choice_text"]) for item in items] == [
        ("旧屋。\n开灯。", "进门"), ("来信。", "回信"),
    ]
    assert data == before


def test_cleared_legacy_occurrence_does_not_borrow_a_second_round_on_the_same_day():
    data = migrate_legacy_state({"round_history": [
        {"week": 0, "event_description": "旧屋。", "choice": "进门"},
        {"week": 0, "event_description": "来信。", "choice": "回信"},
    ]})
    data["day_history"][0].update(event_description="", choice="")
    days, _ = summary_window(PlayerState.from_dict(data), 0, 0, False)
    assert [daily_prose(row) for row in days] == ["", "来信。"]
    assert [daily_decision(row)[0] for row in days] == ["", "回信"]


@pytest.mark.parametrize("current", ["", None, "她退回了信。"])
def test_split_legacy_prose_cannot_override_a_current_ending(current):
    row = {"day_index": 0, "legacy_week": 0, "legacy_event_description": "她看到信。",
           "legacy_story_continuation": "她签了字。", "story_continuation": current}
    state = PlayerState(day_history=[deepcopy(row)])
    expected = "\n".join(filter(None, ("她看到信。", current)))
    assert daily_prose(completed_days(state)[0]) == expected
    assert life_history(state)[0]["story_text"] == expected
    assert state.day_history == [row]


def test_invalid_alias_does_not_turn_into_prose_or_a_choice():
    row = {"day_index": 0, "story_text": ["过期"], "choice_text": {"text": "旧决定"}, "continuation": 1}
    projected, = completed_days({"day_history": [row]})
    assert daily_prose(projected) == ""
    assert projected.get("choice") == ""


@pytest.mark.parametrize("source", ["canonical", "alias", "mirror"])
@pytest.mark.parametrize("tail", ["", None, "她拒签了。"])
def test_migrated_ending_edit_keeps_the_body_without_reusing_the_original_ending(source, tail):
    row = {"week": 0, "choice": "读信"}
    if source == "canonical":
        row.update(event_description="她拿出信。", story_continuation="她签了字。")
    if source == "alias":
        row.update(story_text="她拿出信。", continuation="她签了字。")
    data = migrate_legacy_state({
        "round_history": [row],
        "story_history": [{"week": 0, "story": "她拿出信。", "continuation": "她签了字。"}],
    })
    data["day_history"][0]["story_continuation"] = tail
    before = deepcopy(data)
    (item,) = life_history(data, for_review=True)
    expected = "\n".join(filter(None, ("她拿出信。", tail)))
    assert item["story_text"] == expected
    (day,), _ = summary_window(PlayerState.from_dict(data), 0, 27, False)
    assert daily_prose(day) == expected
    assert data == before


@pytest.mark.parametrize("placeholder", ["", None])
def test_v1_empty_slots_can_still_recover_authoritative_story_and_decision(placeholder):
    data = migrate_legacy_state({
        "round_history": [{"week": 0, "event_description": placeholder,
                           "story_continuation": placeholder, "choice": placeholder}],
        "story_history": [{"week": 0, "story": "她拿出信。", "continuation": "她签了字。"}],
        "decision_history": [{"week": 0, "choice": "读信"}],
    })
    (row,) = life_history(data)
    assert (row["story_text"], row["choice_text"]) == ("她拿出信。\n她签了字。", "读信")


@pytest.mark.parametrize("first", [{}, {"summary": "她找到了信。"}])
def test_v1_without_prose_does_not_claim_a_later_round_or_its_choice(first):
    data = migrate_legacy_state({"round_history": [
        {"week": 0, "choice_option_index": 0, **first},
        {"week": 0, "story_text": "她进了门。", "choice_text": "开灯", "choice_option_index": 1},
    ]})
    days, _ = summary_window(PlayerState.from_dict(data), 0, 27, False)
    assert [daily_prose(day) for day in days] == [first.get("summary", ""), "她进了门。"]
    assert [daily_decision(day)[0] for day in days] == ["", "开灯"]
    assert [row["choice_option_index"] for row in life_history(data, for_review=True)
            if row.get("story_text")] == [1]


def test_a_cleared_projected_story_is_not_replaced_by_its_legacy_synopsis():
    from src.game.ending_history import review_history

    data = migrate_legacy_state({"round_history": [
        {"week": 0, "event_description": "她拿出信。", "story_continuation": "她签了字。",
         "choice": "签字", "summary": "她签了字。"},
        {"week": 0, "summary": "次日下雨。"},
    ]})
    data["day_history"][0].update(event_description="", story_continuation="", choice="")
    state = PlayerState.from_dict(data)
    assert [daily_prose(row) for row in summary_window(state, 0, 27, False)[0]] == ["", "次日下雨。"]
    assert [row["story_text"] for row in review_history(state)] == ["次日下雨。"]


@pytest.mark.parametrize("location", ["story_history", "story_text", "absent", "alias_tail", "mirror_tail"])
@pytest.mark.parametrize("ending", ["", None, "她拒绝了。"])
def test_editing_a_projected_tail_does_not_clear_a_separately_stored_body(location, ending):
    from src.game.ending_history import review_history

    source = {"week": 0, "choice": "查收", "story_continuation": "她签了字。", "summary": "她签了字。"}
    body = "她读了信。" if location in ("story_history", "story_text") else ""
    stories = [{"week": 0, "story": body}] if location == "story_history" else []
    if location == "mirror_tail":
        stories = [{"week": 0, "continuation": source.pop("story_continuation")}]
    if location == "alias_tail":
        source["continuation"] = source.pop("story_continuation")
    if location == "story_text":
        source["story_text"] = body
    data = migrate_legacy_state({"round_history": [source], "story_history": stories})
    data["day_history"][0]["story_continuation"] = ending
    state = PlayerState.from_dict(data)
    before = deepcopy(state.day_history)
    (day,), _ = summary_window(state, 0, 27, False)
    expected = "\n".join(filter(None, (body, ending)))
    assert daily_prose(day) == expected
    assert life_history(state)[0]["story_text"] == expected
    assert review_history(state)[0]["story_text"] == expected
    assert state.day_history == before


def test_original_alias_alone_is_not_evidence_that_a_synopsis_was_replaced():
    row = {"day_index": 0, "summary": "她进屋了。", "continuation": "她读了信。"}
    (day,) = completed_days({"day_history": [row]})
    assert daily_prose(day) == "她进屋了。\n她读了信。"


@pytest.mark.parametrize("field", [{}, {"event_description": ""}, {"event_description": None}])
def test_matching_ending_mirrors_do_not_invalidate_an_independent_synopsis(field):
    row = {"day_index": 0, "summary": "她进屋了。", "story_continuation": "她读了信。",
           "continuation": "她读了信。", **field}
    (day,) = completed_days({"day_history": [row]})
    assert daily_prose(day) == "她进屋了。\n她读了信。"
