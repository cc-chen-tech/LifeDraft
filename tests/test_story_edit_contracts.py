"""Manual edits through the real routes, SDK transport and SQLite snapshots."""

import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import text

from src.ai.models import GameEvent
from src.database.models import SessionLocal
from src.database.singletons import get_game_db
from tests.story_snapshot_fixture import append_conflicting_weekly_snapshot
from tests.story_edit_case import (
    EDIT,
    OPTIONS_REPLY,
    ORIGINAL,
    SELECTION,
    UPDATED,
    editing,
    snapshots,
    sse,
)

# Admission reads and edit commits overlap. StaticPool would let the reader's
# rollback discard the writer's pending snapshot on the same DBAPI connection.
from tests.story_snapshot_fixture import db_engine  # noqa: F401

pytestmark = [pytest.mark.api, pytest.mark.usefixtures("story_edit_db")]


@pytest.mark.parametrize("route", ["rewrite", "rewrite-stream"])
@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"revision": 2}, 409),
        ({"event_id": "chapter-2"}, 409),
        ({"full_story": ORIGINAL + " "}, 409),
        ({"segment_to_replace": "不存在的句子。"}, 422),
        ({"segment_to_replace": "。"}, 422),
        ({"segment_to_replace": "  "}, 422),
        ({"user_instruction": " "}, 422),
    ],
)
def test_invalid_edit_never_generates_or_changes_the_story(client, route, change, status):
    with editing(UPDATED, OPTIONS_REPLY) as (loop, calls, headers):
        response = client.post(
            f"/api/games/{loop.game_id}/{route}", json={**EDIT, **change}, headers=headers
        )
        assert not calls
        if route == "rewrite-stream" and response.status_code == 200:
            assert [kind for kind, _ in sse(response)] == ["status", "error"]
        else:
            assert response.status_code == status
        assert len(snapshots(loop.game_id)) == 1
        assert loop.current_event.event_description == ORIGINAL


def test_overlapping_selection_is_not_unique(client):
    story = "他想起那天的雨，绵绵绵地落。"
    with editing(UPDATED, OPTIONS_REPLY, original=story) as (loop, calls, headers):
        response = client.post(
            f"/api/games/{loop.game_id}/rewrite",
            json={**EDIT, "full_story": story, "segment_to_replace": "绵绵"},
            headers=headers,
        )
        assert not calls
        assert response.status_code == 422


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("whole_story", [True, False])
def test_retry_across_endpoints_and_reload_reuses_one_committed_edit(client, daily, whole_story):
    request = {**EDIT, "segment_to_replace": "" if whole_story else SELECTION}
    with editing(UPDATED, OPTIONS_REPLY, UPDATED, OPTIONS_REPLY, daily=daily) as (
        loop,
        calls,
        headers,
    ):
        url = f"/api/games/{loop.game_id}/rewrite"
        first = client.post(url, json=request, headers=headers)
        assert first.status_code == 200
        saved = snapshots(loop.game_id)[-1]
        loop.load_game(saved)
        replay = sse(client.post(url + "-stream", json=request, headers=headers))
        assert len(calls) == 2
        assert replay[-1][0] == "complete"
        assert first.json()["event"] == replay[-1][1]["event"]
        assert GameEvent(**saved["current_event_data"]).model_dump() == first.json()["event"]
        assert saved["current_event_data"]["revision"] == 2
        assert saved["current_event_data"]["event_description"] == UPDATED
        assert SELECTION not in json.dumps(saved["last_story_rewrite"], ensure_ascii=False)
        assert EDIT["user_instruction"] not in json.dumps(
            saved["last_story_rewrite"], ensure_ascii=False
        )
        conflict = client.post(
            url,
            json={
                **request,
                "revision": 2,
                "full_story": UPDATED,
                "segment_to_replace": "",
                "user_instruction": "其他改写",
            },
            headers=headers,
        )
        assert conflict.status_code == 409
        assert len(calls) == 2
        assert len(snapshots(loop.game_id)) == 2


def test_legacy_request_without_metadata_still_reuses_exact_retry(client):
    request = {key: EDIT[key] for key in ("full_story", "segment_to_replace", "user_instruction")}
    with editing(UPDATED, OPTIONS_REPLY, UPDATED, OPTIONS_REPLY) as (loop, calls, headers):
        url = f"/api/games/{loop.game_id}/rewrite"
        first = client.post(url, json=request, headers=headers)
        second = client.post(url, json=request, headers=headers)
        assert first.status_code == second.status_code == 200
        assert len(calls) == 2
        assert first.json() == second.json()


