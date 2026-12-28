"""Exercise the HTTP contract, authenticated saves, SDK payload and durable segment reuse."""

import asyncio

import httpx
import pytest

from src.api.deps import create_token
from src.api.main import app
from src.api.session_store import session_store
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from tests.story_commit_fixture import isolated_story_settings, saved_story  # noqa: F401
from tests.story_snapshot_fixture import db_engine  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("isolated_story_settings")]


def archive():
    return [
        {
            "day_index": day,
            "event_description": f"期初{day}。\n\n" + "一封信。" * 3100 + f"\n期末{day}。",
            "choice": f"寄信给老友{day}。",
        }
        for day in [14, 0, 7]
    ]


def save_archive(game, loop):
    state = loop.player_state
    state.timeline = build_daily_timeline(
        start_date="1421-04-10", day_index=max(row["day_index"] for row in state.day_history) + 1,
    )
    assert get_game_db().save_game_progress(game, state)


def client_for(user_id):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {create_token(user_id)}", "Prefer": "respond-async"},
    )


async def finish(client, url, first):
    assert first.status_code == 202, first.text[:150]
    path = url + "/" + first.json()["job_id"]
    async with asyncio.timeout(10):
        while True:
            status = await client.get(path)
            assert status.status_code in (200, 202), status.text[:150]
            data = status.json()
            if status.status_code == 200:
                return data
            assert data["status"] in {"summarizing", "combining"}
            assert 0 <= data["completed_parts"] <= data["total_parts"]
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_full_life_summary_uses_owned_jobs_and_reuses_only_matching_history():
    replies = [("老友收到来信。", "stop")] * 12
    with saved_story(*replies) as (game, user, loop, requests):
        url = f"/api/games/{game}/summary"
        records = archive()
        loop.player_state.day_history = records
        save_archive(game, loop)
        async with client_for(user) as client, client_for(user + 10) as stranger:
            first = await client.post(url, json={"weeks": None})
            assert first.status_code == 202
            assert first.json()["total_parts"] == 3
            assert (await stranger.get(url + "/" + first.json()["job_id"])).status_code == 404
            result = await finish(client, url, first)
            assert result == {
                "summary_text": "老友收到来信。",
                "start_week": 1,
                "end_week": 3,
                "story_count": 3,
            }
            assert len(requests) == 4
            inputs = [r[0]["messages"][-1]["content"] for r in requests]
            assert all(timeout <= 25 for _, timeout in requests)
            for record in records:
                assert sum(record["event_description"] in prompt for prompt in inputs) == 1
                assert sum(record["choice"] in prompt for prompt in inputs) == 1
            assert inputs[-1].count("老友收到来信。") == 3
            assert inputs[-1].index("第1周") < inputs[-1].index("第2周") < inputs[-1].index("第3周")
            assert "于谦登上城楼" not in "".join(inputs)

            # A cleared/reloaded session loses its job IDs but keeps content-addressed summaries.
            session_store.remove(game, user)
            session_store.put(game, loop, user_id=user)
            assert (await client.get(url + "/" + first.json()["job_id"])).status_code == 404
            again = await finish(client, url, await client.post(url, json={"weeks": None}))
            assert again == result
            assert len(requests) == 4
            records[2]["choice"] = "改寄给父母。"
            save_archive(game, loop)
            await finish(client, url, await client.post(url, json={"weeks": None}))
            assert len(requests) == 6
            assert "改寄给父母。" in requests[4][0]["messages"][-1]["content"]
            records[2]["event_description"] = records[2]["event_description"].replace(
                "期初", "回溯"
            )
            save_archive(game, loop)
            await finish(client, url, await client.post(url, json={"weeks": None}))
            assert len(requests) == 8
            assert "回溯" in requests[6][0]["messages"][-1]["content"]
            await finish(client, url, await client.post(url, json={"weeks": 1}))
            assert len(requests) == 9
            last = requests[-1][0]["messages"][-1]["content"]
            assert "期末14。" in last and "期末0。" not in last and "期末7。" not in last


