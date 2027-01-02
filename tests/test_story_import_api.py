"""Exercise HTTP authorization and revision ownership against a real database."""

from datetime import datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.deps import create_token
from src.database.models import Game, GameState, SessionLocal, User
from tests.test_story_import_narrative import daily, fake_provider, manuscript
from tests.test_story_import_sources import pdf_bytes

pytestmark = pytest.mark.integration
GRANT = "STORY_IMPORT_MEMBER_PUBLIC_IDS"
URL = "https://books.example/story/2"
PATH = "/api/story-imports"


def auth(uid):
    return {"Authorization": f"Bearer {create_token(uid)}"}


@pytest.fixture
def api(monkeypatch, story_edit_db, daily):
    from src.api.routers import games, story_imports
    from src.services.story_import import jobs

    with SessionLocal.begin() as db:
        for who in ("MEMBER01", "MEMBER02"):
            db.add(User(public_id=who, private_id=uuid4().hex))
    monkeypatch.setenv(GRANT, "MEMBER01")
    monkeypatch.setenv("STORY_SLEEP_MEMBER_PUBLIC_IDS", "MEMBER02")
    monkeypatch.setattr(jobs, "schedule", Mock())
    monkeypatch.setattr(jobs, "read_web", Mock(return_value=manuscript()))
    provider = Mock()
    provider.call_json.side_effect = fake_provider
    monkeypatch.setattr(jobs, "AIClient", lambda: provider)
    app = FastAPI()
    app.include_router(story_imports.router, prefix=PATH)
    app.include_router(games.router, prefix="/api/games")
    with TestClient(app) as client:
        client.provider = provider
        yield client
    from src.api.session_store import session_store

    session_store.remove(1, 1)


def submit(api, key=None, uid=1):
    return api.post(
        PATH, json={"url": URL}, headers={**auth(uid), "X-Import-Id": key or uuid4().hex}
    )


def test_eligibility_does_not_inherit_another_capability(api):
    from src.services.story_import import jobs

    assert api.get(PATH).status_code == 401
    assert api.get(PATH, headers=auth(2)).json() == {
        "available": False,
        "job": None,
        "remaining": None,
    }
    assert api.post(PATH, content=b"invalid", headers=auth(2)).status_code == 403
    assert submit(api, uid=2).status_code == 403
    assert api.get(PATH, headers=auth(1)).json()["available"] is True
    assert (
        api.post(
            PATH,
            headers={**auth(1), "X-Import-Id": uuid4().hex},
            json={"url": "https://127.0.0.1/file"},
        ).status_code
        == 422
    )
    assert not jobs.schedule.called
    assert not jobs.read_web.called
    assert not api.provider.call_json.called


def test_release_probe_validates_the_live_environment_without_logging_ids(api, capsys, monkeypatch):
    from pathlib import Path

    script = (
        Path("scripts/deploy.sh")
        .read_text()
        .split("<<'CHECK_IMPORT'\n", 1)[1]
        .split("\nCHECK_IMPORT", 1)[0]
    )
    monkeypatch.setenv("EXPECTED_IMPORT_MEMBERS", "MEMBER01")
    exec(script, {})
    output = capsys.readouterr().out
    assert "1 configured, 1 active" in output and "MEMBER01" not in output
    monkeypatch.setenv("EXPECTED_IMPORT_MEMBERS", "")
    with pytest.raises(SystemExit, match="mismatch"):
        exec(script, {})