def test_concurrent_same_request_commits_once(client):
    with editing(UPDATED, OPTIONS_REPLY, UPDATED, OPTIONS_REPLY) as (loop, calls, headers):
        url = f"/api/games/{loop.game_id}/rewrite"
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(client.post, url, json=EDIT, headers=headers) for _ in range(2)]
            responses = [request.result(timeout=20) for request in requests]
        assert len(calls) == 2
        assert [r.status_code for r in responses] == [200, 200]
        assert responses[0].json() == responses[1].json()
        assert len(snapshots(loop.game_id)) == 2


def test_late_retry_reads_last_committed_snapshot_while_first_edit_is_flushing(client):
    """A concurrent branch read must not see or roll back the pending edit."""
    from threading import Event

    from sqlalchemy import event

    from src.database.models import GameState

    engine = SessionLocal.kw["bind"]
    inserted = Event()
    reader_done = Event()

    with editing(UPDATED, OPTIONS_REPLY) as (loop, calls, headers):
        url = f"/api/games/{loop.game_id}/rewrite"

        def pause_writer(session, _context):
            if any(isinstance(row, GameState) for row in session.new):
                inserted.set()
                assert reader_done.wait(10), "second request did not finish its branch read"

        def on_checkin(_connection, _record):
            if inserted.is_set():
                reader_done.set()

        event.listen(SessionLocal, "after_flush", pause_writer)
        event.listen(engine, "checkin", on_checkin)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(client.post, url, json=EDIT, headers=headers)
                assert inserted.wait(10), "first request did not flush its edit"
                second = pool.submit(client.post, url, json=EDIT, headers=headers)
                replies = [req.result(timeout=20) for req in (first, second)]
        finally:
            event.remove(engine, "checkin", on_checkin)
            event.remove(SessionLocal, "after_flush", pause_writer)

        assert [r.status_code for r in replies] == [200, 200]
        assert replies[0].json() == replies[1].json()
        assert len(calls) == 2
        assert len(snapshots(loop.game_id)) == 2


def test_late_edit_cannot_overwrite_a_newer_durable_source(client):
    with editing(UPDATED, OPTIONS_REPLY) as (loop, calls, headers):
        newer = loop.player_state.model_copy(deep=True)
        newer.current_event_data.update(revision=2, event_description="另一份故事。")
        assert get_game_db().save_game_progress(loop.game_id, newer)
        result = client.post(f"/api/games/{loop.game_id}/rewrite", json=EDIT, headers=headers)
        assert result.status_code == 409
        assert not calls
        assert snapshots(loop.game_id)[-1]["current_event_data"] == newer.current_event_data


def test_save_rechecks_source_inside_the_transaction():
    with editing() as (loop, _, _headers):
        source = loop.current_event.model_copy(deep=True)
        newer = loop.player_state.model_copy(deep=True)
        newer.current_event_data.update(revision=2, event_description="另一份故事。")
        stale = loop.player_state.model_copy(deep=True)
        stale.current_event_data.update(revision=2, event_description=UPDATED)
        db = get_game_db()
        assert db.save_game_progress(loop.game_id, newer)
        with pytest.raises(ValueError, match="stale"):
            db.save_game_progress(loop.game_id, stale, expected_event=source)
        assert snapshots(loop.game_id)[-1]["current_event_data"] == newer.current_event_data


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("route", ["rewrite", "rewrite-stream"])
def test_rejected_save_never_broadcasts_or_keeps_a_draft(client, daily, route, caplog):
    with editing(UPDATED, OPTIONS_REPLY, daily=daily) as (loop, _calls, headers):
        before = loop.player_state.model_dump()
        with SessionLocal() as db:
            db.execute(text(f"""CREATE TRIGGER deny_edit BEFORE INSERT ON game_states
                WHEN NEW.game_id = {int(loop.game_id)} BEGIN SELECT RAISE(FAIL,'denied'); END"""))
            db.commit()
        try:
            response = client.post(f"/api/games/{loop.game_id}/{route}", json=EDIT, headers=headers)
        finally:
            with SessionLocal() as db:
                db.execute(text("DROP TRIGGER deny_edit"))
                db.commit()
        if route == "rewrite-stream":
            assert [kind for kind, _ in sse(response)] == ["status", "error"]
        else:
            assert response.status_code == 500
        assert "他展开一张旧舆图" not in response.text
        assert "他展开一张旧舆图" not in caplog.text
        assert loop.player_state.model_dump() == before
        assert loop.current_event.event_description == ORIGINAL
        assert loop.player_state.current_event_data["event_description"] == ORIGINAL
        assert len(snapshots(loop.game_id)) == 1


