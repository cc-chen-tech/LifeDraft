"""A previously migrated weekly answer must stay withdrawn after its replacement settles."""

from copy import deepcopy

import pytest

from config.prompts.story_prompts import get_round_event_prompt
from src.ai.daily_scene import recent_decisions
from src.ai.models import GameEvent
from src.database.models import Game, GameState, SessionLocal
from src.database.state_repository import StaleGameState, StateRepository
from src.game.daily_enrichment import summary_window
from src.game.daily_timeline import migrate_legacy_state
from src.game.round.daily_choice_processor import DailyChoiceProcessor, project_daily_choice
from src.game.state import PlayerState
from src.services.life_history import completed_days, life_history

pytestmark = pytest.mark.integration


@pytest.fixture
def saves(db_engine):
    previous = SessionLocal.kw["bind"]
    SessionLocal.configure(bind=db_engine)
    try:
        yield StateRepository()
    finally:
        SessionLocal.configure(bind=previous)


@pytest.mark.parametrize("language,old,withdrawn,new,answer", [
    ("zh", "旧稿里的青铜马。", "把青铜马卖掉", "码头的铜铃响了。", "开门迎客"),
    ("en", "A bronze horse stands in the yard.", "Sell the bronze horse", "A bell rings at the pier.", "Welcome the guests"),
], ids=["zh", "en"])
def test_original_calendar_copy_stays_withdrawn_after_first_choice(
    saves, language, old, withdrawn, new, answer,
):
    earlier = dict(week=0, round=0, event_description="Earlier.", choice="Stay")
    removed = dict(
        week="0", round="1.0", event_id="old", revision=1,
        event_description=old, choice=withdrawn, status="superseded",
    )
    menu = GameEvent(
        event_id="replacement", event_description=new,
        options=[dict(text=label, effects={}) for label in (answer, "Wait")],
    )
    raw = dict(week=0, current_round=1, round_history=[earlier, removed])
    # Older migrations projected the withdrawn occurrence without its status.
    saved = migrate_legacy_state(dict(raw, current_event_data=menu.model_dump()))
    saved["day_history"] = migrate_legacy_state(raw)["day_history"]
    assert "status" not in saved["day_history"][-1]
    with SessionLocal.begin() as db:
        db.add(Game(game_id=1, language=language, initial_state=saved))
    state = PlayerState.from_dict(saves.load_game_state(1))
    assert [day["event_description"] for day in completed_days(state)] == ["Earlier."]
    shown = [GameEvent.model_validate(state.current_event_data)]
    processor = DailyChoiceProcessor(
        player_state_getter=lambda: state, current_event_getter=lambda: shown[0],
        current_event_setter=lambda event: shown.__setitem__(0, event),
        language_getter=lambda: language,
    )
    choice = dict(event_id="replacement", revision=1, option_index=0)
    before = deepcopy(state.to_dict())
    with pytest.raises(StaleGameState):
        processor.make_choice(
            **choice, persist_callback=lambda staged: saves.save_game_progress(1, staged, expected_state_id=999)
        )
    assert state.to_dict() == before and saves.load_game_state(1) == saved
    processor.make_choice(**choice, persist_callback=lambda staged: saves.save_game_progress(1, staged))
    reloaded = PlayerState.from_dict(saves.load_game_state(1))
    expected = ["Earlier.", new]
    assert [d["event_description"] for d in completed_days(reloaded)] == expected
    assert [d["story_text"] for d in life_history(reloaded)] == expected
    assert [d["event_description"] for d in summary_window(reloaded, 0, 2, False)[0]] == expected
    assert reloaded.round_history == [earlier]
    assert [day["event_description"] for day in reloaded.day_history] == expected
    assert reloaded.replaced_weekly_records == [
        {"source": "round_history", "position": 1, "record": removed},
        {"source": "day_history", "position": 1,
         "record": dict(saved["day_history"][1], status="superseded")},
    ]
    state = reloaded
    before = deepcopy(reloaded.to_dict())
    replay = processor.make_choice(**choice, persist_callback=lambda staged: saves.save_game_progress(1, staged))
    assert replay == reloaded.day_history[-1]["choice_result"]
    with SessionLocal() as db:
        assert db.query(GameState).filter_by(game_id=1).count() == 1
    prompt_state = reloaded.to_prompt_context()
    assert [d["choice"] for d in recent_decisions(prompt_state)] == ["Stay", answer]
    prompt = get_round_event_prompt(prompt_state, language, 0, "", {})
    assert "replaced_weekly_records" not in prompt_state
    assert old not in prompt and withdrawn not in prompt
    assert reloaded.to_dict() == before


