"""Legacy duplicate version numbers must not let a click settle another story."""

import pytest

from config.prompts.story_prompts import get_custom_choice_user_prompt
from src.api.session_store import session_store
from src.database.collection_snapshot import new_game_state
from src.database.models import SessionLocal
from src.database.singletons import get_game_db
from src.game.story_edit import story_source_digest
from tests.story_commit_fixture import isolated_story_settings  # noqa: F401
from tests.story_snapshot_fixture import client, snapshots
from tests.story_snapshot_fixture import db_engine  # noqa: F401
from tests.test_regeneration_receipts import game_session, provider as receipt_provider
from tests.test_story_action_branch import BRANCH, CUSTOM_REPLY, REGULAR, action, rewind
from tests.story_commit_fixture import ORIGINAL
from tests.test_weekly_choice_authority import CUSTOM, EFFECTS


pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]
SOURCE = "X-Story-Source-SHA256"
provider = receipt_provider


def _custom(request):
    if request["messages"][-1]["content"] == get_custom_choice_user_prompt(ORIGINAL + "天色转暗。", CUSTOM):
        return EFFECTS
    return CUSTOM_REPLY(request)


MODES = [(False, "choice", REGULAR), (False, "custom-choice", _custom), (True, "choice", REGULAR)]


def _legacy_copy(game, state):
    with SessionLocal.begin() as db:
        db.add(new_game_state(
            db, game_id=game, week=state.week, age=state.age, state_json=state.to_dict(),
        ))


def _rejected(response, stream):
    if stream:
        assert response.status_code == 409 or "event: error" in response.text
        assert "event: complete" not in response.text and "event: story" not in response.text
    else:
        assert response.status_code == 409