def test_provider_cannot_rewrite_unselected_text_or_generate_options_for_drift(client):
    drift = "于谦穿过林间小道。\n\n他展开一张旧舆图。\n\n树影随着晚风在地上晃动。"
    with editing(drift, OPTIONS_REPLY) as (loop, calls, headers):
        result = client.post(f"/api/games/{loop.game_id}/rewrite", json=EDIT, headers=headers)
        assert len(calls) == 1
        assert result.status_code == 503
        assert snapshots(loop.game_id)[-1]["current_event_data"]["event_description"] == ORIGINAL


def test_selected_edit_uses_original_unicode_and_whitespace_for_the_full_options_prompt(client):
    original = "   Mara 🪶 waited.\r\n\r\nThe clock rang.\r\nShe left.   "
    expected = "   Mara 🪶 waited.\r\n\r\nA bell chimed.\r\nShe left.   "
    request = {
        **EDIT,
        "full_story": original,
        "segment_to_replace": "The clock rang.",
        "user_instruction": "Change the sound.",
        "language": "en",
    }
    with editing(
        "<replacement>A bell chimed.</replacement>", OPTIONS_REPLY, original=original, language="en"
    ) as (loop, calls, headers):
        result = client.post(f"/api/games/{loop.game_id}/rewrite", json=request, headers=headers)
        assert result.status_code == 200
        assert result.json()["new_story"] == expected
        assert expected in calls[-1][0]["messages"][-1]["content"]
        assert snapshots(loop.game_id)[-1]["current_event_data"]["event_description"] == expected


def test_invalid_assembled_story_never_reaches_options(client):
    original = "Click the Save button. Mara waited."
    bad = "<replacement>She turned.</replacement>"
    request = {
        **EDIT,
        "full_story": original,
        "segment_to_replace": "Mara waited.",
        "user_instruction": "Expand the scene.",
        "language": "en",
    }
    with editing(bad, bad, OPTIONS_REPLY, original=original, language="en") as (
        loop,
        calls,
        headers,
    ):
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=request, headers=headers)
        assert response.status_code == 503
        assert len(calls) == 2
        assert len(snapshots(loop.game_id)) == 1


def test_pre_versioned_weekly_snapshot_acquires_stable_identity_on_first_edit(client):
    with editing(UPDATED, OPTIONS_REPLY, daily=False, legacy=True) as (loop, calls, headers):
        data = loop.player_state.current_event_data
        for field in ("event_id", "revision", "story_date"):
            data.pop(field)
        assert get_game_db().save_game_progress(loop.game_id, loop.player_state)
        loop.load_game(snapshots(loop.game_id)[-1])
        request = {k: v for k, v in EDIT.items() if k not in {"event_id", "revision"}}
        url = f"/api/games/{loop.game_id}/rewrite"
        first = client.post(url, json=request, headers=headers)
        assert first.status_code == 200
        loop.load_game(snapshots(loop.game_id)[-1])
        second = client.post(url, json=request, headers=headers)
        assert second.status_code == 200
        assert first.json() == second.json()
        assert len(calls) == 2


def test_concurrent_different_requests_cannot_edit_the_same_source_twice(client):
    with editing(UPDATED, OPTIONS_REPLY) as (loop, calls, headers):
        url = f"/api/games/{loop.game_id}/rewrite"
        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [
                pool.submit(client.post, url, json={**EDIT, "request_id": name}, headers=headers)
                for name in ("first", "second")
            ]
            statuses = [request.result(timeout=20).status_code for request in requests]
        assert sorted(statuses) == [200, 409]
        assert len(calls) == 2
        assert len(snapshots(loop.game_id)) == 2


def test_daily_edit_cannot_commit_to_a_timeline_already_advanced_in_another_session(client):
    with editing(UPDATED, OPTIONS_REPLY) as (loop, calls, headers):
        from src.game.daily_timeline import build_daily_timeline

        newer = loop.player_state.model_copy(deep=True)
        newer.timeline = build_daily_timeline(start_date="1421-04-10", day_index=2)
        assert get_game_db().save_game_progress(loop.game_id, newer)
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=EDIT, headers=headers)
        assert response.status_code == 409
        assert not calls
        assert snapshots(loop.game_id)[-1]["timeline"]["day_index"] == 2


def test_edit_does_not_print_prose_or_options_on_save_or_reload(client, caplog):
    from tests.story_edit_case import OPTIONS

    with caplog.at_level("INFO"), editing(UPDATED, OPTIONS_REPLY) as (loop, _, headers):
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=EDIT, headers=headers)
        assert response.status_code == 200
        loop.load_game(snapshots(loop.game_id)[-1])
        assert SELECTION not in caplog.text
        assert "他展开一张旧舆图" not in caplog.text
        assert OPTIONS[0]["text"] not in caplog.text


