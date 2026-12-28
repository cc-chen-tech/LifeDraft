"""Check the selected character sound at the actual synthesis boundary."""

from copy import deepcopy

import pytest

from src.api.routers.voice_reading import get_cast, preview_voice, update_cast
from src.api.schemas import StoryCastUpdate, VoicePreviewRequest
from src.database.models import StoryCast, VoiceReadingJob
from src.services.story_cast import LABELS, PROFILES, assign, people
from src.services.story_cast_render import render_plan
from tests.test_story_cast import NARRATOR, STATE, story  # noqa: F401

pytestmark = pytest.mark.unit


def casting(state, actors=None, years=0, narrator=NARRATOR):
    return assign(people(state, years), ["沈安问：“走吗？”林川答：“走。”"],
                  actors if actors is not None else {}, narrator)


def pair(a, b):
    return dict(player_name="周芸", character_settings={"gender": "女", "age": 28},
                characters={"沈安": dict(age=28, gender="男", description=a),
                            "林川": dict(age=28, gender="男", description=b)})


def actor(plan, name):
    return next(p for p in plan["voices"].values() if p["name"] == name)


def test_voice_lines_respond_to_biography_and_survive_recurring_and_historical_scenes():
    actors = {}
    low = "冷静果断，嗓音低沉，略有沙哑。"
    soft = "温和内敛，嗓音温润。"
    plan = casting(pair(low, soft), actors)
    deep, gentle = actor(plan, "沈安"), actor(plan, "林川")
    assert deep["voice"] == LABELS["精英青年音色"] and gentle["voice"] == LABELS["温润青年"]
    for line in (deep, gentle):
        assert line["blend"]["mix_voice_id"] != line["voice"]
        assert PROFILES[line["blend"]["mix_voice_id"]].gender == "男"
        assert 12 <= line["blend"]["mix_percent"] <= 40
    assert deep["pitch"] < gentle["pitch"]
    assert actor(casting(pair(soft, low)), "林川")["voice"] == deep["voice"]
    assert actor(casting(pair(soft, low), actors, years=4), "沈安") == deep
    older = actor(casting(pair(low, soft), actors, years=40), "沈安")
    assert older["voice"] != deep["voice"]
    assert actor(casting(pair(low, soft), actors), "沈安") == deep


def test_similar_people_get_distinct_reproducible_recipes_even_after_base_voices_run_out():
    group = ["方一", "方二", "方三", "方四", "方五", "方六", "方七", "方八", "方九", "方十"]
    state = {"characters": {n: dict(age=28, gender="男", description="温和内敛") for n in group}}
    def mix():
        result = assign(people(state), ["".join(n + "说：“走。”" for n in group)], {}, NARRATOR)
        return [(v["voice"], v["blend"]["mix_voice_id"], v["blend"]["mix_percent"], v["pitch"])
                for v in result["voices"].values() if v["name"] in group]
    voices = mix()
    assert len(set(voices)) == len(group)
    assert mix() == voices


def test_mix_never_crosses_narrator_dialogue_or_manual_override():
    text = '林川说：“重庆的银行开门了。”他点头。'
    roster = people(pair("冷静", "温和内敛"))
    actors = {}
    plan = assign(roster, [text], actors, NARRATOR)
    key = plan["groups"][0][1]["speaker"]
    other = "female-tianmei"

    def parts(cast):
        return render_plan({"cast_plan": deepcopy(cast),
                            "narration_plan": {"segments": [{}]},
                            "speech_controls": {"mix_voice_id": other, "mix_percent": 39,
                                                "pauses": [{"after": "银行", "ms": 420}]}}, NARRATOR, 1)[0][0]

    before, line, after = parts(plan)
    assert before["speech_controls"]["mix_voice_id"] == after["speech_controls"]["mix_voice_id"] == other
    controls = line["speech_controls"]
    assert controls["mix_voice_id"] != other
    assert controls["pauses"][0]["ms"] == 420 and len(controls["pronunciations"]) == 2
    assert "blend" not in line
    actors[key]["manual"] = plan["voices"][key]["voice"]
    manual = assign(roster, [text], actors, NARRATOR)
    assert "mix_voice_id" not in parts(manual)[1]["speech_controls"]
    actors[key]["manual"] = None
    assert parts(assign(roster, [text], actors, NARRATOR))[1] == line


def test_preview_and_real_dialogue_send_same_timbre_and_restore_after_manual(story, monkeypatch):
    db, uid, gid, service, provider, request = story
    monkeypatch.setattr("src.api.routers.voice_reading.get_service", lambda db: service)
    calls = []
    real = provider.synthesize_scene
    def capture(ctx, voice, speed, on_progress=None):
        calls.append((ctx, voice, speed))
        return real(ctx, voice, speed, on_progress)
    provider.synthesize_scene = capture
    job = service.request_reading(uid, request())
    db.commit()
    assert service.process_job(uid, job.job_id).status == "ready"
    role = next(p for p in get_cast(gid, uid, db)["actors"] if p["name"] == "苏晴")
    assert role["mix_voice_id"] and role["mix_percent"]
    spoken = next(call for call in calls if call[0]["text"] == role["sample"])
    preview = VoicePreviewRequest(voice_id=role["voice_id"], game_id=gid, actor_id=role["id"])
    preview_voice(preview, uid, db)
    assert calls[-1][0]["speech_controls"] == spoken[0]["speech_controls"]
    assert calls[-1][0]["pitch"] == spoken[0]["pitch"]
    assert calls[-1][1:] == spoken[1:]
    assert calls[-1][0]["speech_controls"]["mix_voice_id"] == role["mix_voice_id"]
    dry = preview_voice(VoicePreviewRequest(**preview.model_dump(exclude={"as_preset"}), as_preset=True), uid, db)
    assert not calls[-1][0].get("speech_controls", {}).get("mix_voice_id")
    assert dry.audio_url != preview_voice(preview, uid, db).audio_url
    change = dict(actor_id=role["id"], voice_id=role["voice_id"])
    update_cast(gid, StoryCastUpdate(revision=1, **change), uid, db)
    manual = service.request_reading(uid, request(revision=2))
    assert manual.job_id != job.job_id
    assert "blend" not in db.get(VoiceReadingJob, manual.job_id).context_json["cast_plan"]["voices"][role["id"]]
    update_cast(gid, StoryCastUpdate(revision=2, actor_id=role["id"]), uid, db)
    assert service.request_reading(uid, request(revision=3)).job_id == job.job_id
    assert db.get(StoryCast, gid).actors[role["id"]]["timbres"]


