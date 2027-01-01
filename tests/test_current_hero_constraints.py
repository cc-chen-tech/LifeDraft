"""A played chapter retains its original hero. New prompts use one current hero."""

from copy import deepcopy

import pytest

from src.ai.story_generator import StoryGenerator
from src.game.state import PlayerState
from src.game.world_model import WorldModel
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_generation_prompt_http_contracts import _NAMES, _PROSE, _event
from tests.test_narrative_envelopes import loopback
from tests.test_origin_identity_refresh import _source
from tests.test_regeneration_receipts import provider  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings", "provider")]


def _played(language, daily):
    raw, _ = _source(language)
    old = _NAMES[language]
    new = "易雪" if language == "zh" else "Josie"
    raw["player_name"] = new
    raw["character_settings"]["name"] = new
    raw["story_history"] = [{"event_description": old + " walked home."}]
    if daily:
        raw["timeline"]["day_index"] = 1
    else:
        raw["timeline"] = {}
        raw["timeline_version"] = 1
        raw["current_round"] = 1
    return raw, old, new


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("daily", [True, False])
def test_played_rename_emits_only_the_active_hero_and_keeps_the_previous_ledger(language, daily):
    from src.game.game_loop import GameLoop

    raw, old, new = _played(language, daily)
    story = (" " if language == "en" else "").join([_PROSE[language].replace(old, new)] * 20)
    with loopback(story, _event(language), quality="fast") as (gen, calls):
        loop = GameLoop(language=language, ai_generator=gen, quality_level="fast")
        try:
            state = loop.load_game(deepcopy(raw), resume_workers=False)
            state.pending_character_introductions = [{}, {}, {}]
            before = deepcopy(state.continuity_ledger)
            assert old in before["immutable_identities"]
            chunks = []
            event = loop.generate_round_event(stream_callback=chunks.append)
            assert chunks == [event.event_description] == [story] and len(calls) == 2
            prompt = "\n".join(message["content"] for message in calls[0]["messages"])
            heroes = [row for row in prompt.splitlines() if row.startswith("- ") and "主角" in row]
            assert len(heroes) == 1 and new in heroes[0]
            assert state.continuity_ledger == before
        finally:
            loop.shutdown()


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("path", ["state", "daily", "weekly"])
@pytest.mark.parametrize("shared", [True, False])
def test_an_old_name_can_still_refer_to_a_declared_companion(language, path, shared):
    raw, old, new = _played(language, path == "daily")
    if shared:
        raw["character_settings"]["relationships"]["key_people"].append(
            {"name": old, "role": "画家", "relationship": "同事"}
        )
    source = PlayerState.from_dict(raw) if path == "state" else raw
    before = deepcopy(source)
    model = (WorldModel.from_player_state(source) if path == "state"
             else StoryGenerator._build_world_model_from_state_dict(source))
    people = model.continuity_ledger.immutable_identities
    assert [n for n, record in people.items() if "主角" in record["relationships"]] == [new]
    assert {"林荷", "唐珂"} <= people.keys()
    # A legacy row can also contain an independent person's job. Losing
    # that evidence is unsafe even when the current profile omits them.
    assert "装帧师" in people[old]["roles"]
    assert ("画家" in people[old]["roles"]) == shared
    assert "主角" not in people[old]["relationships"]
    assert people[new]["age_baseline"] == 28
    assert source == before