def test_receipt_cannot_replay_into_a_newer_revision(client):
    with editing(UPDATED, OPTIONS_REPLY, ORIGINAL, OPTIONS_REPLY) as (loop, calls, headers):
        url = f"/api/games/{loop.game_id}/rewrite"
        assert client.post(url, json=EDIT, headers=headers).status_code == 200
        second = {
            **EDIT,
            "request_id": "edition-2",
            "revision": 2,
            "full_story": UPDATED,
            "segment_to_replace": "",
        }
        assert client.post(url, json=second, headers=headers).status_code == 200
        assert client.post(url, json=EDIT, headers=headers).status_code == 409
        assert len(calls) == 4
        assert loop.current_event.revision == 3
        assert loop.current_event.event_description == ORIGINAL


@pytest.mark.parametrize("entry", ["live", "cold", "active", "save-point"])
def test_game_state_preserves_edit_language_without_exposing_receipts(client, entry):
    from src.api.services.session_service import session_service
    from src.database.models import GameState

    original, updated = "Mara waited.", "Mara turned."
    with editing(updated, OPTIONS_REPLY, original=original, language="en") as (loop, _, headers):
        url = f"/api/games/{loop.game_id}"
        request = {**EDIT, "language": "en", "full_story": original, "segment_to_replace": ""}
        assert client.post(url + "/rewrite", json=request, headers=headers).status_code == 200
        with SessionLocal() as db:
            latest = (
                db.query(GameState)
                .filter_by(game_id=loop.game_id)
                .order_by(GameState.state_id.desc())
                .first()
            )
            assert latest.state_json["last_story_rewrite"]
            state_id = latest.state_id
            owner_id = latest.game.user_id
        if entry != "live":
            # Set the active id through the authenticated endpoint before eviction.
            assert client.get(url, headers=headers).status_code == 200
            assert session_service.remove(loop.game_id, owner_id)
        if entry == "active":
            url = "/api/games/active"
        elif entry == "save-point":
            url = f"/api/games/load-save-point/{state_id}"
        response = client.get(url, headers=headers)
        assert response.status_code == 200
        result = response.json()
        assert result["current_event"]["event_description"] == updated
        assert result["player_state"]["language"] == "en"
        assert "last_story_rewrite" not in result["player_state"]


@pytest.mark.parametrize("route", ["rewrite", "rewrite-stream"])
def test_legacy_client_omitting_language_uses_game_language(client, route):
    with editing("Mara turned.", OPTIONS_REPLY, original="Mara waited.", language="en") as (
        loop,
        calls,
        headers,
    ):
        request = {"full_story": "Mara waited.", "user_instruction": "Change the action."}
        response = client.post(f"/api/games/{loop.game_id}/{route}", json=request, headers=headers)
        assert response.status_code == 200
        assert len(calls) == 2
        assert "[Current Full Story]" in calls[0][0]["messages"][-1]["content"]


def test_manual_rewind_requires_a_saved_current_source_before_editing(client):
    from src.database.models import GameState

    with editing(UPDATED, OPTIONS_REPLY, UPDATED, OPTIONS_REPLY) as (loop, calls, headers):
        db = get_game_db()
        with SessionLocal() as session:
            owner_id = session.query(GameState).filter_by(game_id=loop.game_id).one().game.user_id
        point = db.create_save_point(loop.game_id, owner_id, loop.player_state)
        url = f"/api/games/{loop.game_id}/rewrite"
        assert client.post(url, json=EDIT, headers=headers).status_code == 200
        loop.load_game(db.load_save_point(point, owner_id))
        assert client.post(url, json=EDIT, headers=headers).status_code == 409
        assert len(calls) == 2
        assert snapshots(loop.game_id)[-1]["current_event_data"]["revision"] == 2
        assert db.save_game_progress(loop.game_id, loop.player_state)
        assert client.post(url, json=EDIT, headers=headers).status_code == 200
        assert len(calls) == 4


@pytest.mark.parametrize("draft", ["Click the Save button.", "Mara waited. " * 40])
def test_retry_after_local_failure_still_requests_only_the_selected_text(client, draft):
    bad = f"<replacement>{draft}</replacement>"
    good = "<replacement>Mara turned.</replacement>"
    request = {
        **EDIT,
        "full_story": "Mara waited by the locked door and counted the seconds. It rained.",
        "segment_to_replace": "Mara waited by the locked door and counted the seconds.",
        "language": "en",
        "user_instruction": "Change the action.",
    }
    with editing(bad, good, OPTIONS_REPLY, original=request["full_story"], language="en") as (
        loop,
        calls,
        headers,
    ):
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=request, headers=headers)
        assert response.status_code == 200
        assert response.json()["new_story"] == "Mara turned. It rained."
        assert len(calls) == 3
        retry = calls[1][0]["messages"][-1]["content"]
        assert "Return only the complete revised story" not in retry
        assert "Rewrite the complete story" not in retry
        assert "<replacement>" in retry