def test_single_flight_replay_and_owner_scope_before_and_after_delivery(api, monkeypatch):
    from src.database.models import StoryArchive, StoryImportJob
    from src.services.story_import import jobs

    key = uuid4().hex
    first = submit(api, key=key)
    assert first.status_code == 202
    assert URL not in first.text
    job_id = first.json()["job_id"]
    assert submit(api, key=key).json()["job_id"] == job_id
    assert submit(api).status_code == 409
    assert api.get(PATH, headers=auth(1)).json()["job"]["job_id"] == job_id
    monkeypatch.setenv(GRANT, "MEMBER01,MEMBER02")
    job_path = f"{PATH}/{job_id}"
    for method, url in [
        (api.get, job_path),
        (api.delete, job_path),
        (api.post, job_path + "/retry"),
    ]:
        assert method(url, headers=auth(2)).status_code == 404
    jobs.run(job_id)
    jobs.run(job_id)
    status = api.get(job_path, headers=auth(1)).json()
    assert status["status"] == "completed"
    gid = status["game_id"]
    assert submit(api, key=key).json()["game_id"] == gid
    assert api.provider.call_json.call_count == 2
    with SessionLocal() as db:
        assert db.query(Game).count() == db.query(GameState).count() == 1
        assert db.get(User, 1).last_active_game_id is None
        assert db.get(Game, gid).user_id == 1
        assert not db.get(Game, gid).is_public
        job = db.get(StoryImportJob, job_id)
        assert job.source is None and job.checkpoint is None
        assert db.get(StoryArchive, gid).chapters[0]["text"] == manuscript()[0].text

    monkeypatch.delenv(GRANT)
    assert api.get(job_path, headers=auth(1)).status_code == 403
    assert api.get(f"/api/games/{gid}/prior-chapters", headers=auth(2)).status_code == 404
    history = api.get(f"/api/games/{gid}/prior-chapters", headers=auth(1)).json()
    assert [c["event_description"] for c in history] == [c.text for c in manuscript()]
    assert URL not in str(history)
    from src.services.image.scene_source import saved_scene_state, scene_source

    with SessionLocal() as db:
        scene = scene_source(saved_scene_state(db, gid), history[0]["week"], history[0]["round"])
        assert scene.story_text == manuscript()[0].text and scene.day_index is None
        assert scene.key and not scene.accepts_text("另一章", "event")
    monkeypatch.setattr(jobs, "submit_image", Mock())
    loaded = api.get(f"/api/games/{gid}", headers=auth(1))
    assert loaded.status_code == 200
    assert loaded.json()["current_event"]["event_description"].startswith("你可千万别给他")
    assert api.get(f"/api/games/{gid}", headers=auth(1)).status_code == 200
    assert [
        (call.args[1].kind, call.args[1].name) for call in jobs.submit_image.call_args_list
    ] == [("character", "阿禾"), ("character", "周叔"), ("character", "父亲"), ("landmark", "回水渡")]
    assert api.delete(f"/api/games/{gid}", headers=auth(1)).status_code == 200
    with SessionLocal() as db:
        assert not db.query(StoryArchive).count()
        assert not db.query(StoryImportJob).count()


def test_pdf_through_http_keeps_source_and_continuation_once(api):
    from src.services.story_import import jobs

    def english(**kwargs):
        result = fake_provider(**kwargs)
        if "profile" in result:
            result["profile"].update(player_name="Ivy", people=[], places=[], items=[])
        else:
            result["text"] = (
                "“Look under the bench.” I pushed my hand under the slats. A ferry ticket was stuck between the two boards."
            )
            result["options"] = [
                {"text": "Read the date", "likely_choice": True},
                {"text": "Call the captain", "likely_choice": False},
            ]
        return result

    api.provider.call_json.side_effect = english
    raw = pdf_bytes(["Chapter 1 The ferry", "I hid my ticket.", "Someone said,"])
    res = api.post(
        PATH,
        content=raw,
        headers={**auth(1), "Content-Type": "application/pdf", "X-Import-Id": uuid4().hex},
    )
    assert res.status_code == 202
    job = res.json()["job_id"]
    jobs.run(job)
    assert not jobs.read_web.called
    with SessionLocal() as db:
        saved = db.query(GameState).one()
        assert db.get(Game, saved.game_id).language == "en"
        assert saved.state_json["language"] == "en"
        assert all(
            '"language": "en"' in call.kwargs["user_prompt"]
            for call in api.provider.call_json.call_args_list
        )
        assert saved.state_json["current_event_data"]["event_description"].startswith(
            "Someone said, “Look"
        )
        history = api.get(f"/api/games/{saved.game_id}/prior-chapters", headers=auth(1)).json()
        assert history[0]["event_description"] == "I hid my ticket."


@pytest.mark.parametrize("operation", ["cancel", "revoke"])
def test_revocation_or_cancellation_during_writing_never_publishes(api, operation, monkeypatch):
    from src.database.models import StoryImportJob
    from src.services.story_import import jobs

    job = submit(api).json()["job_id"]

    def complete(**kwargs):
        result = fake_provider(**kwargs)
        if "text" in result:
            if operation == "cancel":
                assert api.delete(f"{PATH}/{job}", headers=auth(1)).status_code == 200
            else:
                monkeypatch.delenv(GRANT)
        return result

    api.provider.call_json.side_effect = complete
    jobs.run(job)
    assert api.provider.call_json.call_count == 2
    with SessionLocal() as db:
        assert db.query(Game).count() == 0
        receipt = db.get(StoryImportJob, job)
        assert receipt.checkpoint is None and receipt.source is None
        assert receipt.status == "cancelled"


