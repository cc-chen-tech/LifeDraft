"""Synthetic saves through the actual SQLite source reader, prompt and coverage check."""

from copy import deepcopy

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from config.feature_flags import reset_features, set_feature
from config.prompts.world_prompts import get_daily_world_projection_prompt
from src.ai.models import EventOption, GameEvent
from src.database.models import Base, Game, GameState
from src.game.daily_enrichment import apply_daily_enrichment, daily_extraction_state
from src.game.daily_timeline import build_daily_timeline, migrate_legacy_state
from src.game.state import PlayerState
from src.game.world_projection_coverage import detect_world_change_signals
from src.game.world_projection_schema import compute_projection_source_hash
from src.game.world_projection_state import apply_world_projection_patch
from src.services.daily_world_projection import DailyWorldProjectionService
from src.services.entity_recognition_history import build_entity_recognition_history

pytestmark = pytest.mark.unit


@pytest.fixture
def service(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'projection.sqlite'}")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, expire_on_commit=False)
    with sessions.begin() as session:
        session.add(Game(game_id=1, language="zh", initial_state={}))
    set_feature("daily_enrichment_history", True)
    try:
        yield DailyWorldProjectionService(session_factory=sessions, extraction_workers=1)
    finally:
        reset_features()
        engine.dispose()


def save(service, data):
    with service.session_factory() as session, session.begin():
        session.add(GameState(game_id=1, week=0, age=18, state_json=data))


def event(index, text):
    return {
        "day_index": index,
        "event_id": f"event-{index}",
        "revision": 1,
        "event_description": text,
        "options": [{"text": "留下"}, {"text": "过桥"}],
        "choice_option_index": 0,
        "choice": "留下",
        "world_projection_status": "pending",
    }


def settle(state, day, locations, landmark, clue):
    state.day_history.append(day)
    state.timeline = build_daily_timeline(start_date="2026-02-01", day_index=day["day_index"] + 1)
    apply_daily_enrichment(
        state,
        day,
        {},
        {
            "location_updates": [
                {"action": "confirm", "character": name, "location": place}
                for name, place in locations.items()
            ]
        },
        {"landmarks": [{"name": landmark, "description": clue}]},
    )
    day["postprocessing_status"] = "complete"


def project(state, day, patch):
    # Explicit fixture data for the real materializer. No provider is run.
    source = {key: day[key] for key in ("event_id", "revision", "day_index")}
    source["source_hash"] = compute_projection_source_hash(day["event_description"], day["options"])
    apply_world_projection_patch(
        state,
        {
            **source,
            "status": "ready",
            "story_patch_json": {},
            "option_patches_json": {"0": patch, "1": {}},
        },
        0,
    )
    day.update(world_projection_identity=source, world_projection_status="applied")


def history():
    state = PlayerState(timeline_version=2, save_branch="ours", player_name="林阔")
    early = event(0, "阿何在老街，桥上有一封信。")
    settle(state, early, {"阿何": "老街"}, "石桥", "蓝信封")
    project(
        state,
        early,
        {"location_updates": [{"action": "confirm", "character": "顾姨", "location": "旧宅"}]},
    )
    today = event(1, "小丁现身渡口。")
    settle(state, today, {"掌柜": "后院"}, "码头", "当日选择回执")
    later = event(2, "小丁在西塔，阿何到了北港。")
    settle(state, later, {"阿何": "北港", "小丁": "西塔"}, "西塔", "黄蜡印")
    return state, today


def claim(service, data, day):
    save(service, data)
    row = service.ensure_world_projection(1, day, data)
    owner = "single-worker"
    with service.session_factory() as session, session.begin():
        tasks = service.repository_factory(session).claim_due(row.next_attempt_at, owner, 1)
        assert [task.projection_id for task in tasks] == [row.projection_id]
    return service._claimed_snapshot(row.projection_id, owner)