def test_weekly_empty_whole_story_is_not_an_edit(client):
    with editing("   ", daily=False) as (loop, _, headers):
        request = {**EDIT, "segment_to_replace": ""}
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=request, headers=headers)
        assert response.status_code == 503
        assert snapshots(loop.game_id)[-1]["current_event_data"]["event_description"] == ORIGINAL


def test_weekly_judge_repair_respects_selection_and_never_logs_evidence(client, caplog):
    verdict = json.dumps(
        {
            "should_retry": True,
            "retry_reason": "提示中有原文：" + SELECTION,
            "issues": [
                {
                    "dimension": "geographic",
                    "severity": "CRITICAL",
                    "description": "素材：" + SELECTION,
                    "fix_suggestion": "交代行程。",
                }
            ],
        },
        ensure_ascii=False,
    )
    repair = "<replacement>他指着舆图上走过的那条山路。</replacement>"
    expected = ORIGINAL.replace(SELECTION, "他指着舆图上走过的那条山路。")
    with caplog.at_level("INFO"), editing(
        UPDATED, verdict, repair, '{"issues":[],"should_retry":false}', OPTIONS_REPLY, daily=False
    ) as (loop, calls, headers):
        events = sse(
            client.post(f"/api/games/{loop.game_id}/rewrite-stream", json=EDIT, headers=headers)
        )
        assert events[0] == ("status", {"phase": "rewriting"})
        assert all(
            message == ("status", {"phase": "processing", "heartbeat": True})
            for message in events[1:-1]
        )
        assert events[-1][0] == "complete"
        assert len(calls) == 5
        assert events[-1][1]["new_story"] == expected
        assert expected in calls[-1][0]["messages"][-1]["content"]
        assert SELECTION not in caplog.text
        retry = calls[2][0]["messages"][-1]["content"]
        assert "返回完整故事" not in retry
        assert "<replacement>" in retry


@pytest.mark.parametrize("daily", [True, False])
def test_same_edit_source_must_still_have_the_original_choices(client, daily):
    with editing(UPDATED, OPTIONS_REPLY, daily=daily) as (loop, calls, headers):
        newer = loop.player_state.model_copy(deep=True)
        newer.current_event_data["options"][0]["text"] = "留在城楼研读舆图"
        if daily:
            assert get_game_db().save_game_progress(loop.game_id, newer)
        else:
            append_conflicting_weekly_snapshot(loop.game_id, newer)
        result = client.post(f"/api/games/{loop.game_id}/rewrite", json=EDIT, headers=headers)
        assert result.status_code == 409
        assert not calls
        assert snapshots(loop.game_id)[-1]["current_event_data"] == newer.current_event_data


@pytest.mark.parametrize("daily", [True, False])
def test_edit_preserves_changes_committed_by_another_background_worker(client, daily):
    with editing(UPDATED, OPTIONS_REPLY, daily=daily) as (loop, calls, headers):
        newer = loop.player_state.model_copy(deep=True)
        newer.established_facts.append({"fact": "守卫已经离开城门。"})
        assert get_game_db().save_game_progress(loop.game_id, newer)
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=EDIT, headers=headers)
        assert response.status_code == 200
        saved = snapshots(loop.game_id)[-1]
        assert saved["current_event_data"]["revision"] == 2
        assert saved["established_facts"] == loop.player_state.established_facts == newer.established_facts
        assert len(calls) == 2


