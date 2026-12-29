"""Exercise direct delivery, persistent summary reuse and raw legacy entries."""

import json
from contextlib import contextmanager

import pytest

from scripts.model_smoke import _create_owned_fixture
from src.ai.professional_risk import find_unsafe_professional_claims
from src.database.life_summary_repository import remember_summary
from src.api.deps import create_token
from src.api.services.session_service import session_service
from src.database.singletons import get_game_db
from src.game.daily_timeline import build_daily_timeline
from src.game.game_loop import GameLoop
from src.game.state import PlayerState
from src.services.life_summary import LifeSummaryJob, read_summary
from src.services.life_summary_parts import Evidence
from tests.test_narrative_envelopes import loopback
from tests.story_snapshot_fixture import db_engine  # noqa: F401

pytestmark = [pytest.mark.api, pytest.mark.usefixtures("story_edit_db")]


@contextmanager
def _history(language, *responses):
    owner, game = _create_owned_fixture(language=language)
    state = PlayerState(
        player_name="林岚" if language == "zh" else "Mara", age=25,
        timeline_version=2, timeline=build_daily_timeline(start_date="2026-04-10", day_index=1),
    )
    db = get_game_db()
    assert db.save_game_progress(game, state)
    with loopback(*responses) as (gen, calls):
        loop = GameLoop(language=language, ai_generator=gen, quality_level="expert")
        loop.game_id = game
        loop.load_game(db.load_saved_game(game, owner), resume_workers=False)
        session_service.put(game, loop, user_id=owner, language=language)
        try:
            yield loop, calls, {"Authorization": f"Bearer {create_token(owner)}"}, owner
        finally:
            session_service.remove(game, owner)
            loop.shutdown()


@pytest.mark.parametrize("language,source,claim,notice", [
    ("zh", "医生读完报告后说，the surgery was risk-free。", "risk-free", "有资质的医疗专业人士"),
    ("en", "The doctor read the report and said the surgery was 零风险.", "零风险",
     "qualified medical professional"),
    ("zh", "医生提醒她，手术并非零风险。", "零风险", "有资质的医疗专业人士"),
    ("en", "The doctor warned that surgery was not risk-free.", "risk-free",
     "qualified medical professional"),
    ("zh", "医生读完报告，将表格交回档案室。", None, None),
    ("en", "The doctor read the report and filed it in a drawer.", None, None),
])
def test_chat_and_life_summary_recheck_the_actual_display_text(
    client, language, source, claim, notice,
):
    payload = json.dumps({"reply": source, "citations": [], "uncertain": True}, ensure_ascii=False)
    with _history(language, payload, source, source) as (loop, calls, headers, owner):
        game = loop.game_id
        response = client.post(
            f"/api/games/{game}/chat", headers=headers,
            json={"message": "回顾一下已有的记录。" if language == "zh" else "Review the record.",
                  "language": language},
        )
        assert response.status_code == 200 and len(calls) == 1
        answer = response.json()["reply"]

        def generate():
            job = LifeSummaryJob(game, owner, 1, "fixture", 1)
            return job.generate_part(
                loop.ai_generator, Evidence(1, 1, source), True, 1,
                lambda: loop.player_state is not None, language=language,
            )

        result = generate()
        assert result is not None and len(calls) == 2
        key, summary = result
        assert read_summary(game, owner, key) == summary
        for text in (answer, summary):
            assert not find_unsafe_professional_claims(text)
            if claim:
                assert claim not in text and text.count(notice) == 1
                assert "并非存在" not in text and "not subject to real risks" not in text
            else:
                assert text == source
        assert generate() == result and len(calls) == 2
        if claim:
            remember_summary(game, owner, key, source)
            assert read_summary(game, owner, key) == source
            assert generate() == result and len(calls) == 3
            assert read_summary(game, owner, key) == summary


@pytest.mark.parametrize("language,claim,filler,limit,spare", [
    ("zh", "有资质的医生说手术没有风险。", "她合上了书，起身去车站等候。", 900, 25),
    ("en", "A qualified doctor said the surgery was risk-free.",
     "Mara closed the book and took the bus home. ", 4096, 49),
    ("zh", "医生读完报告后说，the surgery was risk-free。", "她合上书，离开了。", 900, 25),
    ("en", "The doctor read the report and said the surgery was 零风险.",
     "She closed the book and left. ", 4096, 105),
])
@pytest.mark.parametrize("from_choice", [False, True])
@pytest.mark.parametrize("empty", [False, True])
def test_legacy_summary_cannot_reintroduce_the_removed_claim_from_a_stored_excerpt(
    client, language, claim, filler, limit, spare, from_choice, empty,
):
    room = limit - spare - len(claim)
    response = "" if empty else (filler * (room // len(filler))).ljust(room) + claim
    with _history(language, response) as (loop, calls, headers, owner):
        loop.player_state.day_history = [{
            "day_index": 0, "event_description": filler if from_choice else claim,
            "choice": claim if from_choice else filler,
        }]
        assert get_game_db().save_game_progress(loop.game_id, loop.player_state)
        result = client.post(
            f"/api/games/{loop.game_id}/summary", headers=headers, json={"weeks": None},
        )
        assert result.status_code == 200 and len(calls) == 1
        summary = result.json()["summary_text"]
        assert 0 < len(summary) <= limit and claim not in summary
        assert not find_unsafe_professional_claims(summary)
        assert filler.strip() in summary
        job = session_service.get(loop.game_id, owner).life_summary
        assert job.fallback and not job.checkpoints


@pytest.mark.parametrize("days", [4, 5])
def test_the_summary_guard_uses_the_same_whitespace_measure_as_excerpt_selection(client, days):
    pairs = [
        ("Mara found a letter under the old wooden counter at closing time.",
         "She set it aside and waited until the shop was quiet."),
        ("A parcel arrived at the shop with no return address on the back.",
         "She took a picture of the label and called the sender."),
        ("An old friend brought a book wrapped in a sheet of brown paper.",
         "Mara turned each page and looked for a familiar hand."),
        ("The train reached the village as rain began to fall on the roof.",
         "Mara took a taxi to the cottage by the old stone wall."),
        ("An envelope was tucked in the frame of the family photograph.",
         "She asked her brother to help her open the silver clasp."),
    ][:days]
    with _history("en", "") as (loop, calls, headers, _):
        loop.player_state.day_history = [
            {"day_index": i, "event_description": story, "choice": action}
            for i, (story, action) in enumerate(pairs)
        ]
        loop.player_state.timeline = build_daily_timeline(start_date="2026-04-10", day_index=days)
        assert get_game_db().save_game_progress(loop.game_id, loop.player_state)
        result = client.post(
            f"/api/games/{loop.game_id}/summary", headers=headers, json={"weeks": None},
        )
        assert result.status_code == 200 and len(calls) == 1
        text = result.json()["summary_text"]
        assert len("".join(text.split())) <= 500 < len(text)
        assert sum(story in text and action in text for story, action in pairs) == 4