def load(service, data, day):
    source, error = service._validated_canonical_source(claim(service, data, day))
    assert error is None and source is not None
    assert source["story"] == day["event_description"]
    assert source["options"] == day["options"]
    return source["tracked_state"]


@pytest.mark.parametrize("language", ["zh", "en"])
def test_late_projection_uses_only_earlier_receipts_for_prompt_and_coverage(service, language):
    state, day = history()
    data = state.to_dict()
    assert data["landmarks"]["西塔"]["description"] == "黄蜡印"
    tracked = load(service, data, day)
    prompt = get_daily_world_projection_prompt(
        day["event_description"], day["options"], language, tracked
    )
    for token in ("北港", "西塔", "黄蜡印", "掌柜", "当日选择回执"):
        assert token not in prompt
    assert tracked["character_locations"]["阿何"]["location"] == "老街"
    assert tracked["character_locations"]["顾姨"]["location"] == "旧宅"
    assert "蓝信封" in prompt and "石桥" in prompt
    assert "小丁" not in tracked["character_locations"]
    signals = detect_world_change_signals(day["event_description"], day["options"], tracked)
    assert not signals.requires_nonempty_patch
    with service.session_factory() as session:
        assert session.query(GameState).one().state_json == data


def test_repair_does_not_expose_selected_outcome_or_future_projection(service):
    state, day = history()
    project(
        state,
        day,
        {"location_updates": [{"action": "confirm", "character": "新客", "location": "码头"}]},
    )
    project(
        state,
        state.day_history[2],
        {
            "fact_updates": [
                {"action": "new", "subject": "来人", "category": "身份", "fact": "来人是妹妹"}
            ]
        },
    )
    data = state.to_dict()
    assert data["world_projection_state"]["world"]["fact_updates"]
    tracked = load(service, data, day)
    assert not tracked["fact_updates"]
    assert "新客" not in tracked["character_locations"]
    assert "顾姨" in tracked["character_locations"]


@pytest.mark.parametrize("condition", ["off", "weekly", "current"])
def test_closed_flag_weekly_and_unsettled_current_event_keep_live_context(service, condition):
    state, day = history()
    data = state.to_dict()
    if condition == "off":
        set_feature("daily_enrichment_history", False)
    elif condition == "weekly":
        data.pop("timeline")
    else:
        day = event(3, "来客敲门。")
        day.pop("day_index")
        data["current_event_data"] = day
    assert load(service, data, day) == service._compact_tracked_state(data)


@pytest.mark.parametrize("invalid", ["foreign", "draft", "duplicate", "bad_hash", "wrong_option"])
def test_prior_projection_requires_an_unambiguous_matching_choice(service, invalid):
    state, day = history()
    data = state.to_dict()
    early = data["day_history"][0]
    if invalid == "foreign":
        early["save_branch"] = "other"
    elif invalid == "draft":
        early["status"] = "superseded"
    elif invalid == "duplicate":
        data["day_history"].append({**deepcopy(early), "event_id": "other"})
    elif invalid == "bad_hash":
        early["event_description"] = "另一稿"
    else:
        early["choice_option_index"] = 1
    tracked = load(service, data, day)
    assert "顾姨" not in tracked["character_locations"]
    assert not tracked["character_locations"]
    assert not tracked["landmarks"]


@pytest.mark.parametrize("invalid", ["foreign", "ambiguous", "superseded", "future", "misdated"])
def test_projection_requires_unique_accepted_target_on_this_branch(service, invalid):
    state, day = history()
    data = state.to_dict()
    current = data["day_history"][1]
    if invalid == "foreign":
        current["save_branch"] = "foreign"
    elif invalid == "ambiguous":
        data["day_history"].append({**current, "event_id": "other"})
    elif invalid == "future":
        data["timeline"]["day_index"] = 1
    elif invalid == "misdated":
        data["day_history"].pop(1)
        data["current_event_data"] = {**current}
        data["current_event_data"].pop("day_index")
    else:
        current["status"] = "superseded"
    source, error = service._validated_canonical_source(claim(service, data, day))
    assert source is None and error == "source_superseded"


