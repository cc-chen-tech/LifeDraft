"""Story casting contracts, including persistence and real worker execution."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.api.routers.voice_reading import get_cast, preview_voice, update_cast
from src.api.schemas import (
    StoryCastUpdate,
    StoryVoiceReadingRequest,
    VoicePreviewRequest,
)
from src.database.models import Game, StoryCast, VoiceReadingJob
from src.services.story_cast import LABELS, PROFILES, assign, people
from src.services.story_dialogue import clips, resolve_unknown
from src.services.story_tts_provider import DeterministicTTSProvider
from src.services.story_voice_reading import (
    StoryVoiceReadingService,
    normalize_text_hash,
)
from src.services.story_voice_repository import StoryVoiceReadingRepository

pytestmark = pytest.mark.unit
STATE = dict(
    player_name="林远",
    age=26,
    character_settings={
        "gender": {"gender": "男"},
        "relationships": {
            "key_people": [
                dict(
                    name="陈建国",
                    age=46,
                    gender="男",
                    description="沉稳 威严",
                    relationship="父亲",
                ),
                dict(name="苏晴", age=24, gender="女", description="温柔"),
                dict(name="小满", age=7, gender="女"),
            ]
        },
    },
)
TEXT = "陈总问：“你想清楚了吗？”你回答：“想好了。”\n\n苏晴生气地说：“你疯了吗？”"
NARRATOR = LABELS["新闻女声"]


def test_split_and_aliases_and_safe_unknown():
    text = "陈叔对你说：“过来。”父亲笑道：“坐。”你说：“好。”门上写着“暂停营业”。“谁？”"
    cast = assign(people(STATE), [text], {}, NARRATOR)
    parts = cast["groups"][0]
    names = cast["voices"]
    assert "".join(x["text"] for x in parts) == text
    a, b, c, d, e = [p["speaker"] for p in parts if "quote" in p]
    assert a == b and names[a]["name"] == "陈建国"
    assert c == "hero" and d == "narrator" and e is None
    output = clips(cast, 0, NARRATOR, 1, {})
    assert "".join(p["text"] for p in output) == text
    assert output[-1]["voice"] == NARRATOR
    assert output[3]["emotion"] is None


@pytest.mark.parametrize(
    "reply", ['{"1":"hero","0":"hero"}', '{"1":"invented"}', "not json", '{"1":[]}']
)
def test_ai_can_only_assign_known_people_to_unresolved_quotes(reply):
    text = "苏晴问：“你怎么来了？”“想早点见你。”"
    plan = assign(people(STATE), [text], {}, NARRATOR)
    resolve_unknown(plan, SimpleNamespace(call=lambda **kw: reply))
    parts = plan["groups"][0]
    assert "".join(p["text"] for p in parts) == text
    assert plan["voices"][parts[1]["speaker"]]["name"] == "苏晴"
    assert parts[2]["speaker"] == ("hero" if reply.startswith('{"1":"hero"') else None)


def test_life_stage_replay_extras_and_age_guards():
    actors = {}
    text = ["小满喊：“好！”陈建国回答：“好。”服务员问：“需要什么？”"]

    def cast(years):
        plan = assign(people(STATE, years), text, actors, NARRATOR)
        return {v["name"]: v["voice"] for v in plan["voices"].values()}

    first = cast(0)
    assert first["陈建国"] == LABELS["沉稳高管"]
    assert PROFILES[first["小满"]].high <= 12
    assert len(set(first.values())) == len(first)
    assert not any(a["name"] == "服务员" for a in actors.values())
    assert cast(1) == first
    assert cast(20)["小满"] != first["小满"]
    assert cast(0)["小满"] == first["小满"]
    row = next(
        p
        for p in people({"characters": {"路明": {"age": 25, "mood_stability": 70}}}).values()
        if p["name"] == "路明"
    )
    assert row["age"] is None


class Recorder(DeterministicTTSProvider):
    def __init__(self):
        self.calls = []
        self.assembled = []

    def synthesize_scene(self, context, voice, speed, on_progress=None):
        self.calls.append((context["text"], voice, context["text_hash"]))
        return self.synthesize(context, voice, speed, on_progress)

    def assemble_scenes(self, paths, context, voice, speed, on_progress=None):
        self.assembled.append(paths)
        return self.synthesize(context, voice, speed, on_progress)


@pytest.fixture
def story(db_session, sample_user, monkeypatch):
    monkeypatch.setenv("STORY_TTS_DISABLE_NARRATION_PLAN_AI", "1")
    db = db_session
    game = Game(user_id=sample_user.user_id, initial_state=STATE)
    db.add(game)
    db.commit()
    uid, gid = sample_user.user_id, game.game_id
    assert get_cast(gid, uid, db) == dict(enabled=False, revision=0, actors=[])
    update_cast(gid, StoryCastUpdate(revision=0, enabled=True), uid, db)
    provider = Recorder()
    service = StoryVoiceReadingService(StoryVoiceReadingRepository(db), provider)

    def request(text=TEXT, source="current_story", revision=1, day=0):
        return StoryVoiceReadingRequest(
            context=dict(
                game_id=gid,
                week=1,
                round_number=1,
                stage="event",
                day_index=day,
                source_type=source,
                text=text,
                text_hash=normalize_text_hash(text),
            ),
            voice_id=NARRATOR,
            cast_revision=revision,
        )

    return db, uid, gid, service, provider, request


def test_imported_chapter_uses_original_cast_before_the_first_playable_day(story):
    from src.database.models import GameState
    from src.services.story_cast import prepare
    from src.services.story_import.archive import ARCHIVE_WEEK

    db, uid, gid, *_ = story
    game = db.get(Game, gid)
    game.initial_state = {**STATE, "prior_narrative": {"memory": "他还没离开故乡。"}}
    later = {**game.initial_state, "characters": {"未来同事": {"age": 42}}}
    db.add(GameState(game_id=gid, week=11, age=26, state_json=later))
    db.commit()
    context = dict(game_id=gid, week=ARCHIVE_WEEK, round_number=0, day_index=None,
                   stage="history", source_type="history_round")
    prepare(db, uid, context, ["林远说：“还来得及。”未来同事说：“没有。”"], NARRATOR, revision=1)
    actors = db.get(StoryCast, gid).actors
    identities = [actor["identity"] for actor in actors.values() if "identity" in actor]
    assert identities and all(item["years"] == 0 and item["since"] < 0 for item in identities)
    assert any(item["person"]["age"] == 26 for item in identities)
    assert "未来同事" not in str(identities)


def test_worker_renders_by_speaker_and_reuses_only_matching_clips(story):
    db, uid, gid, service, provider, request = story

    def run(req):
        response = service.request_reading(uid, req)
        db.commit()
        final = service.process_job(uid, response.job_id)
        assert final.status == "ready", db.get(VoiceReadingJob, response.job_id).error_message
        assert len(final.segments) == 2
        return final

    first = run(request())
    assert "".join(t for t, _, _ in provider.calls) == TEXT.replace("\n\n", "")
    assert len(set(v for _, v, _ in provider.calls)) == 4
    assert len(provider.assembled[-1]) == 2
    assert run(request(source="history_round")).job_id == first.job_id
    actors = get_cast(gid, uid, db)["actors"]
    father = next(a for a in actors if a["name"] == "陈建国")
    assert not any(a["name"] == "小满" for a in actors)
    update_cast(
        gid,
        StoryCastUpdate(revision=1, actor_id=father["id"], voice_id=LABELS["温润男声"]),
        uid,
        db,
    )
    before = provider.calls[:]
    provider.calls.clear()
    second = run(request(revision=2))
    assert first.audio_url != second.audio_url
    assert [i for i, (a, b) in enumerate(zip(before, provider.calls)) if a != b] == [1]
    assert provider.calls[1][1] == LABELS["温润男声"]
    update_cast(gid, StoryCastUpdate(revision=2, actor_id=father["id"]), uid, db)
    assert run(request(revision=3)).job_id == first.job_id
    assert service.request_reading(uid, request(revision=None)).job_id != first.job_id


def test_prefetch_cast_is_private_until_read(story):
    db, uid, gid, service, _, request = story
    job = service.request_recommended_prefetch(
        uid, request(source="recommended_prefetch"), projected=STATE
    )
    db.commit()
    assert not db.get(StoryCast, gid).actors
    assert service.process_job(uid, job.job_id).status == "ready"
    assert not get_cast(gid, uid, db)["actors"]
    assert service.request_reading(uid, request()).job_id == job.job_id
    assert len(get_cast(gid, uid, db)["actors"]) == 3


def test_current_cache_never_writes_cast_or_queues_work_until_confirmation(story, monkeypatch):
    from src.api.routers.voice_reading import lookup_current_recording

    db, uid, gid, service, provider, request = story
    monkeypatch.setattr("src.api.routers.voice_reading.get_service", lambda db: service)
    with pytest.raises(HTTPException) as missing:
        lookup_current_recording(request(), uid, db)
    assert missing.value.status_code == 404
    assert not provider.calls and db.query(VoiceReadingJob).count() == 0
    job = service.request_recommended_prefetch(
        uid, request(source="recommended_prefetch"), projected=STATE
    )
    db.commit()
    assert service.process_job(uid, job.job_id).status == "ready"
    version = db.get(StoryCast, gid).version
    chapter = request().model_copy(update={"include_progress": True})
    hit = lookup_current_recording(chapter, uid, db)
    assert hit.job_id == job.job_id and hit.audio_url and hit.progress is None
    for who, value, expected in [
        (uid + 1, chapter, 404),
        (uid, request(source="history_round"), 422),
        (uid, request(text=TEXT + "另一版。"), 404),
        (uid, request(revision=0), 409),
    ]:
        with pytest.raises(HTTPException) as error:
            lookup_current_recording(value, who, db)
        assert error.value.status_code == expected
    db.commit()
    row = db.get(StoryCast, gid)
    assert not row.actors and not row.dialogue and row.version == version
    assert db.query(VoiceReadingJob).count() == 1
    assert service.request_reading(uid, chapter).job_id == job.job_id
    assert len(get_cast(gid, uid, db)["actors"]) == 3


def test_history_cache_never_creates_a_job_or_records_unheard_cast(story, monkeypatch):
    db, uid, gid, service, provider, request = story
    monkeypatch.setattr("src.services.story_voice_design.allowance", lambda db, user_id: 2)
    row = db.get(StoryCast, gid)
    row.design_limit = 2
    db.commit()
    version = row.version
    with pytest.raises(HTTPException) as missing:
        service.lookup_history_cast(uid, request(source="history_round"))
    assert missing.value.status_code == 404
    db.commit()
    assert not row.actors and not row.dialogue and row.version == version
    assert db.query(VoiceReadingJob).count() == 0
    assert not provider.calls
    # The same request can only create a design plan on actual chapter entry.
    actual = service.request_reading(uid, request(source="history_round"))
    assert db.get(VoiceReadingJob, actual.job_id).context_json.get("design_request")


@pytest.mark.parametrize("design_limit", [0, 2])
def test_history_cache_only_reuses_owned_ready_recordings_with_matching_cast(story, monkeypatch, design_limit):
    from src.api.routers.voice_reading import lookup_history_cast

    db, uid, gid, service, provider, request = story
    monkeypatch.setattr("src.api.routers.voice_reading.get_service", lambda db: service)
    monkeypatch.setattr("src.services.story_voice_design.allowance", lambda db, user_id: 2)
    db.get(StoryCast, gid).design_limit = design_limit
    db.commit()
    chapter = request(source="history_round")
    job = service.request_reading(uid, chapter)
    db.commit()
    with pytest.raises(HTTPException) as pending:
        lookup_history_cast(chapter, uid, db)
    assert pending.value.status_code == 404
    final = service.process_job(uid, job.job_id)
    assert final.status == "ready"
    provider.assembled.clear()
    provider.calls.clear()
    version = db.get(StoryCast, gid).version
    cached = lookup_history_cast(chapter, uid, db)
    assert cached.job_id == job.job_id and cached.audio_url == final.audio_url
    for who, value, expected in [
        (uid + 1, chapter, 404),
        (uid, request(), 422),
        (uid, request(source="history_round", revision=None), 422),
        (uid, request(source="history_round", revision=0), 409),
        (uid, request(text=TEXT + "天亮了。", source="history_round"), 404),
    ]:
        with pytest.raises(HTTPException) as error:
            lookup_history_cast(value, who, db)
        assert error.value.status_code == expected
    db.commit()
    assert db.get(StoryCast, gid).version == version
    assert db.query(VoiceReadingJob).count() == 1
    assert not provider.calls and not provider.assembled


def test_ownership_preview_and_stale_setting(story, monkeypatch):
    db, uid, gid, service, provider, request = story
    service.request_reading(uid, request())
    db.commit()
    with pytest.raises(HTTPException) as denied:
        get_cast(gid, uid + 1, db)
    assert denied.value.status_code == 404
    with pytest.raises(HTTPException) as stale:
        service.request_reading(uid, request(revision=0))
    assert stale.value.status_code == 409
    actor = get_cast(gid, uid, db)["actors"][0]
    with pytest.raises(HTTPException):
        update_cast(
            gid,
            StoryCastUpdate(revision=1, actor_id=actor["id"], voice_id="invalid"),
            uid,
            db,
        )
    monkeypatch.setattr("src.api.routers.voice_reading.get_service", lambda db: service)
    preview_voice(
        VoicePreviewRequest(voice_id=NARRATOR, game_id=gid, actor_id=actor["id"]),
        uid,
        db,
    )
    assert provider.calls[-1][0] == actor["sample"]


def test_postposed_speaker_interrupts_own_line_and_aliases_share_identity():
    text = "“你怎么来了？”苏晴有些惊讶地看着你，“不是说明天才回来吗？”"
    roster = people(
        {
            **STATE,
            "characters": {"小晴": {"age": 24}},
            "continuity_ledger": {"immutable_identities": {"苏晴": {"aliases": ["小晴"]}}},
        }
    )
    assert len(roster) == 4
    plan = assign(roster, [text, "小晴说：“再见。”"], {}, NARRATOR)
    keys = [q["speaker"] for g in plan["groups"] for q in g if "quote" in q]
    assert len(set(keys)) == 1 and plan["voices"][keys[0]]["name"] == "苏晴"


def test_ai_only_dialogue_appears_after_worker_resolution(story, monkeypatch):
    db, uid, gid, service, _, request = story

    def resolve(plan):
        plan["groups"][0][0]["speaker"] = "hero"

    monkeypatch.setattr("src.services.story_cast_render.resolve_unknown", resolve)
    job = service.request_reading(uid, request(text="“嗯。”"))
    db.commit()
    assert not get_cast(gid, uid, db)["actors"]
    assert service.process_job(uid, job.job_id).status == "ready"
    assert get_cast(gid, uid, db)["actors"][0]["sample"] == "“嗯。”"


def test_real_mp3_cache_only_resynthesizes_changed_speaker(story, tmp_path):
    import shutil
    import subprocess

    from src.services.minimax_config import MiniMaxConfig
    from src.services.minimax_story_tts_provider import MiniMaxTTSProvider

    if not shutil.which("ffmpeg"):
        pytest.skip("requires ffmpeg")
    db, uid, gid, service, _, request = story
    source = tmp_path / "fixture.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=660:sample_rate=32000:duration=0.25",
            str(source),
        ],
        check=True,
        timeout=10,
    )
    calls = []
    pitches = []

    def write_clip(payload, output_path, on_progress):
        pitches.append(payload["voice_setting"]["pitch"])
        calls.append(payload["text"])
        output_path.write_bytes(source.read_bytes())

    provider = MiniMaxTTSProvider(
        config=MiniMaxConfig.from_env(env={"MINIMAX_API_KEY": "test"}, voice_asset_dir=tmp_path)
    )
    provider.websocket_client = SimpleNamespace(synthesize_to_file=write_clip)
    service.provider = provider

    def render(rev):
        job = service.request_reading(uid, request(revision=rev))
        db.commit()
        result = service.process_job(uid, job.job_id)
        assert result.status == "ready", db.get(VoiceReadingJob, job.job_id).error_message
        assert provider.is_valid_cached_asset(result.audio_url)
        assert result.segments[0].end_ms == result.segments[1].start_ms
        assert result.segments[-1].end_ms <= result.duration_ms
        return result

    first = render(1)
    assert len(calls) == 6
    # A ready database row must not make a deleted chapter URL permanent.
    (tmp_path / first.audio_url.split("/")[-1]).unlink()
    retry = service.request_reading(uid, request())
    assert retry.status == "queued" and not retry.audio_url
    db.commit()
    recovered = service.process_job(uid, retry.job_id)
    assert recovered.status == "ready" and provider.is_valid_cached_asset(recovered.audio_url)
    assert len(calls) == 6
    actor = next(a for a in get_cast(gid, uid, db)["actors"] if a["name"] == "苏晴")
    update_cast(
        gid, StoryCastUpdate(revision=1, actor_id=actor["id"], voice_id=LABELS["温暖闺蜜"]), uid, db
    )
    calls.clear()
    second = render(2)
    assert first.audio_url != second.audio_url
    assert calls == ["“你疯了吗？”"]
    game = db.get(Game, gid)
    game.initial_state = {**STATE, "characters": {"小雨": {"age": 7, "gender": "女"}}}
    db.commit()
    calls.clear()
    pitches.clear()
    twins = service.request_reading(uid, request(text="小雨说：“好。”小满说：“好。”", revision=2))
    db.commit()
    assert service.process_job(uid, twins.job_id).status == "ready"
    assert sorted(p for t, p in zip(calls, pitches) if t == "“好。”") == [0, 2]


def test_age_ranges_and_cross_chapter_stability():
    actors = {}
    for desc in ("四十多岁，温和儒雅", "40多岁，温和儒雅"):
        state = {"characters": {"何川": {"description": desc, "gender": "男"}}}
        roster = people(state)
        plan = assign(roster, ["何川说：“好。”"], actors, NARRATOR)
        key = plan["groups"][0][1]["speaker"]
        assert PROFILES[plan["voices"][key]["voice"]].low >= 29
        assert actors[key]["age"] is None
    text = ["苏晴说：“好。”"]
    first = assign(people(STATE), text, actors, NARRATOR)
    later = assign(people(STATE, years=6), text, actors, NARRATOR)
    key = first["groups"][0][1]["speaker"]
    assert first["voices"][key] == later["voices"][key]


def test_legacy_relationship_name_uses_age_from_text_then_keeps_voice():
    actors = {}
    state = {"relationships": {"小满": 50}}
    first = assign(people(state), ["7岁的小满说：“你好！”"], actors, NARRATOR)
    key = first["groups"][0][1]["speaker"]
    assert PROFILES[first["voices"][key]["voice"]].high == 12
    later = assign(people(state), ["小满问：“明天呢？”"], actors, NARRATOR)
    assert later["voices"][key] == first["voices"][key]


@pytest.mark.parametrize(
    "line,expected",
    [
        ("陈建国看了你一眼，低声说：“你想清楚了吗？”", "陈建国"),
        ("苏晴拉住你的手，低声说：“别走。”", "苏晴"),
        ("你拉住苏晴的手，问：“怎么了？”", "林远"),
        ("陈建国回过头，你说：“我决定了。”", "林远"),
    ],
)
def test_subject_before_action_is_speaker(line, expected):
    plan = assign(people(STATE), [line], {}, NARRATOR)
    key = plan["groups"][0][-1]["speaker"]
    assert plan["voices"][key]["name"] == expected


def test_switching_narrator_cannot_replace_a_saved_actor():
    actors = {}

    def cast(voice):
        plan = assign(people(STATE), ["陈建国说：“好。”"], actors, voice)
        return plan["voices"][plan["groups"][0][1]["speaker"]]

    first = cast(NARRATOR)
    assert cast(first["voice"])["voice"] == first["voice"]
    assert cast(NARRATOR) == first


def test_limited_child_pool_has_stable_distinct_delivery_and_preview(story, monkeypatch):
    db, uid, gid, service, provider, request = story
    game = db.get(Game, gid)
    game.initial_state = {**STATE, "characters": {"小雨": {"age": 7, "gender": "女"}}}
    db.commit()
    text = "小满问：“走！”小雨答：“走！”"
    job = service.request_reading(uid, request(text=text))
    db.commit()
    plan = db.get(VoiceReadingJob, job.job_id).context_json["cast_plan"]
    lines = [c for c in clips(plan, 0, NARRATOR, 1, {}) if c["text"] == "“走！”"]
    assert len(lines) == 2
    assert {c["voice"] for c in lines} == {LABELS["萌萌女童"]}
    assert len({c.get("pitch", 0) for c in lines}) == 2
    assert service.process_job(uid, job.job_id).status == "ready"
    assert len({key for line, _, key in provider.calls if line == "“走！”"}) == 2
    monkeypatch.setattr("src.api.routers.voice_reading.get_service", lambda db: service)
    samples = []
    for actor in get_cast(gid, uid, db)["actors"]:
        response = preview_voice(
            VoicePreviewRequest(voice_id=actor["voice_id"], game_id=gid, actor_id=actor["id"]),
            uid,
            db,
        )
        samples.append(response.audio_url)
        solo = service.request_reading(uid, request(text=actor["name"] + "说：“走！”"))
        db.commit()
        solo_plan = db.get(VoiceReadingJob, solo.job_id).context_json["cast_plan"]
        assert solo_plan["voices"][actor["id"]] == plan["voices"][actor["id"]]
    assert len(set(samples)) == 2


def test_deleted_game_cannot_leak_cast_or_receive_old_jobs(story, monkeypatch):
    db, uid, gid, service, _, request = story
    original = service.request_reading(uid, request(text="“旧存档台词。”"))
    db.commit()
    db.delete(db.get(Game, gid))
    db.commit()
    assert db.get(StoryCast, gid) is None
    db.add(Game(game_id=gid, user_id=uid, initial_state=STATE))
    db.commit()
    update_cast(gid, StoryCastUpdate(revision=0, enabled=True), uid, db)
    fresh = service.request_reading(uid, request(text="“旧存档台词。”"))
    db.commit()
    assert fresh.job_id != original.job_id

    def resolve(plan):
        plan["groups"][0][0]["speaker"] = "hero"

    monkeypatch.setattr("src.services.story_cast_render.resolve_unknown", resolve)
    assert service.process_job(uid, original.job_id).status == "ready"
    assert get_cast(gid, uid, db)["actors"] == []


def test_history_uses_day_snapshot_and_retains_known_cast_after_pruning(story):
    from src.database.models import GameState

    db, uid, gid, service, _, request = story
    state = GameState(
        game_id=gid,
        week=1,
        age=26,
        state_json={
            "timeline": {"day_index": 5},
            "characters": {"晓晓": {"age": 7, "gender": "女"}},
        },
    )
    db.add(state)
    db.commit()

    def voices(day, text, revision=1):
        job = service.request_reading(
            uid, request(day=day, text=text, source="history_round", revision=revision)
        )
        db.commit()
        return {
            v["name"]: v["voice"]
            for v in db.get(VoiceReadingJob, job.job_id)
            .context_json["cast_plan"]["voices"]
            .values()
        }

    voice = voices(5, "晓晓说：“今天。”")["晓晓"]
    assert "晓晓" not in voices(2, "晓晓说：“过去。”")
    db.delete(state)
    db.commit()
    assert voices(6, "晓晓说：“明天。”")["晓晓"] == voice
    actor = next(a for a in get_cast(gid, uid, db)["actors"] if a["name"] == "晓晓")
    manual = LABELS["温柔学姐"]
    update_cast(gid, StoryCastUpdate(revision=1, actor_id=actor["id"], voice_id=manual), uid, db)
    assert voices(5, "晓晓说：“今天。”", revision=2)["晓晓"] == manual


@pytest.mark.parametrize(
    "role,desc,sex",
    [
        ("父亲", "照顾7岁的女儿", "男"),
        ("母亲", "儿子今年15岁，父亲也住在家里", "女"),
        ("父亲", "有个四十多岁的姐姐", "男"),
    ],
)
def test_relatives_are_not_the_actors_age_or_gender(role, desc, sex):
    person = next(
        p
        for p in people(
            {"characters": {"周明": {"relationship": role, "description": desc}}}
        ).values()
        if p["name"] == "周明"
    )
    assert person["gender"] == sex
    assert 40 <= person["age"] < 60
    assert not person["known_age"]


def test_formal_read_joins_pending_prefetch_with_ai_dialogue(story, monkeypatch):
    db, uid, gid, service, _, request = story
    text = "“等一下。”"
    job = service.request_recommended_prefetch(
        uid, request(text=text, source="recommended_prefetch"), projected=STATE
    )
    db.commit()
    assert service.request_reading(uid, request(text=text)).job_id == job.job_id
    db.commit()

    def resolve(plan):
        plan["groups"][0][0]["speaker"] = "hero"

    monkeypatch.setattr("src.services.story_cast_render.resolve_unknown", resolve)
    assert service.process_job(uid, job.job_id).status == "ready"
    assert get_cast(gid, uid, db)["actors"][0]["sample"] == text


def test_changing_speed_keeps_confirmed_speaker(story, monkeypatch):
    db, uid, _, service, _, request = story
    attempts = []

    def resolve(plan):
        attempts.append(True)
        plan["groups"][0][0]["speaker"] = "hero"

    monkeypatch.setattr("src.services.story_cast_render.resolve_unknown", resolve)
    for speed in (1.0, 1.2):
        req = request(text="“等一下。”")
        req.speed = speed
        job = service.request_reading(uid, req)
        db.commit()
        assert service.process_job(uid, job.job_id).status == "ready"
        plan = db.get(VoiceReadingJob, job.job_id).context_json["cast_plan"]
        assert plan["groups"][0][0]["speaker"] == "hero"
    assert len(attempts) == 1


def test_nonspeech_and_leading_punctuation_preserve_the_original_text():
    plan = assign(people(STATE), ["你知道“北方”是什么意思。", "——“先走。”苏晴说道。"], {}, NARRATOR)
    assert not plan["groups"][0][1]["speaker"]
    parts = clips(plan, 1, NARRATOR, 1.0, {})
    assert parts[0]["text"] == "——“先走。”"
    assert parts[0]["voice"] != NARRATOR
    assert "".join(p["text"] for p in parts) == "——“先走。”苏晴说道。"


@pytest.mark.parametrize(
    "intro",
    [
        "他拿出红笔写了个",
        "你低头望着刚才写上去的",
        "她又追了一条文字：",
        "屏幕上被判定为",
        "她把这句话写在纸上：",
        "文件的最后一行写着：",
    ],
)
def test_written_quote_never_becomes_dialogue(intro):
    text = "陈建国说：“你看。”" + intro + "“合格”。"
    plan = assign(people(STATE), [text], {}, NARRATOR)
    resolve_unknown(plan, SimpleNamespace(call=lambda **kw: '{"1":"hero"}'))
    assert [p["speaker"] for p in plan["groups"][0] if "quote" in p][-1] == "narrator"
    assert "".join(p["text"] for p in clips(plan, 0, NARRATOR, 1, {})) == text


def test_recalled_direct_speech_is_distinct_from_quoted_words():
    text = "你想起昨天和苏晴争到深夜，她说“明天就走”，你回答“那我也去”。你想起她那句“明天就走”。"
    roster = people(STATE)
    su = next(k for k, p in roster.items() if p["name"] == "苏晴")
    plan = assign(roster, [text], {}, NARRATOR)
    resolve_unknown(plan, SimpleNamespace(call=lambda **kw: '{"0":"' + su + '","2":"hero"}'))
    assert [p["speaker"] for p in plan["groups"][0] if "quote" in p] == [su, "hero", "narrator"]


def test_speaker_followed_by_voice_and_direct_speech_after_message():
    plan = assign(
        people(STATE),
        ["“等一等。”苏晴的声音从后面传来。", "你放下手机看了看短信，陈建国问：“怎么了？”"],
        {},
        NARRATOR,
    )
    assert [
        plan["voices"][p["speaker"]]["name"]
        for group in plan["groups"]
        for p in group
        if "quote" in p
    ] == ["苏晴", "陈建国"]


def test_phone_recipient_is_not_the_speaker():
    plan = assign(people(STATE), ["你拨通陈建国的电话，只说了一句：“我到了。”"], {}, NARRATOR)
    assert plan["groups"][0][-1]["speaker"] == "hero"


def test_action_clauses_are_not_thoughts_or_labels():
    text = [
        "陈建国把钥匙塞进你手心里，“拿好了。”",
        "苏晴摸出一张纸，上面写着电话号码，“记得打给我。”",
        "苏晴忽然想起一件事：“谁拿了钥匙？”",
        "苏晴想起她那句话：“不要忘了我。”",
        "苏晴心里说：“我不会忘记。”",
    ]
    plan = assign(people(STATE), text, {}, NARRATOR)
    assert [g[-1]["speaker"] == "narrator" for g in plan["groups"]] == [
        False,
        False,
        False,
        True,
        True,
    ]


def test_offscreen_voice_and_listener_do_not_steal_lines():
    plan = assign(
        people(STATE),
        [
            "你正要开口，楼上传来苏晴的声音：“等我！”",
            "她见陈建国进来，放下书，低声道：“快坐。”",
        ],
        {},
        NARRATOR,
    )
    key = plan["groups"][0][-1]["speaker"]
    assert plan["voices"][key]["name"] == "苏晴"
    assert plan["groups"][1][-1]["speaker"] is None


def test_text_exchange_stays_narration_but_audio_message_can_be_spoken():
    plan = assign(
        people(STATE),
        [
            "你打开对话框，找到昨天苏晴发来的那句“下周见”。",
            "你打了几个字，发过去一句：“几点？”",
            "消息发出去不久，手机震了一下。苏晴回得很快：“周一九点。”",
            "苏晴发来一条语音：“明天聊。”",
        ],
        {},
        NARRATOR,
    )
    assert [g[-1]["speaker"] == "narrator" for g in plan["groups"]] == [True, True, True, False]


def test_a_new_speaker_can_interrupt_a_pending_response():
    plan = assign(people(STATE), ["你正要开口，却见苏晴上前一步，笑道：“我来吧。”"], {}, NARRATOR)
    assert plan["voices"][plan["groups"][0][-1]["speaker"]]["name"] == "苏晴"


@pytest.mark.parametrize("action", ["又看了看苏晴", "目光落在苏晴脸上"])
def test_gaze_does_not_assign_dialogue_to_listener(action):
    plan = assign(people(STATE), [f"陈建国沉默片刻，{action}，低声道：“我知道了。”"], {}, NARRATOR)
    assert plan["voices"][plan["groups"][0][-1]["speaker"]]["name"] == "陈建国"


def test_same_speaker_reading_aloud_continues_after_ai_attribution():
    roster = people(STATE)
    su = next(k for k, p in roster.items() if p["name"] == "苏晴")
    plan = assign(
        roster, ["苏晴走进来。“收到信了。”她说着，打开信封，念道：“一切顺利。”"], {}, NARRATOR
    )
    resolve_unknown(plan, SimpleNamespace(call=lambda **kw: '{"0":"' + su + '","1":"hero"}'))
    assert [p["speaker"] for p in plan["groups"][0] if "quote" in p] == [su, su]


def test_resolver_can_decline_an_unlisted_speaker_and_keep_narration(story, monkeypatch):
    import json
    import src.services.story_cast_render as renderer

    calls = []

    def classify(**kw):
        names = json.loads(kw["user_prompt"])["人物"]
        calls.append(names)
        return '{"0":"narrator"}'

    db, uid, gid, service, _, request = story
    monkeypatch.setattr(
        renderer,
        "resolve_unknown",
        lambda plan: resolve_unknown(plan, SimpleNamespace(call=classify)),
    )
    for rate in (1.0, 1.25):
        req = request(text="雾中响起一个陌生的声音：“慢着。”")
        req.speed = rate
        job = service.request_reading(uid, req)
        db.commit()
        assert service.process_job(uid, job.job_id).status == "ready"
        plan = db.get(VoiceReadingJob, job.job_id).context_json["cast_plan"]
        assert plan["groups"][0][-1]["speaker"] == "narrator"
    assert len(calls) == 1 and "narrator" in calls[0]
    assert get_cast(gid, uid, db)["actors"] == []


def test_older_temporary_role_does_not_displace_a_known_actor():
    text = "老师傅问：“有人吗？”"
    plan = assign(people(STATE), [text], {}, NARRATOR)
    speaker = plan["groups"][0][-1]["speaker"]
    assert speaker == "extra:老师傅"
    profile = PROFILES[plan["voices"][speaker]["voice"]]
    assert profile.low <= 55 <= profile.high
    saved = {**STATE, "characters": {"老吴": {"aliases": ["老师傅"], "age": 58, "gender": "男"}}}
    plan = assign(people(saved), [text], {}, NARRATOR)
    key = plan["groups"][0][-1]["speaker"]
    assert plan["voices"][key]["name"] == "老吴"


@pytest.mark.parametrize(
    "action",
    [
        "看了一眼小满与苏晴，低声道",
        "目光扫过小满和苏晴，低声道",
        "把材料递还给苏晴",
        "对身旁的苏晴道",
        "见了苏晴，拱手道",
    ],
)
def test_pronoun_subject_does_not_give_listeners_its_lines(action):
    plan = assign(people(STATE), [f"他{action}：“慢着。”"], {}, NARRATOR)
    assert plan["groups"][0][-1]["speaker"] is None


def test_written_draft_and_quoted_note_are_not_dialogue():
    plan = assign(
        people(STATE),
        [
            "苏晴把想法写在纸上，最后定成一句：“明天见。”",
            "陈建国讲到附注里那句“明天见”时停了下来。",
        ],
        {},
        NARRATOR,
    )
    assert [p["speaker"] for g in plan["groups"] for p in g if "quote" in p] == ["narrator"] * 2


def test_action_before_colon_can_establish_the_speaker():
    plan = assign(
        people(STATE),
        [
            "苏晴点了点头，从口袋中取出一张纸，递到陈建国面前：“给您。”",
            "陈建国神色一凛，手中的笔在桌上一顿，匆匆拿起一张报纸，将它放在身前：“怎么回事？”",
            "苏晴点了点头，陈建国问：“你明白了吗？”",
        ],
        {},
        NARRATOR,
    )
    assert [plan["voices"][g[-1]["speaker"]]["name"] for g in plan["groups"]] == [
        "苏晴",
        "陈建国",
        "陈建国",
    ]


def test_an_interrupted_speaker_does_not_own_an_unidentified_voice():
    plan = assign(
        people(STATE),
        ["陈建国正要说话，却听身后那人影急声道：“慢着。”", "苏晴正要走，却听陈建国喊道：“等等。”"],
        {},
        NARRATOR,
    )
    assert plan["groups"][0][-1]["speaker"] is None
    assert plan["voices"][plan["groups"][1][-1]["speaker"]]["name"] == "陈建国"


def test_written_followups_and_forwarded_messages_keep_narration():
    plan = assign(
        people(STATE),
        [
            "苏晴写得简短，末尾加了一句：“可以吗？”手机屏幕亮了，陈建国回了两个字：“可以。”后面又追了一条：“明天见。”",
            "苏晴的回复很短：“好。”你把这条消息转给陈建国时，附了一句：“定了。”他回过来一个字：“行。”",
        ],
        {},
        NARRATOR,
    )
    assert [p["speaker"] for g in plan["groups"] for p in g if "quote" in p] == ["narrator"] * 6


def test_postposed_tag_ends_before_the_next_speakers_intro():
    plan = assign(people(STATE), ["“走吗？”苏晴问。陈建国看了看表，说：“再等等。”"], {}, NARRATOR)
    names = [plan["voices"][p["speaker"]]["name"] for p in plan["groups"][0] if "quote" in p]
    assert names == ["苏晴", "陈建国"]


def test_context_resolver_can_only_use_unambiguous_roster_names_or_ids():
    plan = assign(people(STATE), ["苏晴和陈建国停下脚步。“慢点。”“等等。”“好。”"], {}, NARRATOR)
    resolve_unknown(plan, SimpleNamespace(call=lambda **kw: '{"0":"苏晴","1":"陌生人","2":"陈"}'))
    first, second, third = [p for p in plan["groups"][0] if "quote" in p]
    assert plan["voices"][first["speaker"]]["name"] == "苏晴"
    assert not second["speaker"] and not third["speaker"]
    plan["voices"]["duplicate"] = dict(plan["voices"][first["speaker"]])
    resolve_unknown(plan, SimpleNamespace(call=lambda **kw: '{"1":"苏晴"}'))
    assert not second["speaker"]


@pytest.mark.parametrize("action", ["掀开帘子", "转过身去", "的语音从腕表传来", "停住脚步"])
def test_short_action_or_recording_before_direct_speech(action):
    plan = assign(people(STATE), [f"苏晴{action}：“请进。”陈建国答：“好。”"], {}, NARRATOR)
    assert plan["voices"][plan["groups"][0][1]["speaker"]]["name"] == "苏晴"


def test_inscription_and_trailing_speech_in_the_same_sentence():
    plan = assign(people(STATE), ["苏晴指着账本上的“已付”二字，问道：“钱呢？”"], {}, NARRATOR)
    assert plan["groups"][0][1]["speaker"] == "narrator"


def test_direct_reply_uses_gender_only_when_both_participants_are_clear():
    plan = assign(
        people(STATE),
        [
            "陈建国看着苏晴，轻声道：“走吧。”她问：“现在？”",
            "小满看着苏晴，轻声道：“走吧。”她问：“现在？”",
        ],
        {},
        NARRATOR,
    )
    assert plan["voices"][plan["groups"][0][-1]["speaker"]]["name"] == "苏晴"
    assert not plan["groups"][1][-1]["speaker"]


@pytest.mark.parametrize(
    ("text", "emotions"),
    [
        ("“出门吗？”苏晴问。陈建国欢呼道：“走。”", [None, "happy"]),
        ("“走吧。”苏晴兴奋地喊。陈建国回答：“好。”", ["happy", None]),
    ],
)
def test_postposed_delivery_stops_at_the_next_sentence(text, emotions):
    plan = assign(people(STATE), [text], {}, NARRATOR)
    spoken = clips(plan, 0, NARRATOR, 1, {})
    assert [p["emotion"] for p in spoken if p["voice"] != NARRATOR] == emotions


def test_senior_cast_respects_identity_instead_of_defaulting_to_comedy():
    def choose(name, **data):
        state = {"characters": {name: dict(gender="男", age=69, **data)}}
        plan = assign(people(state), [f"{name}说：“明天见。”"], {}, NARRATOR)
        return next(a["voice"] for a in plan["voices"].values() if a["name"] == name)

    assert choose("外公") == LABELS["温润男声"]
    assert choose("管家") == LABELS["沉稳高管"]
    assert choose("周伯", personality="幽默风趣") == LABELS["搞笑大爷"]
    assert choose("老校长", personality="温和亲切") == LABELS["温润男声"]


def test_cast_uses_style_as_a_hint_and_keeps_existing_and_manual_choices():
    def choose(style, actors, **settings):
        state = dict(
            player_name="江明",
            character_settings=dict(gender="男", age=48, **settings),
            narrative_style_id=style,
        )
        return assign(people(state), ["江明问：“到了吗？”"], actors, NARRATOR)["voices"]["hero"]

    cast = {}
    general = choose("chinese_classic_saga", cast)
    assert general["voice"] == LABELS["沉稳高管"]
    assert choose("childrens_literature", {})["voice"] == LABELS["温润男声"]
    assert choose("childrens_literature", cast) == general
    assert choose("childrens_literature", {}, occupation="舰长") == general
    assert (
        choose("chinese_classic_saga", {}, traits=["温和", "亲切"])["voice"] == LABELS["温润男声"]
    )
    cast["hero"]["manual"] = LABELS["电台男主播"]
    assert choose("chinese_classic_saga", cast)["voice"] == LABELS["电台男主播"]


def test_offstage_actor_cannot_force_a_bad_cast_or_a_broadcast_voice():
    state = {"characters": {"林叔": dict(age=48, gender="男", personality="温和亲切")}}
    actors = {"absent": {"voice": LABELS["温润男声"]}}
    plan = assign(people(state), ["林叔说：“好。”"], actors, NARRATOR)
    actor = plan["voices"][plan["groups"][0][-1]["speaker"]]
    assert actor["voice"] == LABELS["温润男声"]
    assert actor["pitch"] != 0


@pytest.mark.parametrize(
    "text",
    [
        "苏晴低声说：“别怕，我在。”",
        "苏晴笑着问：“你怎么会在这里？”",
        "苏晴问：“生气了？我没有不开心。”",
        "苏晴冷笑道：“你真幽默。”",
    ],
)
def test_conversational_delivery_does_not_force_a_mood_from_keywords(text):
    plan = assign(people(STATE), [text], {}, NARRATOR)
    line = clips(plan, 0, NARRATOR, 1, {})[-1]
    assert line["emotion"] is None
    assert 0.97 <= line["speed"] <= 1.03


def test_broadcast_voices_are_not_generic_dialogue_defaults():
    from src.services.story_cast import candidates

    for age in (34, 49, 62, 81):
        p = dict(age=age, name="林川", gender="男", description="")
        options = candidates(p, set(), NARRATOR)
        assert options
        assert not set(options) & {LABELS[n] for n in ("播报男声", "电台男主播", "搞笑大爷")}


def test_cast_join_trims_only_the_silence_between_speakers(tmp_path):
    import shutil
    import subprocess

    from src.services.minimax_config import MiniMaxConfig
    from src.services.minimax_story_tts_provider import MiniMaxTTSProvider

    if not shutil.which("ffmpeg"):
        pytest.skip("requires ffmpeg")
    provider = MiniMaxTTSProvider(
        config=MiniMaxConfig.from_env(env={"MINIMAX_API_KEY": "test"}, voice_asset_dir=tmp_path)
    )
    # 400ms silence at both edges and a 400ms pause between the two tones.
    source = tmp_path / "line.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "aevalsrc='if(between(t,0.4,0.6)+between(t,1,1.2),0.2*sin(440*2*PI*t),0)':s=32000:d=1.6",
            str(source),
        ],
        check=True,
        timeout=10,
    )
    paths = [source.name, source.name]
    joined = provider.assemble_scenes(
        paths, dict(text_hash="paragraph", cast_join=True), NARRATOR, 1
    )
    assert 2550 <= joined.duration_ms <= 2720
    assert len(joined.paragraph_cues) == 1
    assert joined.paragraph_cues[0].end_ms == joined.duration_ms
    chapter = provider.assemble_scenes(paths, dict(text_hash="chapter"), NARRATOR, 1)
    assert chapter.duration_ms >= 3200
    assert len(chapter.paragraph_cues) == 2


def test_cast_balances_quiet_dialogue_including_single_line_paragraphs(tmp_path):
    import array
    import math
    import shutil
    import subprocess
    from src.services.minimax_config import MiniMaxConfig
    from src.services.minimax_story_tts_provider import MiniMaxTTSProvider
    from src.services.story_cast_render import render_scene

    if not shutil.which("ffmpeg"):
        pytest.skip("requires ffmpeg")
    provider = MiniMaxTTSProvider(
        config=MiniMaxConfig.from_env(env={"MINIMAX_API_KEY": "test"}, voice_asset_dir=tmp_path)
    )
    for name, amplitude in [("quiet", 0.032), ("normal", 0.16)]:
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"aevalsrc='{amplitude}*sin(440*2*PI*t)':s=32000:d=1",
                str(tmp_path / f"{name}.mp3"),
            ],
            check=True,
            timeout=10,
        )

    def levels(asset):
        pcm = subprocess.check_output(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-i",
                str(tmp_path / asset.storage_path.split("/")[-1]),
                "-ar",
                "16000",
                "-ac",
                "1",
                "-f",
                "s16le",
                "-",
            ],
            timeout=10,
        )
        samples = array.array("h", pcm)
        return [
            10 * math.log10(sum(x * x for x in samples[n + 3200 : n + 12800]) / 9600 / 32768**2)
            for n in range(0, len(samples) - 12800, 16000)
        ]

    mixed = provider.assemble_scenes(
        ["normal.mp3", "quiet.mp3"], dict(text_hash="mix", cast_join=True), NARRATOR, 1
    )
    a, b = levels(mixed)
    assert abs(a - b) < 2 and -25 < a < -17

    def synthesize(payload, output_path, on_progress):
        output_path.write_bytes((tmp_path / "quiet.mp3").read_bytes())

    provider.websocket_client = SimpleNamespace(synthesize_to_file=synthesize)
    single = render_scene(
        provider,
        dict(text="你好", text_hash="solo"),
        [dict(text="你好", voice=LABELS["温润男声"], speed=1)],
        NARRATOR,
        1,
        None,
    )
    assert abs(levels(single)[0] - a) < 2
    plain = provider.assemble_scenes(
        ["normal.mp3", "quiet.mp3"], dict(text_hash="plain"), NARRATOR, 1
    )
    assert levels(plain)[0] - levels(plain)[1] > 10


def test_sparse_cast_uses_speaking_style_without_guessing_an_age_or_recasting():
    state = dict(
        player_name="陆远",
        character_settings={"gender": "男"},
        characters={"林川": {"gender": "男"}, "齐岳": {"gender": "男"}},
    )
    actors = {}
    text = ["陆远问：“什么？”“喝水。”林川的声音从门外传来，不紧不慢。齐岳说：“好。”"]
    plan = assign(people(state), text, actors, NARRATOR)
    voices = {v["name"]: v["voice"] for v in plan["voices"].values()}
    assert voices["林川"] == LABELS["温润男声"]
    assert {voices["陆远"], voices["齐岳"]} == {LABELS["温润青年"], LABELS["真诚青年"]}
    assert all(p["age"] is None for p in actors.values())
    again = assign(people(state), ["林川急忙说：“快走！”"], actors, NARRATOR)
    assert (
        next(v for v in again["voices"].values() if v["name"] == "林川")["voice"] == voices["林川"]
    )


def test_voice_cues_respect_the_biography_age_and_quoted_mentions():
    def choose(text, **settings):
        state = dict(player_name="林川", character_settings={"gender": "男", **settings})
        return assign(people(state), [text], {}, NARRATOR)["voices"]["hero"]["voice"]

    assert choose("林川不紧不慢地说：“走吧。”") == LABELS["温润男声"]
    assert choose("他说：“林川不紧不慢地说了两句。”") == choose("林川说：“好。”")
    assert choose("林川不紧不慢地说：“好。”", age=9) in {LABELS["聪明男童"], LABELS["可爱男童"]}
    assert choose("林川不紧不慢地说：“好。”", traits=["冷静", "果断"]) == LABELS["精英青年音色"]
    assert choose("林川的声音低沉：“走。”") == LABELS["精英青年音色"]


def test_explicit_dialogue_tempo_stays_local_and_respects_selected_speed():
    plan = assign(people(STATE), ["苏晴急忙问：“慢点？”苏晴慢慢地说：“快走。”"], {}, NARRATOR)
    lines = clips(plan, 0, NARRATOR, 1.2, {})
    spoken = [line for line in lines if line["voice"] != NARRATOR]
    assert [line["speed"] for line in spoken] == [1.236, 1.164]
    assert all(line["emotion"] is None for line in spoken)
    assert all(line["speed"] == 1.2 for line in lines if line["voice"] == NARRATOR)