@pytest.mark.parametrize("slot", ["week", "current_round", "daily_to_weekly", "weekly_to_daily", "day_index"])
def test_equal_prose_in_another_slot_is_rejected_at_read_and_under_lock(client, slot):
    from src.game.daily_timeline import build_daily_timeline
    from src.game.story_edit import StoryEditConflict

    with editing(UPDATED, OPTIONS_REPLY, daily=slot in {"daily_to_weekly", "day_index"}) as (loop, calls, headers):
        source = loop.current_event.model_copy(deep=True)
        old = loop.player_state.model_copy(deep=True)
        other = old.model_copy(deep=True)
        if slot in {"week", "current_round"}:
            setattr(other, slot, getattr(other, slot) + 1)
        elif slot == "daily_to_weekly":
            other.timeline, other.timeline_version = {}, 1
        elif slot == "day_index":
            other.timeline = build_daily_timeline(start_date="1421-04-09", day_index=2)
        else:
            other.timeline = build_daily_timeline(start_date="1421-04-10", day_index=1)
            other.timeline_version = 2
        db = get_game_db()
        assert db.save_game_progress(loop.game_id, other)
        result = client.post(f"/api/games/{loop.game_id}/rewrite", json=EDIT, headers=headers)
        assert result.status_code == 409
        assert calls == []
        old.current_event_data.update(event_description=UPDATED, revision=2)
        with pytest.raises(StoryEditConflict):
            db.save_game_progress(loop.game_id, old, expected_event=source)
        assert snapshots(loop.game_id)[-1]["current_event_data"] == other.current_event_data
        assert len(snapshots(loop.game_id)) == 2


def test_weekly_edit_replaces_choices_from_the_new_story_and_replays_without_more_calls(client):
    story = "于谦已辞官数月，回乡后独自在田间试着锄草。"
    choices = ["向村民借一把锄头", "去水沟旁看看庄稼", "拾起田边的草把"]
    reply = json.dumps({"options": [
        {"text": text, "effects": {"energy": -1}} for text in choices
    ]}, ensure_ascii=False)
    with editing(story, reply, daily=False) as (loop, calls, headers):
        request = {**EDIT, "segment_to_replace": "", "user_instruction": "改成于谦回乡种田。"}
        url = f"/api/games/{loop.game_id}/rewrite"
        response = client.post(url, json=request, headers=headers)
        assert response.status_code == 200
        assert len(calls) == 2 and story in calls[1][0]["messages"][-1]["content"]
        saved = snapshots(loop.game_id)[-1]
        assert [o["text"] for o in saved["current_event_data"]["options"]] == choices
        loop.load_game(saved)
        assert client.post(url, json=request, headers=headers).json() == response.json()
        assert len(calls) == len(snapshots(loop.game_id)) == 2


@pytest.mark.parametrize("route", ["choice-sync", "choice"])
@pytest.mark.parametrize("source", [
    {"event_id": "chapter-1", "revision": 1},
    {"event_id": "different", "revision": 2},
    {"event_id": "chapter-1"},
    {"revision": 2},
    {},
])
def test_weekly_choice_cannot_settle_replaced_options_by_index(client, route, source):
    with editing(UPDATED, OPTIONS_REPLY, daily=False) as (loop, calls, headers):
        root = f"/api/games/{loop.game_id}"
        result = client.post(f"{root}/rewrite", json=EDIT, headers=headers)
        assert result.status_code == 200
        loop.load_game(snapshots(loop.game_id)[-1])
        response = client.post(f"{root}/{route}", json={"option_index": 0, **source}, headers=headers)
        if route == "choice":
            frames = sse(response)
            assert frames[-1] == ("error", {
                "error": "stale_event_revision", "code": "STALE_EVENT_REVISION", "status": 409,
            })
            assert not any(kind in ("story", "complete") for kind, _ in frames)
        else:
            assert response.status_code == 409 and response.json()["detail"] == "stale_event_revision"
        assert len(calls) == len(snapshots(loop.game_id)) == 2
        assert loop.current_event.revision == 2 and not loop.player_state.round_history


@pytest.mark.parametrize("route", ["rewrite", "rewrite-stream"])
@pytest.mark.parametrize("pre_versioned", [True, False])
def test_edit_after_automatic_weekly_load_upgrade_uses_the_same_source(
    client, monkeypatch, route, pre_versioned
):
    with editing(UPDATED, OPTIONS_REPLY, daily=False) as (loop, calls, headers):
        if pre_versioned:
            for key in ("event_id", "revision", "story_date"):
                loop.player_state.current_event_data.pop(key)
            assert get_game_db().save_game_progress(loop.game_id, loop.player_state)
        original = snapshots(loop.game_id)
        assert not original[-1].get("timeline")
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
        loop.load_game(original[-1])
        assert loop.player_state.timeline["version"] == 2
        request = {**EDIT, "event_id": loop.current_event.event_id}
        response = client.post(f"/api/games/{loop.game_id}/{route}", json=request, headers=headers)
        if route == "rewrite-stream":
            assert sse(response)[-1][0] == "complete"
        else:
            assert response.status_code == 200
        after = snapshots(loop.game_id)
        assert len(calls) == 2 and len(after) == len(original) + 1
        assert after[:-1] == original
        assert after[-1]["current_event_data"]["story_date"] == after[-1]["timeline"]["current_date"]
        assert after[-1]["current_event_data"]["event_description"] == UPDATED
        assert after[-1]["current_event_data"]["revision"] == 2
        loop.load_game(after[-1])
        assert client.post(f"/api/games/{loop.game_id}/rewrite", json=request, headers=headers).status_code == 200
        assert len(calls) == 2 and snapshots(loop.game_id) == after