def test_stale_current_copy_cannot_bypass_history_or_receipt_landmark_boundary(service):
    state, day = history()
    data = state.to_dict()
    data["current_event_data"] = {**day}
    data["current_event_data"].pop("day_index")
    data["landmarks"]["石桥"]["description"] = "明天的黄蜡印"
    tracked = load(service, data, day)
    assert tracked["landmarks"]["石桥"]["description"] == "蓝信封"
    assert "西塔" not in tracked["landmarks"]


def test_untracked_locations_and_clues_are_not_restored_from_legacy_fallback(service):
    state, day = history()
    data = state.to_dict()
    data.pop("world_projection_state")
    data["world_model_data"]["active_commitments"] = [{"description": "日后才签的契约"}]
    data["world_model_data"]["causal_chains"] = [{"cause": "日后才查出的病情"}]
    data["day_history"][0]["postprocessing_status"] = "failed"
    tracked = load(service, data, day)
    assert not tracked["active_commitments"] and not tracked["causal_chains"]
    assert tracked["character_locations"]["阿何"]["location"] == "老街"
    assert "西塔" not in tracked["landmarks"]


def test_changed_source_hash_remains_rejected_after_claim(service):
    state, day = history()
    data = state.to_dict()
    data["day_history"][1]["event_description"] = "替换原稿"
    source, error = service._validated_canonical_source(claim(service, data, day))
    assert source is None and error == "source_hash_mismatch"


def test_same_day_unconfirmed_receipt_and_opaque_future_tags_are_not_evidence(service):
    state, day = history()
    data = state.to_dict()
    data["day_history"][0]["postprocessing_status"] = "pending"
    layer = data["world_projection_state"]
    layer["world"]["location_updates"].extend(
        [
            {"character": "陌生人", "location": "北港"},
            {
                "character": "同名人",
                "location": "新街",
                "source": {"day_index": 0, "event_id": "event-0", "revision": 2},
            },
        ]
    )
    tracked = load(service, data, day)
    assert set(tracked["character_locations"]) == {"顾姨"}
    assert not tracked["landmarks"]


def reload_state(service):
    with service.session_factory() as session:
        return PlayerState.from_dict(session.query(GameState).one().state_json)