@pytest.mark.parametrize("position", [0, 1])
def test_projected_replacement_keeps_same_text_in_other_round_and_native_history(position):
    # Legacy round 6 and the regular weekend slot both project to day 6.
    kept = dict(week=0, round=6, event_description="同一份手稿。", choice_text="留存")
    old = dict(week="0", round="2.0", event_id="old", status="superseded",
               event_description=kept["event_description"], choice="收回")
    rows = [kept]
    rows.insert(position, old)
    menu = GameEvent(
        event_id="next", event_description="改订本。",
        options=[dict(text=label, effects={}) for label in ("装订", "寄出")],
    )
    raw = dict(week=0, current_round=2, round_history=rows)
    saved = migrate_legacy_state(dict(raw, current_event_data=menu.model_dump()))
    calendar = migrate_legacy_state(raw)["day_history"]
    native = dict(day_index=6, event_id="native", event_description=old["event_description"], choice="原生")
    saved["day_history"] = [native, *calendar]
    previous = {"source": "day_history", "position": 7, "record": dict(calendar[position], status="superseded")}
    saved["replaced_weekly_records"] = [previous]
    state = PlayerState.from_dict(saved)
    before = deepcopy(state.to_dict())
    event = GameEvent.model_validate(state.current_event_data)
    result = project_daily_choice(state, event, option_index=0).state
    assert state.to_dict() == before
    assert result.replaced_weekly_records[0] == previous
    assert result.day_history[:-1] == [native, calendar[1 - position]]
    assert [d["choice_text"] for d in life_history(result)] == ["原生", "留存", "装订"]


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("draft_first", [False, True])
@pytest.mark.parametrize("evidence", ["plain", "alias_index", "alias_effects", "draft_effects"])
def test_unanswered_calendar_copy_cannot_take_another_rounds_choice(
    saves, language, draft_first, evidence,
):
    zh = language == "zh"
    kept, answer = ("留存令。", "留存") if zh else ("Keep the order.", "Keep")
    new, action = ("新令。", "执行") if zh else ("New order.", "Act")
    draft = "" if draft_first else ("未选稿。" if zh else "Unanswered draft.")
    old = dict(week="0", round="2.0", event_id="old", status="superseded",
               event_description="旧令。" if zh else "Old order.", choice="撤回" if zh else "Withdraw")
    blank = dict(week=0, round=2, event_id="blank", event_description=draft)
    if evidence.startswith("alias"):
        old["choice_text"] = old.pop("choice")
        if evidence == "alias_index":
            old["choice_option_index"] = 0
        else:
            old["effects"] = {"mood": 2}
    elif evidence == "draft_effects":
        blank["effects"] = {"mood": 1}
    rows = [blank, old] if draft_first else [old, blank]
    # Both rounds project to day 6. Only the other round has a surviving answer.
    rows.append(dict(week=0, round=6, event_description=kept, choice_text=answer))
    raw = dict(week=0, current_round=2, round_history=rows)
    menu = GameEvent(event_id="replacement", event_description=new,
                     options=[dict(text=t, effects={}) for t in (action, "Wait")])
    saved = migrate_legacy_state(dict(raw, current_event_data=menu.model_dump()))
    saved["day_history"] = migrate_legacy_state(raw)["day_history"]
    with SessionLocal.begin() as db:
        db.add(Game(game_id=1, language=language, initial_state=saved))
    live = PlayerState.from_dict(saves.load_game_state(1))
    projected = project_daily_choice(live, GameEvent.model_validate(live.current_event_data), option_index=0)
    saves.save_game_progress(1, projected.state)
    reloaded = PlayerState.from_dict(saves.load_game_state(1))
    expected = [(kept, answer), (new, action)]
    assert [(d["story_text"], d["choice_text"]) for d in life_history(reloaded)] == expected
    assert [(d["event_description"], d["choice"]) for d in completed_days(reloaded)] == expected
    assert [d["event_description"] for d in summary_window(reloaded, 0, 6, False)[0]] == [kept, new]
    copies = [r for r in reloaded.replaced_weekly_records if r["source"] == "day_history"]
    assert [r["position"] for r in copies] == [0, 1]
    assert all(r["record"]["status"] == "superseded" for r in copies)


@pytest.mark.parametrize("omitted_withdrawal", [False, True])
@pytest.mark.parametrize("answer", [
    {"choice": "已选", "choice_option_index": 1},
    {"choice_text": "独立答案"},
    {"effects_applied": {"mood": 2}},
    {"choice_result": {"accepted": True}},
])
def test_unanswered_weekly_original_preserves_independent_calendar_answer(omitted_withdrawal, answer):
    original = dict(week=0, round=2, event_description="未选稿。")
    rows = [original]
    if omitted_withdrawal:
        rows.insert(0, dict(original, status="superseded", event_id="withdrawn", choice="旧答案"))
    raw = dict(week=0, current_round=2, round_history=rows)
    menu = GameEvent(event_id="replacement", event_description="新稿。",
                     options=[dict(text=t, effects={}) for t in ("走", "留")])
    saved = migrate_legacy_state(dict(raw, current_event_data=menu.model_dump()))
    day = migrate_legacy_state(raw)["day_history"][-1]
    day.update(status="committed", **answer)
    saved["day_history"] = [day]
    state = PlayerState.from_dict(saved)
    projected = project_daily_choice(state, GameEvent.model_validate(state.current_event_data), option_index=0)
    assert projected.state.day_history[:-1] == [day]