@pytest.mark.parametrize("mode", ["source", "label", "mismatch", "other", "unknown", "session", "empty", "no_hint"])
def test_uncertain_identity_evidence_does_not_discard_a_known_record(mode):
    raw, old, _ = _played("zh", False)
    row = raw["continuity_ledger"]["immutable_identities"][old]
    if mode == "source":
        row.pop("source")
    if mode == "label":
        row["relationships"] = "前主角"
    if mode == "mismatch":
        row["canonical_name"] = "周佑"
    if mode == "other":
        row["source"] = {"kind": "character_settings", "path": "character_settings.family.family_members"}
    if mode == "unknown":
        row["relationships"] = ["前主角"]
    if mode in ("empty", "session", "no_hint"):
        raw["player_name"] = "heartbeat-748" if mode == "session" else ""
        raw["character_settings"].pop("name")
    ledger = (StoryGenerator._build_world_model_from_state_dict(raw) if mode == "no_hint"
              else WorldModel.from_player_state(PlayerState.from_dict(raw))).continuity_ledger
    assert old in ledger.immutable_identities
    if mode == "no_hint":
        for label in (old, "主角"):
            issues = ledger.validate_story(
                f"{label}今年三十五岁。", date_info={"age": 28}, week=0, round_number=1,
            ).issues
            assert ("age_mismatch", label) in [(issue.code, issue.subject) for issue in issues]


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("path", ["direct", "dict"])
@pytest.mark.parametrize("retained", [True, False])
def test_a_former_name_shared_with_a_deceased_relative_keeps_their_history(daily, path, retained):
    from src.game.continuity_ledger import ContinuityLedger

    raw, old, new = _played("zh", daily)
    sister = {"name": old, "role": "医生", "relationship": "姐姐"}
    people = raw["character_settings"]["relationships"]["key_people"]
    people.append({**sister, "description": "姐姐早已去世"})
    raw["continuity_ledger"] = ContinuityLedger.from_state({**raw, "player_name": old}).to_dict()
    if retained:
        people[-1] = sister
    else:
        people.pop()
    state = PlayerState.from_dict(raw)
    before = deepcopy(state.continuity_ledger)
    assert before["immutable_identities"][old]["life_status"] == "deceased"
    model = (WorldModel.from_player_state(state) if path == "direct"
             else StoryGenerator._build_world_model_from_state_dict(raw))
    ledger = model.continuity_ledger
    issues = ledger.validate_story(
        f"{new}放下书。今天，姐姐{old}走进会议室。", date_info=state.get_game_date_info(),
        week=0, round_number=1,
    ).issues
    assert ("deceased_active", old) in [(issue.code, issue.subject) for issue in issues]
    person = ledger.immutable_identities[old]
    assert person["relationships"] == ["姐姐"] and "医生" in person["roles"]
    assert person["age_baseline"] is None
    assert state.continuity_ledger == before == raw["continuity_ledger"]


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("mode", ["identity", "session", "setting", "label", "marker"])
def test_a_display_name_cannot_displace_an_authoritative_age_record(daily, mode):
    raw, old, new = _played("zh", daily)
    raw.pop("player_name")
    settings = raw["character_settings"]
    settings.pop("name")
    if mode == "identity":
        raw["player_name"] = old
        settings["identity"] = {"name": new}
    elif mode == "setting":
        settings["name"] = new
    elif mode == "session":
        raw["player_name"] = "heartbeat-731"
        settings["name"] = new
    elif mode == "label":
        raw["name"] = "存档甲"
    else:
        settings["description"] = f"{new}（玩家角色）来自书店。"
    before = deepcopy(raw)
    model = StoryGenerator._build_world_model_from_state_dict(raw)
    issues = model.continuity_ledger.validate_story(
        f"{old}今年三十五岁。", date_info={"age": 28}, week=0, round_number=1,
    ).issues
    assert ("age_mismatch", old) in [(issue.code, issue.subject) for issue in issues]
    assert raw == before


@pytest.mark.parametrize("language", ["zh", "en"])
@pytest.mark.parametrize("person", ["林荷", "唐珂"])
@pytest.mark.parametrize("daily", [True, False])
def test_switching_back_does_not_make_a_relative_or_companion_a_second_protagonist(language, person, daily):
    from src.game.continuity_ledger import ContinuityLedger

    raw, original, _ = _played(language, daily)
    previous = deepcopy(raw["continuity_ledger"]["immutable_identities"][person])
    raw["player_name"] = raw["character_settings"]["name"] = person
    ledger = ContinuityLedger.from_state(raw)
    ledger.persist(raw)
    assert "主角" in raw["continuity_ledger"]["immutable_identities"][person]["relationships"]
    raw["player_name"] = raw["character_settings"]["name"] = original
    before = deepcopy(raw)
    world = StoryGenerator._build_world_model_from_state_dict(raw)
    records = world.continuity_ledger.immutable_identities
    assert [n for n, row in records.items() if "主角" in row["relationships"]] == [original]
    assert records[person]["relationships"] == previous["relationships"]
    assert records[person]["source"] == previous["source"]
    assert set(previous["roles"]) <= set(records[person]["roles"])
    assert raw == before