@pytest.mark.parametrize(
    "drift",
    [
        "choice",
        "edited",
        "ledger_only",
        "ledger_day",
        "ledger_event",
        "ledger_revision",
        "ledger_text_day",
        "ledger_bool_day",
        "ledger_missing_day",
        "identity_only",
        "pointer",
        "duplicate",
        "wrong_day",
        "wrong_revision",
        "changed_menu",
        "legacy",
        "confirmed",
    ],
)
def test_receipt_provenance_is_shared_without_erasing_the_accepted_story(service, drift):
    state, day = history()
    early = state.day_history[0]
    apply_daily_enrichment(
        state,
        early,
        {"summary": "过期摘要", "storyline_updates": [{"action": "new", "description": "旧承诺"}]},
        {
            "fact_updates": [{"action": "new", "subject": "旧铺", "fact": "铺面已售"}],
            "habit_updates": [{"action": "new", "character": "阿何", "habit": "夜里记账"}],
            "location_updates": [{"action": "confirm", "character": "阿何", "location": "旧街"}],
        },
        {"landmarks": [{"name": "旧铺", "description": "柜台有张借据"}]},
    )
    day.pop("postprocessing")
    day["postprocessing_status"] = "pending"
    data = state.to_dict()
    prior = data["day_history"][0]
    identity = prior["world_projection_identity"]
    if drift in {"identity_only", "legacy", "wrong_day", "wrong_revision", "changed_menu"}:
        data.pop("world_projection_state")
    if drift in {"legacy", "ledger_only"}:
        prior.pop("world_projection_identity")
    if drift in {"choice", "ledger_only"}:
        prior.update(choice_option_index=1, choice="过桥")
    elif drift in {"edited", "identity_only"}:
        prior["event_description"] = "新稿中店铺仍在。"
    elif drift == "ledger_day":
        data["world_projection_state"]["applied_sources"][0]["day_index"] = 5
    elif drift == "ledger_event":
        data["world_projection_state"]["applied_sources"][0]["event_id"] = "another"
    elif drift == "ledger_revision":
        data["world_projection_state"]["applied_sources"][0]["revision"] = 2
    elif drift in {"ledger_text_day", "ledger_bool_day", "ledger_missing_day"}:
        prior.update(choice_option_index=1, choice="过桥")
        entry = data["world_projection_state"]["applied_sources"][0]
        if drift == "ledger_missing_day":
            entry.pop("day_index")
        else:
            entry["day_index"] = True if drift == "ledger_bool_day" else "0"
    elif drift == "pointer":
        identity["event_id"] = "another"
    elif drift == "duplicate":
        data["world_projection_state"]["applied_sources"] *= 2
    elif drift == "wrong_day":
        identity["day_index"] = 2
    elif drift == "wrong_revision":
        identity["revision"] = True
    elif drift == "changed_menu":
        prior["options"][1]["text"] = "归还借据"

    tracked = load(service, data, day)
    loaded = reload_state(service)
    before = loaded.to_dict()
    view = daily_extraction_state(loaded, loaded.day_history[1])
    current = view.day_history[0]
    assert loaded.to_dict() == before
    assert current["event_description"] == prior["event_description"]
    assert current["choice"] == prior["choice"]
    valid = drift in {"legacy", "confirmed"}
    assert bool(view.pending_storylines) == bool(view.established_facts) == valid
    assert bool(view.character_habits) == ("旧铺" in view.landmarks) == valid
    assert ("postprocessing" in current) == bool(current.get("summary")) == valid
    assert ("阿何" in tracked["character_locations"]) == ("旧铺" in tracked["landmarks"]) == valid
    assert ("顾姨" in tracked["character_locations"]) == (drift == "confirmed")


@pytest.mark.parametrize("mode", ["unchanged", "rebuilt", "wrong_choice", "revised", "disabled"])
def test_malformed_receipt_stays_isolated_across_reload_until_repaired(service, mode):
    state, day = history()
    data = state.to_dict()
    layer = data["world_projection_state"]
    valid = deepcopy(layer["applied_sources"][0])
    layer["applied_sources"][0].update(day_index=False, option_index=1, note="无关内容")
    layer["world"] = {}
    before = deepcopy(data)
    set_feature("daily_enrichment_history", mode != "disabled")
    normalized = PlayerState.from_dict(data).to_dict()
    assert data == before
    saved = normalized["world_projection_state"]
    assert saved["applied_sources"] == []
    if mode == "disabled":
        assert "unverified_sources" not in saved
        return
    assert saved["unverified_sources"] == [{"event_id": "event-0", "revision": 1}]
    prior = normalized["day_history"][0]
    if mode == "rebuilt":
        saved["applied_sources"] = [valid]
    elif mode == "wrong_choice":
        saved["applied_sources"] = [dict(valid, option_index=1)]
    elif mode == "revised":
        prior["revision"] = prior["world_projection_identity"]["revision"] = 2
    saved["unverified_sources"].extend(
        [
            {"event_id": "event-0", "revision": True},
            {"event_id": "event-1", "revision": []},
            {"event_id": "unknown", "revision": 1, "note": "无关内容"},
        ]
    )
    tracked = load(service, normalized, day)
    live = reload_state(service)
    view = daily_extraction_state(live, live.day_history[1])
    assert view.day_history[0]["event_description"] == "阿何在老街，桥上有一封信。"
    assert view.day_history[0]["choice"] == "留下"
    expected = mode in {"rebuilt", "revised"}
    assert ("石桥" in view.landmarks) == ("阿何" in tracked["character_locations"]) == expected
    if expected:
        assert "unverified_sources" not in live.world_projection_state
    else:
        assert live.world_projection_state["unverified_sources"] == [
            {"event_id": "event-0", "revision": 1}
        ]