@pytest.mark.parametrize("route", ["choice-sync", "choice"])
@pytest.mark.parametrize("edited,week", [(True, 2), (False, 0), (False, 2)])
def test_weekly_choice_accepts_exact_edit_and_unversioned_first_draft(client, route, edited, week):
    story = "于谦推开城门，望着远处随风起伏的旌旗。河边的马蹄声渐渐远去。"
    judge = '{"issues":[],"should_retry":false}'
    replies = [story, judge, "{}", "{}", "{}", "{}"]
    if edited:
        replies = [UPDATED, OPTIONS_REPLY, *replies]
    with editing(*replies, daily=False, week=week) as (loop, calls, headers):
        root = f"/api/games/{loop.game_id}"
        source = {}
        if edited:
            result = client.post(f"{root}/rewrite", json=EDIT, headers=headers)
            assert result.status_code == 200
            source = {"event_id": "chapter-1", "revision": 2}
        elif week:
            before = snapshots(loop.game_id)
            bare = client.post(f"{root}/{route}", json={"option_index": 0}, headers=headers)
            assert sse(bare)[-1][0] == "error" if route == "choice" else bare.status_code == 409
            assert not calls and snapshots(loop.game_id) == before
            source = {"event_id": "chapter-1", "revision": 1}
        response = client.post(f"{root}/{route}", json={"option_index": 0, **source}, headers=headers)
        if route == "choice":
            assert sse(response)[-1][0] == "complete"
        else:
            assert response.status_code == 200
        latest = snapshots(loop.game_id)[-1]
        assert len(latest["round_history"]) == 1
        assert latest["round_history"][0]["event_description"] == (UPDATED if edited else ORIGINAL)
        assert latest["round_history"][0]["story_continuation"] == story
        assert len(calls) <= len(replies)


@pytest.mark.parametrize("change", ["round", "options", "timeline"])
def test_migrated_weekly_edit_still_rejects_changed_durable_source(client, monkeypatch, change):
    with editing(UPDATED, OPTIONS_REPLY, daily=False) as (loop, calls, headers):
        old = loop.player_state.model_copy(deep=True)
        monkeypatch.setenv("ENABLE_DAILY_TIMELINE_V2", "true")
        loop.load_game(snapshots(loop.game_id)[-1])
        if change == "round":
            old.current_round += 1
        elif change == "options":
            old.current_event_data["options"][0]["text"] = "立即下楼"
        else:
            old.character_settings["era"] = {"year": 1421}
        if change != "options":
            assert get_game_db().save_game_progress(loop.game_id, old)
        else:
            append_conflicting_weekly_snapshot(loop.game_id, old)
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=EDIT, headers=headers)
        assert response.status_code == 409
        assert not calls and len(snapshots(loop.game_id)) == 2


# Fixed synthetic passages from the observatory acceptance run. The provider
# stopped normally twice but the assembled story measured 98 and 76 (limit 71).
_CHART = "她在石阶上摊开星图。"
_OBSERVATORY = (
    "林岚来到海边的旧天文台。黄铜锁上多了一道新划痕。\n\n" + _CHART
    + "\n\n风从海面吹来，钟声越过山岗。守门人正站在坡下等她。"
)
_EXPANDED = "她在石阶上摊开星图，俯身从脚边拾起一枚圆润的鹅卵石压住被风掀起的边角，指腹在石面上停了一瞬才松开。"
_STILL_LONG = "她在石阶上摊开星图，拾起一枚鹅卵石压住被风掀起的边角。"
_FITS = "她用鹅卵石压住被风掀起的星图。"


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize(
    "language,story,segment,draft,revision,limit,measured",
    [
        ("zh", _OBSERVATORY, _CHART, _EXPANDED, _FITS, "最多22字", "上次选区49字"),
        ("en", "Mara's wind-blown map lay still.\r\nShe waited.\r\nThe keeper looked on.",
         "She waited.", "She paused to check the brass lock.", "She knelt by it.",
         "at most 5 words", "previous replacement used 7 words"),
    ],
)
def test_selected_prose_spends_only_remaining_space(
    client, monkeypatch, daily, language, story, segment, draft, revision, limit, measured
):
    monkeypatch.setenv("ENABLE_UNIFIED_NARRATIVE_BUDGETS", "false" if daily else "true")
    request = dict(EDIT, full_story=story, segment_to_replace=segment, language=language)
    replies = [f"<replacement>{text}</replacement>" for text in (draft, revision)]
    with editing(*replies, OPTIONS_REPLY, original=story, language=language, daily=daily) as (
        loop, calls, headers
    ):
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=request, headers=headers)
        assert response.status_code == 200, response.text
        expected = story.replace(segment, revision)
        assert response.json()["new_story"] == expected
        assert len(calls) == 3 and len(snapshots(loop.game_id)) == 2
        first, retry, options = [call[0]["messages"][-1]["content"] for call in calls]
        assert limit in first and limit in retry and measured in retry
        assert draft in retry and retry.count(story.splitlines()[0]) == 1
        assert expected in options and draft not in options


