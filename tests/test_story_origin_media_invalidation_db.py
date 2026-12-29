"""Origin rebase persistence invalidates every origin-scoped media record."""

import pytest

from src.database.models import Game, GameState, Image, PortraitImageGenerationJob, User
from src.database.state_repository import StateRepository
from src.game.state import PlayerState
from src.game.story_origin import StoryOriginLocked, StoryOriginRevisionConflict

pytestmark = [pytest.mark.integration]


def _legacy_origin_state():
    return {
        "age": 20,
        "week": 0,
        "character_settings": {
            "story_origin": {
                "revision": 1,
                "start_date": "0960-01-01",
                "starting_age": 20,
                "era_description": "北宋初年的州城",
                "life_stage_description": "初入成年的人生阶段",
                "world_context": "驿路与坊市连接地方社会",
            }
        },
    }


def test_origin_snapshot_and_media_invalidation_commit_together(db_session):
    user = User(private_id="ORIGIN-MEDIA", public_id="ORGMED01")
    db_session.add(user)
    db_session.commit()
    game = Game(
        user_id=user.user_id,
        narrative_style_id="auto-old",
        initial_state=_legacy_origin_state(),
    )
    db_session.add(game)
    db_session.commit()
    image = Image(
        game_id=game.game_id,
        image_type="character",
        entity_name="阿衡",
        entity_key="player_main",
        prompt_text="旧提示词",
        storage_path="old.png",
        is_active=True,
    )
    job = PortraitImageGenerationJob(
        game_id=game.game_id,
        user_id=user.user_id,
        entity_key="player_main",
        request_json={"game_id": game.game_id, "origin_revision": 1},
        status="running",
    )
    db_session.add_all([image, job])
    db_session.commit()
    state = PlayerState.from_dict(
        {
            "age": 28,
            "week": 0,
            "timeline_version": 2,
            "timeline": {"version": 2, "start_date": "2026-08-13", "day_index": 0},
            "character_settings": {
                "story_origin": {
                    "revision": 2,
                    "start_date": "2026-08-13",
                    "starting_age": 28,
                    "era_description": "现代都市",
                    "life_stage_description": "职业探索期",
                    "world_context": "AI行业快速变化",
                }
            },
        }
    )

    StateRepository.save_story_origin_progress_in_session(
        db_session, int(game.game_id), int(user.user_id), state
    )
    db_session.expire_all()

    assert db_session.get(Image, image.image_id).is_active is False
    invalidated_job = db_session.get(PortraitImageGenerationJob, job.job_id)
    assert invalidated_job.status == "failed"
    assert invalidated_job.error_code == "story_origin_superseded"
    assert db_session.get(Game, game.game_id).narrative_style_id is None


def test_origin_commit_rechecks_expected_revision_before_any_write(db_session):
    user = User(private_id="ORIGIN-CAS", public_id="ORGCAS01")
    db_session.add(user)
    db_session.commit()
    game = Game(user_id=user.user_id, initial_state=_legacy_origin_state())
    db_session.add(game)
    db_session.commit()
    image = Image(
        game_id=game.game_id,
        image_type="character",
        entity_name="阿衡",
        entity_key="player_main",
        prompt_text="仍然有效的提示词",
        storage_path="still-valid.png",
        is_active=True,
    )
    db_session.add(image)
    db_session.commit()
    candidate = PlayerState.from_dict(
        {
            **_legacy_origin_state(),
            "age": 28,
            "character_settings": {
                "story_origin": {
                    "revision": 2,
                    "start_date": "2026-08-13",
                    "starting_age": 28,
                    "era_description": "2020年代中期的现代都市",
                    "life_stage_description": "职业发展逐渐进入稳定探索期",
                    "world_context": "AI工具与数字内容行业快速变化",
                }
            },
        }
    )

    with pytest.raises(StoryOriginRevisionConflict):
        StateRepository.save_story_origin_progress_in_session(
            db_session,
            int(game.game_id),
            int(user.user_id),
            candidate,
            expected_revision=0,
        )

    db_session.rollback()
    db_session.expire_all()
    assert db_session.query(GameState).filter_by(game_id=game.game_id).count() == 0
    assert db_session.get(Image, image.image_id).is_active is True


def test_origin_commit_rechecks_played_lock_after_candidate_generation(db_session):
    user = User(private_id="ORIGIN-LOCK", public_id="ORGLOCK1")
    db_session.add(user)
    db_session.commit()
    game = Game(user_id=user.user_id, initial_state=_legacy_origin_state())
    db_session.add(game)
    db_session.commit()

    played_state = {
        **_legacy_origin_state(),
        "current_event_data": {"event_id": "day:0", "revision": 1},
    }
    db_session.add(
        GameState(
            game_id=game.game_id,
            week=0,
            age=20,
            state_json=played_state,
        )
    )
    db_session.commit()
    candidate = PlayerState.from_dict(
        {
            **_legacy_origin_state(),
            "age": 28,
            "character_settings": {
                "story_origin": {
                    "revision": 2,
                    "start_date": "2026-08-13",
                    "starting_age": 28,
                    "era_description": "2020年代中期的现代都市",
                    "life_stage_description": "职业发展逐渐进入稳定探索期",
                    "world_context": "AI工具与数字内容行业快速变化",
                }
            },
        }
    )

    with pytest.raises(StoryOriginLocked):
        StateRepository.save_story_origin_progress_in_session(
            db_session,
            int(game.game_id),
            int(user.user_id),
            candidate,
            expected_revision=1,
        )

    db_session.rollback()
    assert db_session.query(GameState).filter_by(game_id=game.game_id).count() == 1