@pytest.mark.parametrize("revision", [True, "1", 0, -1, None])
def test_damaged_ledger_revision_cannot_restore_the_old_choice_after_reload(service, revision):
    state, day = history()
    prior = state.day_history[0]
    prior.update(choice_option_index=1, choice="过桥")
    entry = state.world_projection_state["applied_sources"][0]
    if revision is None:
        entry.pop("revision")
    else:
        entry["revision"] = revision
    tracked = load(service, state.to_dict(), day)
    assert not tracked["landmarks"] and not tracked["character_locations"]
    loaded = reload_state(service)
    normalized = loaded.to_dict()
    reloaded = PlayerState.from_dict(normalized)
    view = daily_extraction_state(reloaded, reloaded.day_history[1])
    assert view.day_history[0]["choice"] == "过桥"
    assert "石桥" not in view.landmarks
    assert normalized["world_projection_state"]["unverified_sources"] == [
        {"event_id": "event-0", "revision": 1}
    ]
    normalized["world_projection_state"]["applied_sources"] = [
        dict(entry, revision=1, option_index=1)
    ]
    rebuilt = PlayerState.from_dict(normalized)
    assert "unverified_sources" not in rebuilt.world_projection_state
    assert "石桥" in daily_extraction_state(rebuilt, rebuilt.day_history[1]).landmarks


def test_damaged_date_from_an_older_revision_does_not_displace_a_new_settlement(service):
    state, day = history()
    prior = state.day_history[0]
    prior["revision"] = prior["world_projection_identity"]["revision"] = 2
    state.world_projection_state["applied_sources"][0].update(day_index="0", option_index=1)
    tracked = load(service, state.to_dict(), day)
    assert "顾姨" not in tracked["character_locations"]
    assert tracked["character_locations"]["阿何"]["location"] == "老街"
    live = reload_state(service)
    assert "unverified_sources" not in live.world_projection_state
    assert "石桥" in daily_extraction_state(live, live.day_history[1]).landmarks


@pytest.mark.parametrize("legacy_first", [True, False])
@pytest.mark.parametrize("verified", [True, False])
def test_migrated_round_cannot_displace_or_borrow_a_verified_native_receipt(
    service, legacy_first, verified
):
    state, day = history()
    migrated = migrate_legacy_state(
        {"round_history": [dict(week=0, round=0, event_description="旧事", choice="问路")]}
    )
    legacy = migrated["day_history"][0]
    start = migrated["timeline"]["start_date"]
    state.timeline = build_daily_timeline(start_date=start, day_index=3)
    native = state.day_history[0]
    native.update(story_date=start, choice_result={"next_timeline": migrated["timeline"]})
    if not verified:
        state.world_projection_state = {}
        native["world_projection_identity"]["revision"] = 2
    # A stray patch on the weekly row must not inherit the native day's proof.
    legacy["postprocessing"] = deepcopy(state.day_history[2]["postprocessing"])
    state.day_history.insert(0 if legacy_first else 1, legacy)
    data = state.to_dict()
    tracked = load(service, data, day)
    if verified:
        assert tracked["character_locations"]["顾姨"]["location"] == "旧宅"
        assert tracked["character_locations"]["阿何"]["location"] == "老街"
    else:
        assert not tracked["character_locations"]
    expected = {"石桥"} if verified else set()
    assert set(tracked["landmarks"]) == expected
    live = reload_state(service)
    before = live.to_dict()
    view = daily_extraction_state(live, live.day_history[2])
    assert set(view.landmarks) == expected
    assert live.to_dict() == before