def test_limited_child_pool_never_borrows_an_adult_sound():
    plan = assign(people(STATE), ["小满说：“来了。”"], {}, NARRATOR)
    girl = actor(plan, "小满")
    assert girl["voice"] == LABELS["萌萌女童"]
    assert "blend" not in girl


def test_actor_preview_honors_saved_dictionary_and_pause_without_narrator_mix(story, monkeypatch):
    from src.services.narration_controls import SpeechControls
    db, uid, gid, service, provider, request = story
    settings = SpeechControls.model_validate({
        "mix_voice_id": "male-qn-badao", "mix_percent": 45,
        "pronunciations": [{"word": "单明", "pinyin": "shan4 ming2"}],
        "pauses": [{"after": "单明", "ms": 430}],
    })
    service.update_settings(uid, None, None, speech_controls=settings)
    service.request_reading(uid, request(text="苏晴说：“单明怎么还没到？”"))
    db.commit()
    role = next(p for p in get_cast(gid, uid, db)["actors"] if p["name"] == "苏晴")
    monkeypatch.setattr("src.api.routers.voice_reading.get_service", lambda db: service)
    settings_sent = []
    original = provider.synthesize_scene
    def capture(ctx, *args, **kwargs):
        settings_sent.append(ctx.get("speech_controls", {}))
        return original(ctx, *args, **kwargs)
    provider.synthesize_scene = capture
    preview_voice(VoicePreviewRequest(voice_id=role["voice_id"], game_id=gid, actor_id=role["id"]), uid, db)
    assert settings_sent[-1]["pronunciations"] == settings.model_dump()["pronunciations"]
    assert settings_sent[-1]["pauses"][0]["ms"] == 430
    assert settings_sent[-1]["mix_voice_id"] == role["mix_voice_id"] != "male-qn-badao"


def test_more_than_four_children_stay_distinct_without_adult_blends():
    names = ["小宁", "小清", "小静", "小笛", "小溪", "小雨", "小禾", "小河"]
    state = {"characters": {name: {"age": 8, "gender": "女"} for name in names}}
    paragraph = "".join(f"{n}说：“早上好。”" for n in names)
    actors = {}
    plan = assign(people(state), [paragraph], actors, NARRATOR)
    parts = render_plan({"cast_plan": plan, "narration_plan": {"segments": [{}]}}, NARRATOR, 1.0)[0][0]
    lines = [p for p in parts if p["text"] == "“早上好。”"]
    assert len(lines) == len(names)
    assert all(p["voice"] == LABELS["萌萌女童"] and not p.get("speech_controls") for p in lines)
    assert len({(p["pitch"], p["speed"]) for p in lines}) == len(lines)
    assert all(abs(p["pitch"]) <= 3 and 0.97 <= p["speed"] <= 1.03 for p in lines)


def test_first_real_line_uses_established_story_voice_traits_without_changing_known_speakers():
    state = pair("", "")
    actors = {}
    assign(people(state), ["沈安和林川望着码头。"], actors, NARRATOR)
    state["world_model_data"] = {"character_profiles": {
        "林川": {"speech_style": "语调低沉，咬字果断。", "behavioral_traits": ["冷静"], "evidence_count": 3},
        "沈安": {"speech_style": "声线温润，说话不紧不慢。", "behavioral_traits": ["温和"], "evidence_count": 2},
    }}
    plan = casting(state, actors)
    for name, color in (("林川", "低沉"), ("沈安", "温润")):
        key = next(k for k, actor_info in actors.items() if actor_info["name"] == name)
        assert actors[key]["timbres"]["young"]["color"] == color
        assert "speech_style" not in str(plan["voices"][key])
    state["world_model_data"]["character_profiles"]["沈安"]["speech_style"] = "清亮"
    assert casting(state, actors)["voices"] == plan["voices"]


def test_profile_does_not_override_explicit_voice_or_leak_to_unknown_roster():
    state = pair("", "")
    state["character_settings"]["voice_description"] = "声音清亮，语速明快"
    state["world_model_data"] = {"character_profiles": {
        "周芸": {"speech_style": "低沉", "evidence_count": 4},
        "沈安": {"speech_style": "明快", "evidence_count": 1},
        "未出场的人": {"speech_style": "低沉", "evidence_count": 4},
    }}
    roster = people(state)
    assert "清亮" in roster["hero"]["description"] and "低沉" not in roster["hero"]["description"]
    assert "明快" not in next(v["description"] for v in roster.values() if v["name"] == "沈安")
    assert len(roster) == 3