@pytest.mark.parametrize("change", ["year", "era", "age", "stale"])
def test_origin_retires_only_superseded_collection_art(db_session, change):
    from src.game.story_origin import rebase_draft_story_origin

    user = User(private_id="ERA-ART", public_id="ERAPIC01")
    db_session.add(user)
    db_session.flush()
    source = _legacy_origin_state()
    source.update(
        characters={"旧桥": {"name": "旧桥"}},
        items={"旧桥": {"name": "旧桥"}},
        landmarks={"旧桥": {"name": "旧桥"}},
    )
    current = source["character_settings"]["story_origin"]
    game = Game(user_id=user.user_id, initial_state=source)
    peer = Game(user_id=user.user_id, initial_state=source)
    db_session.add_all([game, peer])
    db_session.flush()

    def add(kind, key, owner=game, name="旧桥"):
        image = Image(
            game_id=owner.game_id, image_type=kind, entity_name=name, entity_key=key,
            prompt_text="old origin", storage_path=f"images/{kind}/{key}.png", is_active=True,
        )
        db_session.add(image)
        return image

    cards = [
        add("character", "npc_旧桥"), add("item", "item_旧桥"),
        add("location", "landmark_旧桥"), add("landmark", None),
    ]
    independent = [
        add("location", "location_旧桥"), add("location", None), add("round_scene", None),
        add("item", "item_旧桥", peer), add("character", "player_main", peer),
        add("item", "item_画稿", name="画稿"),
        add("character", "character_画稿", name="画稿"),
        add("character", "gallery_special", name="画稿"),
    ]
    main = add("character", "player_main")
    db_session.commit()
    candidate = dict(current, starting_age=25)
    if change == "era":
        candidate["era_description"] = "架空世界的港口"
    elif change != "age":
        candidate.update(start_date="0961-08-13")
    state = PlayerState.from_dict(rebase_draft_story_origin(source, candidate, expected_revision=1))
    save = StateRepository.save_story_origin_progress_in_session
    if change == "stale":
        with pytest.raises(StoryOriginRevisionConflict):
            save(db_session, game.game_id, user.user_id, state, expected_revision=2)
        db_session.rollback()
    else:
        save(db_session, game.game_id, user.user_id, state, expected_revision=1)
    db_session.expire_all()
    assert db_session.query(Image).count() == len(cards + independent) + 1
    assert all(row.is_active for row in independent)
    assert main.is_active is (change == "stale")
    assert all(row.is_active is (change in ("age", "stale")) for row in cards)


@pytest.mark.parametrize("old_era", [{"year": 960, "era_description": "北宋初年的州城"}, {"year": 2026}])
def test_upgrading_a_legacy_year_does_not_supersede_art(db_session, old_era):
    from src.game.story_origin import normalize_legacy_story_origin, rebase_draft_story_origin

    user = User(private_id="ERA-LEGACY", public_id="ERALEG01")
    db_session.add(user)
    db_session.flush()
    old = {"era": old_era}
    source = {"age": 20, "week": 0, "character_settings": old, "items": {"木盒": {"name": "木盒"}}}
    game = Game(user_id=user.user_id, initial_state=source)
    db_session.add(game)
    db_session.flush()
    image = Image(
        game_id=game.game_id, image_type="item", entity_name="木盒", entity_key="item_木盒",
        prompt_text="old", storage_path="item.png", is_active=True,
    )
    db_session.add(image)
    db_session.commit()
    origin, _ = normalize_legacy_story_origin(old)
    state = PlayerState.from_dict(
        rebase_draft_story_origin(source, dict(origin, starting_age=25), expected_revision=1)
    )
    StateRepository.save_story_origin_progress_in_session(
        db_session, game.game_id, user.user_id, state, expected_revision=1
    )
    db_session.expire_all()
    assert image.is_active


@pytest.mark.parametrize("saved_name", ["梁川", None, ""])
def test_origin_uses_persisted_player_identity_before_retiring_named_art(db_session, saved_name):
    from src.game.story_origin import rebase_draft_story_origin

    user = User(private_id="ORIGIN-NAMES", public_id="ERANAME1")
    db_session.add(user)
    db_session.flush()
    initial = dict(_legacy_origin_state(), player_name="梁川")
    game = Game(user_id=user.user_id, initial_state=initial)
    db_session.add(game)
    db_session.flush()
    current = dict(_legacy_origin_state(), player_name=saved_name)
    current["character_settings"]["player_name"] = "阿兰"
    db_session.add(GameState(game_id=game.game_id, week=0, age=20, state_json=current))

    def art(name, key):
        image = Image(
            game_id=game.game_id, image_type="character", entity_name=name,
            entity_key=key, prompt_text="portrait", storage_path=f"{key}.png", is_active=True,
        )
        db_session.add(image)
        return image

    old_portrait = art("梁川", None)
    same_name = art("梁川", "npc_梁川")
    alias = art("阿兰", "npc_阿兰")
    db_session.commit()
    origin = dict(initial["character_settings"]["story_origin"], start_date="0961-01-01")
    new = PlayerState.from_dict(rebase_draft_story_origin(initial, origin, expected_revision=1))
    StateRepository.save_story_origin_progress_in_session(
        db_session, game.game_id, user.user_id, new, expected_revision=1
    )
    db_session.expire_all()
    assert not old_portrait.is_active
    assert same_name.is_active and alias.is_active