def test_migrated_round_cannot_cancel_later_native_location_protection(service):
    state, day = history()
    project(state, day, {})
    project(state, state.day_history[2], {})
    migrated = migrate_legacy_state(
        {"round_history": [dict(week=0, round=1, event_description="旧事", choice="问路")]}
    )
    state.timeline = migrated["timeline"]
    state.day_history.append(migrated["day_history"][0])
    save(service, state.to_dict())
    live = reload_state(service)
    patch = {
        "location_updates": [{"action": "confirm", "character": "阿何", "location": "旧站"}]
    }
    apply_daily_enrichment(live, live.day_history[1], {}, patch, {})
    assert live.world_model_data["character_locations"]["阿何"]["location"] == "北港"


@pytest.mark.parametrize(
    "case",
    [
        "foreign",
        "withdrawn",
        "future",
        "pending",
        "failed_unapplied",
        "mismatch",
        "bad_date",
        "complete",
        "failed_applied",
        "closed",
    ],
)
def test_only_later_applied_updates_on_this_branch_can_supersede_a_location(service, case):
    state, day = history()
    day.pop("postprocessing")
    day["postprocessing_status"] = "pending"
    later = state.day_history[2]
    location = {"action": "confirm", "character": "本日新人", "location": "后日地点"}
    later["postprocessing"]["world"]["location_updates"] = [location]
    if case in {"foreign", "closed"}:
        later["save_branch"] = "other"
    elif case == "withdrawn":
        later["status"] = "superseded"
    elif case == "future":
        later["day_index"] = 5
    elif case == "pending":
        later["postprocessing_status"] = "pending"
    elif case.startswith("failed"):
        later["postprocessing_status"] = "failed"
        if case == "failed_unapplied":
            later["postprocessing"].pop("entities_materialized")
    elif case == "mismatch":
        later["world_projection_identity"] = {"source_hash": "old"}
    elif case == "bad_date":
        later["story_date"] = "2026-02-20"
    set_feature("daily_enrichment_history", case != "closed")
    save(service, state.to_dict())
    loaded = reload_state(service)
    loaded.world_model_data["character_locations"]["本日新人"] = {"location": "后日地点"}
    patch = {"location_updates": [{**location, "location": "有效地点"}]}
    apply_daily_enrichment(loaded, loaded.day_history[1], {}, patch, {})
    kept = case in {"complete", "failed_applied", "closed"}
    actual = loaded.world_model_data["character_locations"]["本日新人"]["location"]
    assert actual == ("后日地点" if kept else "有效地点")
    assert loaded.day_history[1]["postprocessing"]["world"] == patch


@pytest.mark.parametrize("case", ["stale", "derived_drift", "valid", "undated", "closed"])
def test_display_event_without_day_index_requires_consistent_calendar(service, case):
    state, _ = history()
    state.day_history.pop(1)
    event_date = {"undated": "", "valid": "2026-02-04"}.get(case, "2026-02-02")
    current = GameEvent(
        event_id="previous-event",
        story_date=event_date,
        event_description="旧事回看",
        options=[EventOption(text=text, effects={}) for text in ("留下", "过桥")],
    )
    state.current_event_data = current.model_dump()
    data = state.to_dict()
    assert "day_index" not in data["current_event_data"]
    if case == "derived_drift":
        data["timeline"]["current_date"] = event_date
    set_feature("daily_enrichment_history", case != "closed")
    source, error = service._validated_canonical_source(claim(service, data, current))
    if case in {"stale", "derived_drift"}:
        assert source is None and error == "source_superseded"
    else:
        assert (
            error is None
            and source["tracked_state"]["character_locations"]["阿何"]["location"] == "北港"
        )


def test_dated_historical_event_cannot_claim_a_different_calendar_day(service):
    state, day = history()
    day["story_date"] = "2026-02-20"
    source, error = service._validated_canonical_source(claim(service, state.to_dict(), day))
    assert source is None and error == "source_superseded"