def test_both_observatory_drafts_too_long_keep_the_saved_story_and_skip_options(client):
    request = dict(EDIT, full_story=_OBSERVATORY, segment_to_replace=_CHART)
    replies = [f"<replacement>{text}</replacement>" for text in (_EXPANDED, _STILL_LONG)]
    with editing(*replies, original=_OBSERVATORY) as (loop, calls, headers):
        before = snapshots(loop.game_id)
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=request, headers=headers)
        assert response.status_code == 503
        assert len(calls) == 2 and snapshots(loop.game_id) == before
        assert loop.current_event.event_description == _OBSERVATORY
        assert "最多22字" in calls[1][0]["messages"][-1]["content"]


def test_selected_prose_does_not_spend_on_an_impossible_overlong_legacy_chapter(client):
    story = ("落叶铺满石阶。" * 330) + _CHART
    request = dict(EDIT, full_story=story, segment_to_replace=_CHART)
    with editing(f"<replacement>{_FITS}</replacement>", original=story) as (loop, calls, headers):
        before = snapshots(loop.game_id)
        response = client.post(f"/api/games/{loop.game_id}/rewrite", json=request, headers=headers)
        assert response.status_code == 503
        assert calls == [] and snapshots(loop.game_id) == before


@pytest.mark.parametrize("route", ["rewrite", "rewrite-stream"])
def test_short_selection_that_fits_on_first_draft_has_one_prose_request(client, route):
    request = dict(EDIT, full_story=_OBSERVATORY, segment_to_replace=_CHART)
    exact = "她弯腰拾起一枚小鹅卵石，压住风里翻卷的星图。"
    assert len(exact) == 22
    expected = _OBSERVATORY.replace(_CHART, exact)
    with editing(f"<replacement>{exact}</replacement>", OPTIONS_REPLY, original=_OBSERVATORY) as (
        loop, calls, headers
    ):
        url = f"/api/games/{loop.game_id}/{route}"
        for _ in range(2):
            response = client.post(url, json=request, headers=headers)
            assert response.status_code == 200
            assert loop.current_event.event_description == expected
        assert len(calls) == 2
        assert "最多22字" in calls[0][0]["messages"][-1]["content"]
        assert len(snapshots(loop.game_id)) == 2


@pytest.mark.parametrize("daily", [True, False])
@pytest.mark.parametrize("route", ["rewrite", "rewrite-stream"])
def test_confirmed_rewind_never_replays_an_edit_from_the_original_branch(client, daily, route, monkeypatch):
    from src.database.models import GameState

    monkeypatch.setenv("ENABLE_SAVE_POINT_CONFIRMATION", "1")

    with editing(UPDATED, OPTIONS_REPLY, daily=daily) as (loop, calls, headers):
        game_id = loop.game_id
        url = f"/api/games/{game_id}"
        assert client.post(url + "/rewrite", json=EDIT, headers=headers).status_code == 200
        with SessionLocal() as db:
            result = (
                db.query(GameState)
                .filter_by(game_id=game_id)
                .order_by(GameState.state_id.desc())
                .first()
            )
            assert result.state_json["last_story_rewrite"]
            point = result.state_id
        preview = client.get(f"/api/games/load-save-point/{point}", headers=headers)
        assert preview.status_code == 200
        confirmation = client.post(
            url + "/confirm-save-point", headers={**headers, "If-Match": preview.headers["etag"]}
        )
        assert confirmation.status_code == 200
        before = snapshots(game_id)
        response = client.post(url + "/" + route, json=EDIT, headers=headers)
        if route == "rewrite-stream" and response.status_code == 200:
            assert [kind for kind, _ in sse(response)] == ["status", "error"]
        else:
            assert response.status_code == 409
        assert len(calls) == 2 and snapshots(game_id) == before
        assert not before[-1].get("last_story_rewrite")