@pytest.mark.parametrize("projection", [False, True])
@pytest.mark.parametrize("missing", [False, True])
def test_cold_profile_fallback_does_not_erase_the_hero_named_in_the_prompt(monkeypatch, projection, missing):
    from src.database.state_repository import with_saved_profile
    from src.game.continuity_ledger import ContinuityLedger
    from src.game.world_constraint_freshness import build_validation_world_model

    monkeypatch.setenv("ENABLE_DAILY_WORLD_PROJECTION_V1", str(projection))
    raw, old, new = _played("zh", True)
    raw["character_settings"]["identity"] = {"name": new}
    raw["continuity_ledger"] = ContinuityLedger.from_state(raw).to_dict()
    if missing:
        raw.pop("player_name")
    else:
        raw["player_name"] = ""
    restored = with_saved_profile(raw, {"player_name": old})
    assert restored["player_name"] == old
    state = PlayerState.from_dict(restored)
    for world in (
        build_validation_world_model(state).world_model,
        StoryGenerator._build_world_model_from_state_dict(restored),
    ):
        issues = world.continuity_ledger.validate_story(
            f"{new}今年三十五岁。", date_info={"age": 28}, week=0, round_number=1,
        ).issues
        assert ("age_mismatch", new) in [(issue.code, issue.subject) for issue in issues]


@pytest.mark.parametrize("path", ["object", "dict"])
def test_a_saved_job_survives_even_when_it_was_the_only_fact_shared_with_the_old_name(path):
    from src.game.continuity_ledger import ContinuityLedger

    raw, old, _ = _played("zh", True)
    people = raw["character_settings"]["relationships"]["key_people"]
    person = {"name": old, "role": "装帧师"}
    people.append(person)
    raw["continuity_ledger"] = ContinuityLedger.from_state({**raw, "player_name": old}).to_dict()
    people.pop()
    raw["characters"] = {old: person}
    before = deepcopy(raw)
    model = (WorldModel.from_player_state(PlayerState.from_dict(raw)) if path == "object"
             else StoryGenerator._build_world_model_from_state_dict(raw))
    issues = model.continuity_ledger.validate_story(
        f"易雪坐在会场前排。{old}作为浦东公立小学副校长主持全校大会。",
        date_info={"age": 28}, week=0, round_number=1,
    ).issues
    assert ("identity_role_conflict", old) in [(issue.code, issue.subject) for issue in issues]
    assert raw == before


@pytest.mark.parametrize("broken", [1, True])
@pytest.mark.parametrize("projection", [False, True])
def test_unreadable_old_job_cannot_bypass_the_current_age_check(broken, projection, monkeypatch):
    from src.ai.story_exceptions import StoryGenerationFailure
    from src.game.game_loop import GameLoop

    monkeypatch.setenv("ENABLE_DAILY_WORLD_PROJECTION_V1", str(projection))
    raw, old, new = _played("zh", True)
    raw["continuity_ledger"]["immutable_identities"][old]["roles"] = broken
    invalid = f"{new}今年三十五岁。她放下了手里的书。窗外飘起了细雨。"
    with loopback(invalid, _event("zh"), quality="fast") as (gen, _):
        loop = GameLoop(language="zh", ai_generator=gen, quality_level="fast")
        try:
            state = loop.load_game(raw, resume_workers=False)
            state.pending_character_introductions = [{}, {}, {}]
            chunks = []
            try:
                event = loop.generate_round_event(stream_callback=chunks.append)
            except StoryGenerationFailure:
                assert not chunks
            else:
                assert invalid not in event.event_description and invalid not in "".join(chunks)
        finally:
            loop.shutdown()