@pytest.mark.parametrize(
    "bad", ["future", "foreign", "superseded", "wrong_day", "foreign_copy", "withdrawn_copy"]
)
def test_active_display_uses_only_the_committed_history_on_its_branch(service, bad):
    state, _ = history()
    index = 1 if bad == "future" else 3
    state.timeline = build_daily_timeline(start_date="2026-02-01", day_index=index)
    shown = event(index, "阿何来访。")
    shown.update(event_id="active", story_date=state.timeline["current_date"])
    shown.pop("day_index")
    state.current_event_data = shown
    if bad == "future":
        state.day_history.pop(1)
    elif bad == "foreign":
        state.day_history[-1]["save_branch"] = "other"
    elif bad == "superseded":
        state.day_history[-1]["status"] = "superseded"
    elif bad == "wrong_day":
        state.day_history[-1]["story_date"] = "2026-02-20"
    else:
        mirror = dict(shown, day_index=index)
        if bad == "foreign_copy":
            mirror["save_branch"] = "other"
        else:
            mirror["status"] = "retracted"
        state.day_history.append(mirror)
    tracked = load(service, state.to_dict(), shown)
    assert tracked["character_locations"]["顾姨"]["location"] == "旧宅"
    if not bad.endswith("_copy"):
        assert tracked["character_locations"]["阿何"]["location"] == "老街"
        assert "小丁" not in tracked["character_locations"] and "西塔" not in tracked["landmarks"]


@pytest.mark.parametrize("enabled", [False, True])
def test_closed_thread_from_a_changed_choice_cannot_reappear_on_retry(service, enabled):
    state, _ = history()
    prior, target, later = state.day_history
    update = {"action": "new", "description": "旧承诺"}
    apply_daily_enrichment(state, prior, {"storyline_updates": [update]}, {}, {})
    sid = state.pending_storylines[0]["storyline_id"]
    resolved = {**update, "action": "resolved", "storyline_id": sid}
    apply_daily_enrichment(state, later, {"storyline_updates": [resolved]}, {}, {})
    prior.update(choice="过桥", choice_option_index=1)
    target.pop("postprocessing")
    target["postprocessing_status"] = "pending"
    set_feature("daily_enrichment_history", enabled)
    save(service, state.to_dict())
    loaded = reload_state(service)
    assert not loaded.pending_storylines
    assert not daily_extraction_state(loaded, loaded.day_history[1]).pending_storylines


@pytest.mark.parametrize("mode", ["retracted", "aliases", "both"])
def test_delayed_recognition_reuses_ordered_legacy_originals_without_changing_history(
    service, mode
):
    weekly = [
        dict(week=0, round=0, event_description="已撤回", status="retracted", choice="作废动作"),
        dict(week=0, round=0, story_text="青瓷杯", choice_text="交还给店主"),
    ]
    if mode == "aliases":
        weekly.pop(0)
    if mode == "retracted":
        weekly[1] = dict(week=0, round=0, event_description="青瓷杯", choice="交还给店主")
    state = PlayerState.from_dict(migrate_legacy_state({"round_history": weekly}))
    state.timeline = build_daily_timeline(start_date=state.timeline["start_date"], day_index=3)
    state.day_history.extend([event(1, "等人"), event(2, "次日来客")])
    save(service, state.to_dict())
    loaded = reload_state(service)
    before = loaded.to_dict()
    view = daily_extraction_state(loaded, loaded.day_history[-2])
    assert loaded.to_dict() == before
    actual = build_entity_recognition_history(view)
    assert [(day["event_description"], day["choice"]) for day in actual] == [
        ("青瓷杯", "交还给店主"),
        ("等人", "留下"),
    ]


@pytest.mark.parametrize("bad", ["bool_revision", "missing_event", "bool_origin"])
def test_invalid_projection_identity_never_proves_a_past_location(service, bad):
    state, day = history()
    data = state.to_dict()
    early = data["day_history"][0]
    layer = data["world_projection_state"]
    origin = layer["world"]["location_updates"][0]["source"]
    if bad == "bool_origin":
        origin["revision"] = True
    else:
        for record in (
            early,
            early["world_projection_identity"],
            layer["applied_sources"][0],
            origin,
        ):
            if bad == "bool_revision":
                record["revision"] = True
            else:
                record["event_id"] = ""
    tracked = load(service, data, day)
    assert "顾姨" not in tracked["character_locations"]