@pytest.mark.asyncio
async def test_bad_segment_is_retried_but_never_published_as_a_complete_summary():
    good = ("收到一封信。", "stop")
    bad = ("他已经收到了999999封信。", "stop")
    with saved_story(good, good, bad, bad, good, ("老友读完了来信。", "stop")) as (
        game,
        user,
        loop,
        requests,
    ):
        loop.player_state.day_history = archive()
        save_archive(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as client:
            failed = await finish(client, url, await client.post(url, json={"weeks": None}))
            assert failed["status"] == "failed" and "summary_text" not in failed
            assert len(requests) == 4
            assert all("【阶段摘要】" not in req["messages"][-1]["content"] for req, _ in requests)
            recovered = await finish(client, url, await client.post(url, json={"weeks": None}))
            assert recovered["summary_text"] == "老友读完了来信。"
            assert len(requests) == 6
            assert "期末14。" in requests[4][0]["messages"][-1]["content"]
            assert "999999" not in requests[5][0]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_concurrent_requests_share_a_job_and_changed_history_invalidates_publication():
    with saved_story(*[("她翻开旧信。", "stop")] * 5) as (game, user, loop, requests):
        loop.player_state.day_history = archive()
        save_archive(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as client:
            starts = await asyncio.gather(
                *(client.post(url, json={"weeks": None}) for _ in range(4))
            )
            assert len({start.json()["job_id"] for start in starts}) == 1
            first = starts[0]
            assert (await finish(client, url, first))["story_count"] == 3
            assert len(requests) == 4
            loop.player_state.day_history[0]["choice"] = "留在家中。"
            assert (await client.get(url + "/" + first.json()["job_id"])).status_code == 409
            assert len(requests) == 4


@pytest.mark.asyncio
async def test_failed_final_resumes_from_all_valid_intermediates():
    good = ("他想起了母亲。", "stop")
    bad = ("账户余额为50000元。", "stop")
    with saved_story(good, good, good, bad, bad, good) as (game, user, loop, requests):
        loop.player_state.day_history = archive()
        save_archive(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as client:
            result = await finish(client, url, await client.post(url, json={"weeks": None}))
            assert result["status"] == "failed" and "summary_text" not in result
            assert len(requests) == 5
            recovered = await finish(client, url, await client.post(url, json={"weeks": None}))
            assert recovered["summary_text"] == good[0]
            assert len(requests) == 6
            assert all("【阶段摘要】" in req[0]["messages"][-1]["content"] for req in requests[3:])


@pytest.mark.asyncio
async def test_repeated_fragments_of_a_single_day_keep_their_positions():
    with saved_story(*[("她读完了这一段。", "stop")] * 10) as (game, user, loop, requests):
        loop.player_state.day_history = [
            {
                "day_index": 5,
                "event_description": "雨" * 100_000,
                "choice": "带上伞。",
            }
        ]
        save_archive(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as client:
            result = await finish(client, url, await client.post(url, json={"weeks": None}))
        assert result["story_count"] == 1
        parts = [r["messages"][-1]["content"] for r, _ in requests[:-1]]
        assert sum(p.count("雨") for p in parts) == 100_000
        assert len(set(parts)) == len(parts) == 5
        assert requests[-1][0]["messages"][-1]["content"].count("她读完了这一段。") == 5


@pytest.mark.asyncio
async def test_async_summary_preflight_allows_frontend_header():
    async with client_for(1) as client:
        response = await client.options(
            "/api/games/1/summary",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type, Prefer",
            },
        )
        assert response.status_code == 200


@pytest.mark.parametrize("leaf", [True, False])
@pytest.mark.asyncio
async def test_stop_without_summary_is_not_cached_at_any_level(leaf):
    ok = ("收到一封信。", "stop")
    refusal = [("抱歉，我无法为您完成这个请求。", "stop"), ("{}", "stop")]
    replies = refusal + [ok] * 4 if leaf else [ok] * 3 + refusal + [ok]
    with saved_story(*replies) as (game, user, loop, requests):
        loop.player_state.day_history = archive()
        save_archive(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as client:
            failed = await finish(client, url, await client.post(url, json={"weeks": None}))
            assert failed.get("status") == "failed"
            assert len(requests) == (2 if leaf else 5)
            final = await finish(client, url, await client.post(url, json={"weeks": None}))
            assert final["summary_text"] == ok[0] and len(requests) == 6


@pytest.mark.asyncio
async def test_retry_protects_all_parts_of_the_current_snapshot_from_cache_eviction(monkeypatch):
    import src.database.life_summary_repository as cache

    monkeypatch.setattr(cache, "_MAX_MEMOS", 1)
    good, invalid = ("她寄出家书。", "stop"), ("资料不足，无法生成总结。", "stop")
    with saved_story(good, good, invalid, invalid, good, good) as (game, user, loop, requests):
        loop.player_state.day_history = archive()
        save_archive(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as client:
            assert (await finish(client, url, await client.post(url, json={"weeks": None})))[
                "status"
            ] == "failed"
            session_store.remove(game, user)
            session_store.put(game, loop, user_id=user)
            summary = await finish(client, url, await client.post(url, json={"weeks": None}))
            assert summary.get("summary_text") == good[0]
            assert len(requests) == 6


def test_summary_workers_can_be_stopped_and_restarted():
    from src.services.life_summary import summary_workers, shutdown_summary_workers

    pool = summary_workers()
    shutdown_summary_workers()
    shutdown_summary_workers()
    assert pool is not summary_workers()
    with pytest.raises(RuntimeError):
        pool.submit(str, "no more jobs")


@pytest.mark.asyncio
async def test_change_during_poll_validation_cannot_publish_an_old_result(monkeypatch):
    from src.api.routers.gameplay import summary as route

    with saved_story(("信收到了。", "stop")) as (game, user, loop, requests):
        loop.player_state.day_history = archive()[:1]
        save_archive(game, loop)
        url = f"/api/games/{game}/summary"
        async with client_for(user) as client:
            first = await client.post(url, json={"weeks": None})
            await finish(client, url, first)
            original = route.fingerprint

            def settle_during_validation(history):
                loop.player_state.day_history.append(archive()[1])
                return original(history)

            monkeypatch.setattr(route, "fingerprint", settle_during_validation)
            response = await client.get(url + "/" + first.json()["job_id"])
            assert response.status_code == 409
            assert len(requests) == 1