@pytest.mark.parametrize("daily,route,provider", MODES, indirect=["provider"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("change", ["order", "effects", "body", "shorter"])
async def test_identical_number_does_not_identify_another_choice(
    daily, route, provider, stream, change,
):
    requests, _, _ = provider
    with game_session(daily, revision=1) as (game, user, reload_session):
        loop = session_store.get(game, user).game_loop
        original = story_source_digest(loop.current_event)
        candidate = loop.player_state.model_copy(deep=True)
        menu = candidate.current_event_data
        if change == "order":
            menu["options"].reverse()
        elif change == "effects":
            menu["options"][0]["effects"] = {"mood": -3}
        elif change == "shorter":
            menu["options"].pop(0)
        else:
            menu["event_description"] += "天色转暗。"
        _legacy_copy(game, candidate)
        # A later unrelated checkpoint can repeat the damaged head.
        assert get_game_db().save_game_progress(game, candidate)
        current = reload_session().game_loop.current_event
        exact = story_source_digest(current)
        assert original != exact
        url = f"/api/games/{game}/{route}" + ("" if stream else "-sync")
        payload = dict(action(route), revision=1)
        plain = {k: v for k, v in payload.items() if k not in ("event_id", "revision")}
        prior = snapshots(game)
        async with client(user) as api:
            for body, headers in [(payload, {SOURCE: original}), (payload, {}), (plain, {})]:
                response = await api.post(url, json=body, headers=headers)
                _rejected(response, stream)
                assert not requests and snapshots(game) == prior
            result = await api.post(url, json=payload, headers={SOURCE: exact})
            assert result.status_code == 200
            if stream:
                assert "event: complete" in result.text
            session_store.get(game, user).game_loop._daily_postprocessor.shutdown(wait=True)
            after, count = snapshots(game), len(requests)
            record = after[-1]["day_history" if daily else "round_history"][-1]
            assert record["choice"] == payload.get("custom_text", current.options[0].text)
            assert record["event_description"] == current.event_description
            assert record["choice_source_digest"] == exact
            assert record["options"] == [option.model_dump() for option in current.options]
            assert record["story_date"] == current.story_date
            session_store.remove(game, user)
            other = f"/api/games/{game}/{route}" + ("-sync" if stream else "")
            for digest in (original, None, exact):
                replay = await api.post(other, json=payload, headers={SOURCE: digest} if digest else {})
                if digest == exact:
                    assert replay.status_code == 200
                    if not stream:
                        assert "event: complete" in replay.text
                else:
                    _rejected(replay, not stream)
                assert len(requests) == count and snapshots(game) == after


@pytest.mark.parametrize("daily,route,provider", MODES, indirect=["provider"])
@pytest.mark.parametrize("stream", [False, True])
async def test_content_header_required_when_supplied_including_after_rewind(
    daily, route, provider, stream,
):
    requests, _, _ = provider
    with game_session(daily) as (game, user, _):
        async with client(user) as api, rewind(api, game, user) as branch:
            loop = session_store.get(game, user).game_loop
            original = story_source_digest(loop.current_event)
            correct = story_source_digest(loop.current_event, branch)
            prior = snapshots(game)
            url = f"/api/games/{game}/{route}" + ("" if stream else "-sync")
            for invalid in ([(SOURCE, correct)] * 2, [(SOURCE, "invalid")], [(SOURCE, "")]):
                rejected = await api.post(url, json=action(route), headers=[(BRANCH, branch), *invalid])
                assert rejected.status_code == 400
            response = await api.post(url, json=action(route), headers={SOURCE: original, BRANCH: branch})
            _rejected(response, stream)
            assert not requests and snapshots(game) == prior
            response = await api.post(url, json=action(route), headers={SOURCE: correct.upper(), BRANCH: branch})
            assert response.status_code == 200
            if stream:
                assert "event: complete" in response.text
            loop._daily_postprocessor.shutdown(wait=True)
            after = snapshots(game)
            assert after[-1]["save_branch"] == branch and len(after) > len(prior)


@pytest.mark.parametrize("field", ["week", "current_round"])
@pytest.mark.parametrize("zero", ["0", "00", "0.0", " 0 "])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
async def test_old_first_menu_does_not_accept_a_bare_click_after_its_id_changed(
    field, zero, stream, provider,
):
    from src.database.models import Game
    from src.game.state import PlayerState

    requests, _, _ = provider
    with game_session(False, revision=1) as (game, user, reload_session):
        state = session_store.get(game, user).game_loop.player_state
        previous = state.to_dict()
        previous[field] = zero
        previous["current_event_data"]["event_id"] = "older"
        previous["current_event_data"]["options"].reverse()
        original = PlayerState.from_dict(previous)
        assert original.week == original.current_round == 0
        with SessionLocal.begin() as db:
            db.get(Game, game).initial_state = previous
        current = reload_session().game_loop.current_event
        assert current.event_id == "tower"
        before = snapshots(game)
        url = f"/api/games/{game}/choice" + ("" if stream else "-sync")
        async with client(user) as api:
            _rejected(await api.post(url, json={"option_index": 0}), stream)
            assert not requests and snapshots(game) == before
            # An explicit key for the new event still distinguishes both menus.
            exact = dict(action("choice"), revision=1)
            accepted = await api.post(url, json=exact)
            assert accepted.status_code == 200
            if stream:
                assert "event: complete" in accepted.text
            assert snapshots(game)[-1]["round_history"][-1]["choice"] == current.options[0].text


@pytest.mark.parametrize("mode,provider", [
    ("weekly", REGULAR), ("bare", REGULAR), ("custom", CUSTOM_REPLY), ("daily", REGULAR),
], indirect=["provider"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("cold", [False, True])
async def test_replay_only_when_older_menus_agree_with_the_receipt(mode, provider, stream, cold):
    from src.database.models import Game

    requests, _, _ = provider
    daily = mode == "daily"
    with game_session(daily, revision=1) as (game, user, _):
        first = snapshots(game)[-1]
        route = "custom-choice" if mode == "custom" else "choice"
        base = f"/api/games/{game}/{route}"
        payload = {"option_index": 0} if mode == "bare" else dict(action(route), revision=1)
        async with client(user) as api:
            result = await api.post(base + "-sync", json=payload)
            assert result.status_code == 200
            session_store.get(game, user).game_loop._daily_postprocessor.shutdown(wait=True)
            after, count = snapshots(game), len(requests)
            entry = after[-1]["day_history" if daily else "round_history"][-1]
            assert not entry.get("choice_source_digest")
            assert entry["choice"] == payload.get("custom_text", first["current_event_data"]["options"][0]["text"])
            for conflict in (False, True):
                if conflict:
                    menu = first["current_event_data"]
                    if mode == "custom":
                        menu["event_description"] += "又下了一场雪。"
                    else:
                        menu["options"].reverse()
                    # A legacy initial record conflicting with the settlement.
                    # The newer, authentic receipt stays byte-for-byte the same.
                    with SessionLocal.begin() as db:
                        db.get(Game, game).initial_state = first
                if cold:
                    session_store.remove(game, user)
                retry = await api.post(
                    base + ("" if stream else "-sync"), json=payload,
                    headers={"Last-Event-ID": "0"} if stream else {},
                )
                if conflict:
                    _rejected(retry, stream)
                elif stream:
                    assert "event: complete" in retry.text
                else:
                    assert retry.status_code == 200 and retry.json() == result.json()
                assert snapshots(game) == after and len(requests) == count


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("bound", [True, False])
@pytest.mark.parametrize("damage", [
    "long", "wrong_type", "missing", "empty", "body", "order", "effects", "choice", "date",
    "relationships_list",
])
async def test_damaged_daily_receipt_has_a_public_error_only(provider, stream, damage, caplog, bound):
    from copy import deepcopy
    from src.database.models import GameState

    requests, _, _ = provider
    marker = "PRIVATE_RECEIPT_TEXT"
    with game_session(True, revision=1) as (game, user, reload_session):
        body = dict(action("choice"), revision=1)
        path = f"/api/games/{game}/choice"
        async with client(user) as api:
            event = session_store.get(game, user).game_loop.current_event
            headers = {SOURCE: story_source_digest(event)} if bound else {}
            initial = await api.post(path + "-sync", json=body, headers=headers)
            assert initial.status_code == 200
            session_store.get(game, user).game_loop._daily_postprocessor.shutdown(wait=True)
            with SessionLocal.begin() as db:
                row = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
                changed = deepcopy(row.state_json)
                receipt = changed["day_history"][-1]
                if damage == "long":
                    receipt["options"][0]["text"] = marker + "x" * 210
                elif damage == "missing":
                    receipt.pop("options")
                elif damage == "empty":
                    receipt["options"] = []
                elif damage == "body":
                    receipt["event_description"] = marker
                elif damage == "order":
                    receipt["options"].reverse()
                elif damage == "effects":
                    receipt["options"][-1]["effects"] = {"mood": 5}
                elif damage == "relationships_list":
                    receipt["options"][0]["effects"]["relationships"] = []
                elif damage == "date":
                    receipt["story_date"] = "1421-04-10"
                elif damage == "choice":
                    receipt["choice"] = marker
                else:
                    receipt["options"] = [marker]
                row.state_json = changed
            reload_session()
            after, count = snapshots(game), len(requests)
            replay = await api.post(path if stream else path + "-sync", json=body, headers=headers)
            _rejected(replay, stream)
            assert marker not in replay.text and marker not in caplog.text
            assert "validation error" not in replay.text
            assert count == len(requests) and snapshots(game) == after


@pytest.mark.parametrize("provider", [REGULAR], indirect=True)
@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("damage", ["legacy", "changed_receipt"])
async def test_late_conflict_after_weekly_prose_finishes_with_a_public_error(provider, bound, damage):
    from copy import deepcopy
    from src.api.routers.gameplay.sse_helpers import stream_choice
    from src.database.models import Game, GameState

    requests, _, _ = provider
    with game_session(False, revision=1) as (game, user, _):
        owner = session_store.get(game, user)
        loop = owner.game_loop
        first = snapshots(game)[-1]
        digest = story_source_digest(loop.current_event) if damage == "changed_receipt" else None
        stream = stream_choice(
            loop, 0, game, session=owner, event_id="tower", revision=1,
            source_digest=digest, source_branch="original" if bound else None,
        )
        async for part in stream:
            assert "event: error" not in part and "event: complete" not in part
            if "event: story" in part:
                break
        else:
            pytest.fail("missing committed weekly prose")
        loop._daily_postprocessor.shutdown(wait=True)
        with SessionLocal.begin() as db:
            if damage == "legacy":
                first["current_event_data"]["options"].reverse()
                db.get(Game, game).initial_state = first
            else:
                row = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
                saved = deepcopy(row.state_json)
                assert saved["round_history"][-1]["choice_source_digest"] == digest
                saved["round_history"][-1]["choice_source_digest"] = "0" * 64
                row.state_json = saved
        after, count = snapshots(game), len(requests)
        final = [part async for part in stream]
        assert len(final) == 1 and "event: error" in final[0] and "STALE_EVENT_REVISION" in final[0]
        assert "event: complete" not in final[0] and "event: story" not in final[0]
        assert snapshots(game) == after and len(requests) == count


@pytest.mark.parametrize("daily,route,provider", MODES, indirect=["provider"])
@pytest.mark.parametrize("table", ["games", "game_states"])
@pytest.mark.parametrize("stream", [True, False])
async def test_transient_menu_read_before_settlement_is_retryable(
    request, daily, route, provider, stream, table, caplog,
):
    from sqlalchemy import event

    engine = request.getfixturevalue("db_engine")
    with game_session(daily) as (game, user, _):
        owner = session_store.get(game, user)
        before = snapshots(game)
        path = f"/api/games/{game}/{route}" + ("" if stream else "-sync")
        lock = engine.raw_connection()
        interrupted = []

        # Release this real SQLite lock immediately after the menu query
        # fails. A second failure on the final branch read must not mask it.
        def block_menu(connection, cursor, statement, parameters, *args):
            if (
                not interrupted and f"FROM {table}" in statement and "JSON_EXTRACT" in statement
                and "current_event_data" in str(parameters)
            ):
                connection.connection.driver_connection.execute("PRAGMA busy_timeout=10")
                lock.execute("BEGIN EXCLUSIVE")

        def unlock(context):
            interrupted.append(type(context.original_exception).__name__)
            lock.rollback()

        async with client(user) as api:
            event.listen(engine, "before_cursor_execute", block_menu)
            event.listen(engine, "handle_error", unlock)
            try:
                blocked = await api.post(path, json=action(route))
            finally:
                event.remove(engine, "before_cursor_execute", block_menu)
                event.remove(engine, "handle_error", unlock)
                lock.rollback()
                lock.close()

            assert interrupted == ["OperationalError"]
            if stream:
                assert blocked.text.count("event: error") == 1
                assert '"status": 503' in blocked.text and '"retryable": true' in blocked.text
            else:
                assert blocked.status_code == 503
            assert not any(part in blocked.text for part in (
                "event: story", "event: complete", "SELECT", "locked", "STALE_EVENT_REVISION", "parameters",
            ))
            assert "database is locked" not in caplog.text
            assert not provider[0] and snapshots(game) == before
            assert session_store.get(game, user) is owner and not owner.retired
            retry = await api.post(path, json=action(route))
            assert retry.status_code == 200 and (not stream or "event: complete" in retry.text)


@pytest.mark.parametrize("daily,route,provider", MODES, indirect=["provider"])
async def test_wrong_source_sends_recoverable_conflict_code(daily, route, provider):
    with game_session(daily) as (game, user, _):
        before = snapshots(game)
        async with client(user) as api:
            error = await api.post(
                f"/api/games/{game}/{route}", json=action(route), headers={SOURCE: "0" * 64},
            )
            _rejected(error, True)
            assert error.text.count("event: error") == 1
            assert '"code": "STALE_EVENT_REVISION"' in error.text
            assert '"status": 409' in error.text
            assert not provider[0] and snapshots(game) == before


@pytest.mark.parametrize("daily,route,provider", MODES, indirect=["provider"])
@pytest.mark.parametrize("damage", [
    "source", "bad_resource", "bad_relationship", "missing_effects", "missing_menu", "legacy", "null_digest",
])
@pytest.mark.parametrize("stream", [True, False])
async def test_replay_checks_the_persisted_menu_before_normalization(
    daily, route, provider, damage, stream,
):
    from copy import deepcopy
    from src.database.models import GameState

    with game_session(daily) as (game, user, reload_session):
        loop = session_store.get(game, user).game_loop
        changed = loop.player_state.model_copy(deep=True)
        changed.current_event_data["options"][1]["effects"] = {}
        _legacy_copy(game, changed)
        event = reload_session().game_loop.current_event
        digest = story_source_digest(event)
        body = action(route)
        path = f"/api/games/{game}/{route}"
        async with client(user) as api:
            initial = await api.post(path + "-sync", json=body, headers={SOURCE: digest})
            assert initial.status_code == 200
            session_store.get(game, user).game_loop._daily_postprocessor.shutdown(wait=True)
            with SessionLocal.begin() as db:
                row = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
                data = deepcopy(row.state_json)
                entry = data["day_history" if daily else "round_history"][-1]
                if damage == "source":
                    entry["event_description"] = "木窗被风推开。"
                elif damage == "missing_menu":
                    entry.pop("options")
                elif damage == "legacy":
                    entry.pop("choice_source_digest")
                elif damage == "null_digest":
                    entry["choice_source_digest"] = None
                else:
                    # An empty map, a missing map and an invalid delta can
                    # all become {} under the permissive generation parser.
                    menu = entry["options"]
                    assert menu[1]["effects"] == {}
                    if damage == "missing_effects":
                        menu[1].pop("effects")
                    elif damage == "bad_resource":
                        menu[1]["effects"] = {"energy": "-7"}
                    else:
                        menu[1]["effects"] = {"relationships": {"甲": True}}
                row.state_json = data
            reload_session()
            saved, count = snapshots(game), len(provider[0])
            replay = await api.post(path if stream else path + "-sync", json=body, headers={SOURCE: digest})
            if damage == "legacy":
                # Lost acknowledgements can span a rollout. A complete,
                # matching source can still prove this exact choice.
                assert replay.status_code == 200 and (not stream or "event: complete" in replay.text)
                rejected = await api.post(path if stream else path + "-sync", json=body, headers={SOURCE: "0" * 64})
                _rejected(rejected, stream)
            else:
                _rejected(replay, stream)
            assert len(provider[0]) == count and snapshots(game) == saved


@pytest.mark.parametrize("route,provider", [("choice", REGULAR), ("custom-choice", CUSTOM_REPLY)], indirect=["provider"])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("versioned", [True, False])
async def test_legacy_single_weekly_action_commits_and_replays_once(route, provider, stream, versioned):
    from copy import deepcopy
    from src.database.models import GameState

    with game_session(False, revision=1) as (game, user, reload_session):
        with SessionLocal.begin() as db:
            row = db.query(GameState).filter_by(game_id=game).order_by(GameState.state_id.desc()).first()
            saved = deepcopy(row.state_json)
            source = saved["current_event_data"]
            source["options"] = source["options"][:1]
            if not versioned:
                for key in ("event_id", "revision", "story_date"):
                    source.pop(key, None)
            row.state_json = saved

        event = reload_session().game_loop.current_event
        async with client(user) as api:
            root = f"/api/games/{game}"
            visible = (await api.get(root)).json()["current_event"]
            assert visible["event_id"] == event.event_id and len(visible["options"]) == 1
            body = dict(action(route), event_id=visible["event_id"], revision=visible["revision"])
            headers = {SOURCE: story_source_digest(event)}
            path = root + "/" + route
            first = await api.post(path if stream else path + "-sync", json=body, headers=headers)
            session_store.get(game, user).game_loop._daily_postprocessor.shutdown(wait=True)
            committed, calls = snapshots(game), len(provider[0])
            assert len(committed[-1]["round_history"]) == 1 and calls
            assert first.status_code == 200 and (not stream or "event: complete" in first.text)
            reload_session()
            retry = await api.post(path + "-sync" if stream else path, json=body, headers=headers)
            assert retry.status_code == 200 and (stream or "event: complete" in retry.text)
            assert snapshots(game) == committed and len(provider[0]) == calls