def test_rewound_current_does_not_trust_a_projection_ahead_of_history(service):
    state, day = history()
    project(state, day, {})
    project(
        state,
        state.day_history[2],
        {
            "location_updates": [{"action": "move", "character": "顾姨", "to": "新宅"}],
        },
    )
    state.day_history = state.day_history[:1]
    state.timeline = build_daily_timeline(start_date="2026-02-01", day_index=1)
    shown = event(1, "回到桥边。")
    shown.update(event_id="active", story_date="2026-02-02")
    state.current_event_data = shown
    tracked = load(service, state.to_dict(), shown)
    assert "新宅" not in str(tracked) and "小丁" not in tracked["character_locations"]
    assert tracked["character_locations"]["阿何"]["location"] == "老街"


@pytest.mark.parametrize("displayed", [True, False])
@pytest.mark.parametrize(
    "evidence",
    ["missing", "partial", "ledger", "applied", "projected", "source", "wrong_revision", "opaque"],
)
def test_rewind_checks_each_source_of_projection_progress(service, displayed, evidence):
    state, day = history()
    project(state, day, {})
    project(
        state,
        state.day_history[2],
        {"location_updates": [{"action": "move", "character": "顾姨", "to": "新宅"}]},
    )
    # A restored save may have truncated its receipts without rolling back
    # the derived collections, the projection cursor or individual records.
    cursor = 1 if displayed else 2
    state.day_history = state.day_history[:cursor]
    state.timeline = build_daily_timeline(start_date="2026-02-01", day_index=cursor)
    if displayed:
        day = dict(day, story_date=state.timeline["current_date"])
        state.current_event_data = day
    else:
        day.pop("postprocessing")
        day["postprocessing_status"] = "pending"
    layer = state.world_projection_state
    if evidence == "missing":
        del layer["applied_sources"]
    elif evidence != "ledger":
        layer["applied_sources"] = layer["applied_sources"][:1]
    if evidence not in {"missing", "partial"}:
        for kind in ("applied", "projected"):
            if evidence != kind:
                layer[f"{kind}_through_day_index"] = 0
        if evidence in {"ledger", "applied", "projected"}:
            layer["world"] = {}
        elif evidence == "wrong_revision":
            layer["world"]["location_updates"][0]["source"].update(
                day_index=0, event_id="event-0", revision=2
            )
        elif evidence == "opaque":
            layer["world"]["location_updates"][0].pop("source")
    data = PlayerState.from_dict(state.to_dict()).to_dict()
    assert "西塔" in data["landmarks"]
    if displayed:
        tracked = load(service, data, day)
        assert tracked["character_locations"]["阿何"]["location"] == "老街"
        assert "新宅" not in str(tracked)
        landmarks = tracked["landmarks"]
    else:
        save(service, data)
        live = reload_state(service)
        landmarks = daily_extraction_state(live, live.day_history[1]).landmarks
        assert live.to_dict() == data
    assert "石桥" in landmarks and "西塔" not in landmarks
    with service.session_factory() as session:
        assert session.query(GameState).one().state_json == data


@pytest.mark.parametrize("applied", [False, True])
def test_first_settlement_does_not_lose_initial_facts_when_projection_catches_up(service, applied):
    first = event(0, "老店开门。")
    state = PlayerState(
        timeline_version=2,
        timeline=build_daily_timeline(start_date="2026-02-01", day_index=1),
        day_history=[first],
        established_facts=[{"subject": "旧铺", "fact": "沿河而建"}],
    )
    if applied:
        project(
            state,
            state.day_history[0],
            {"location_updates": [{"action": "confirm", "character": "掌柜", "location": "柜台"}]},
        )
    save(service, state.to_dict())
    live = reload_state(service)
    view = daily_extraction_state(live, live.day_history[0])
    assert view.established_facts == state.established_facts