def test_retry_from_verified_checkpoint_and_cleanup(api):
    from src.database.models import StoryImportJob
    from src.services.story_import import jobs

    job = submit(api).json()["job_id"]

    def broken(**kwargs):
        result = fake_provider(**kwargs)
        if "text" in result:
            raise RuntimeError(f"Do not log me: {URL}")
        return result

    api.provider.call_json.side_effect = broken
    jobs.run(job)
    status = api.get(f"{PATH}/{job}", headers=auth(1))
    assert status.json()["status"] == "failed"
    assert URL not in status.text
    with SessionLocal() as db:
        assert db.query(Game).count() == 0
        assert db.get(StoryImportJob, job).checkpoint["settings"]["gender"]["gender"] == "女"
    api.provider.call_json.reset_mock()
    api.provider.call_json.side_effect = fake_provider
    assert api.post(f"{PATH}/{job}/retry", headers=auth(1)).status_code == 202
    jobs.run(job)
    assert api.provider.call_json.call_count == 1
    assert jobs.read_web.call_count == 1
    another = submit(api).json()["job_id"]
    with SessionLocal.begin() as db:
        receipt = db.get(StoryImportJob, another)
        receipt.created_at = datetime.utcnow() - timedelta(days=2)
    jobs.recover()
    with SessionLocal() as db:
        assert db.get(StoryImportJob, another) is None
        assert db.query(Game).count() == 1


def _enroll(uid=1, paid=False):
    from src.services import membership

    with SessionLocal.begin() as db:
        public_id = db.get(User, uid).public_id
        code = membership.issue(
            db,
            public_id,
            "starter" if paid else "trial",
            990 if paid else 0,
            uuid4().hex if paid else None,
        )
        return membership.redeem(db, uid, code)


def test_paid_card_does_not_grant_separately_invited_import(api):
    from src.services.story_import import jobs

    assert _enroll(2, paid=True).premium
    assert api.get(PATH, headers=auth(2)).json()["available"] is False
    assert submit(api, uid=2).status_code == 403
    assert not jobs.schedule.called


def test_only_new_written_chapter_is_charged_once_even_after_history_or_replay(api):
    from src.database.models import MembershipDebit
    from src.services import membership
    from src.services.story_import import jobs

    assert _enroll().remaining == 3
    key = uuid4().hex
    assert submit(api, key).status_code == 202
    assert api.get(PATH, headers=auth(1)).json()["remaining"] == 3
    jobs.run(key)
    jobs.run(key)
    delivered = api.get(f"{PATH}/{key}", headers=auth(1)).json()
    assert delivered["status"] == "completed"
    gid = delivered["game_id"]
    assert len(api.get(f"/api/games/{gid}/prior-chapters", headers=auth(1)).json()) == 2
    assert submit(api, key).json() == delivered
    assert api.get(PATH, headers=auth(1)).json()["remaining"] == 2
    with SessionLocal() as db:
        debit = db.query(MembershipDebit).one()
        assert debit.game_id == gid
        assert membership.status(db, 1).remaining == 2
    assert api.delete(f"/api/games/{gid}", headers=auth(1)).status_code == 200
    assert api.get(PATH, headers=auth(1)).json()["remaining"] == 2


def test_pass_expires_while_writing_no_debit_or_game_and_retry_after_redemption(api):
    from src.database.models import MembershipDebit, MembershipPass
    from src.services import membership
    from src.services.story_import import jobs

    _enroll()
    key = submit(api).json()["job_id"]

    def finish(**kwargs):
        result = fake_provider(**kwargs)
        if "text" in result:
            with SessionLocal.begin() as db:
                membership.revoke(db, "MEMBER01", db.query(MembershipPass).one().pass_id)
        return result

    api.provider.call_json.side_effect = finish
    jobs.run(key)
    latest = api.get(PATH, headers=auth(1)).json()
    assert latest["remaining"] == 0
    assert latest["job"]["status"] == "failed" and latest["job"]["retryable"]
    assert "会员中心" in latest["job"]["message"]
    with SessionLocal() as db:
        assert db.query(Game).count() == db.query(MembershipDebit).count() == 0
    retry = f"{PATH}/{key}/retry"
    assert api.post(retry, headers=auth(1)).status_code == 402
    assert submit(api).status_code == 402
    assert jobs.schedule.call_count == 1
    assert _enroll(paid=True).remaining == 10
    api.provider.call_json.side_effect = fake_provider
    assert api.post(retry, headers=auth(1)).status_code == 202
    jobs.run(key)
    assert jobs.read_web.call_count == 1
    assert api.provider.call_json.call_count == 3
    assert api.get(PATH, headers=auth(1)).json()["remaining"] == 9


def test_debit_rolls_back_on_import_storage_failure(api, monkeypatch):
    from src.database.models import MembershipDebit, StoryArchive
    from src.services.story_import import jobs

    _enroll(paid=True)
    key = submit(api).json()["job_id"]
    save = jobs._save
    recorded = []

    def fail_after_save(db, *args):
        save(db, *args)
        db.flush()
        recorded.append(db.query(MembershipDebit).count())
        raise RuntimeError("rolled back")

    monkeypatch.setattr(jobs, "_save", fail_after_save)
    jobs.run(key)
    assert recorded == [1]
    with SessionLocal() as db:
        assert db.query(Game).count() == db.query(MembershipDebit).count() == 0
        assert db.query(StoryArchive).count() == 0
    assert api.get(PATH, headers=auth(1)).json()["remaining"] == 10
