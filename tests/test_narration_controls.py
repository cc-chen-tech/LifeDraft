"""Reader controls must survive the queue, provider protocol and physical caches."""

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.api.schemas import StoryVoiceReadingRequest, VoiceReadingSettingsUpdateRequest
from src.database.models import VoiceReadingJob
from src.services.minimax_config import MiniMaxConfig
from src.services.minimax_story_tts_provider import MiniMaxTTSProvider
from src.services.minimax_word_cues import scene_words
from src.services.story_voice_reading import StoryVoiceReadingService, normalize_text_hash
from src.services.story_voice_repository import StoryVoiceReadingRepository

pytestmark = [pytest.mark.unit]

STYLE = {
    "pronunciations": [{"word": "重庆", "pinyin": "chong2 qing4"}, {"word": "曾", "pinyin": "zeng1"}],
    "mix_voice_id": "female-tianmei",
    "mix_percent": 30,
    "pauses": [{"after": "银行", "ms": 420}],
}
VOICE = "female-chengshu"
TEXT = "重庆的银行关门了。"


def test_settings_round_trip_and_immutable_job_snapshot(db_session, sample_user, tmp_path):
    uid = int(sample_user.user_id)
    provider = MiniMaxTTSProvider(MiniMaxConfig.from_env(
        {"MINIMAX_E2E_LOCAL_AUDIO": "true"}, voice_asset_dir=tmp_path,
    ))
    service = StoryVoiceReadingService(StoryVoiceReadingRepository(db_session), provider)
    request = StoryVoiceReadingRequest(
        voice_id=VOICE,
        context=dict(text=TEXT, text_hash=normalize_text_hash(TEXT), source_type="current_story",
                     game_id=3, week=0, round_number=1, stage="event"),
    )
    baseline = service.request_reading(uid, request)
    settings = VoiceReadingSettingsUpdateRequest.model_validate({"speech_controls": STYLE})
    assert settings.model_dump().get("speech_controls") == STYLE
    service.update_settings(uid, VOICE, True, speech_controls=settings.speech_controls)
    service.update_settings(uid, None, None, selected_speed=1.25)
    db_session.commit()
    db_session.expire_all()
    assert service.get_settings(uid).speech_controls.model_dump() == STYLE
    job = service.request_reading(uid, request)
    assert job.job_id != baseline.job_id
    assert service.request_reading(uid, request).job_id == job.job_id
    controls = db_session.get(VoiceReadingJob, job.job_id).context_json["speech_controls"]
    assert controls["mix_percent"] == 30 and "曾" not in json.dumps(controls, ensure_ascii=False)
    changed = VoiceReadingSettingsUpdateRequest.model_validate({"speech_controls": {**STYLE, "mix_percent": 45}})
    service.update_settings(uid, None, None, speech_controls=changed.speech_controls)
    next_job = service.request_reading(uid, request)
    assert next_job.job_id != job.job_id
    db_session.commit()
    previous = service.process_job(uid, job.job_id)
    following = service.process_job(uid, next_job.job_id)
    assert previous.status == following.status == "ready"
    assert previous.audio_url != following.audio_url
    assert db_session.get(VoiceReadingJob, job.job_id).context_json["speech_controls"]["mix_percent"] == 30


@pytest.mark.parametrize("invalid", [
    {"mix_voice_id": "arbitrary-upload"}, {"mix_percent": 0}, {"mix_percent": 100},
    {"pronunciations": [{"word": "重庆", "pinyin": "chong2"}]},
    {"pronunciations": [{"word": "重庆", "pinyin": "chong2 <#3#>"}]},
    {"pronunciations": [STYLE["pronunciations"][0]] * 2},
    {"pauses": [{"after": "<#999#>", "ms": 100}]},
    {"pauses": [{"after": "好", "ms": 123}]},
    {"pauses": [{"after": "好", "ms": 100000}]},
    {"pauses": [{"after": "好", "ms": 100}] * 2},
])
def test_invalid_controls_rejected_before_spending_quota(invalid):
    with pytest.raises(ValidationError):
        VoiceReadingSettingsUpdateRequest.model_validate({"speech_controls": invalid})


def test_websocket_wire_payload_does_not_change_the_reader_text(tmp_path):
    provider = MiniMaxTTSProvider(MiniMaxConfig.from_env({"MINIMAX_API_KEY": "local"}, voice_asset_dir=tmp_path))
    source = dict(text=TEXT, text_hash="same", speech_controls=STYLE, emotion="calm", pitch=1)
    observed = []

    def synthesize(payload, output_path, on_progress=None):
        observed.append(payload)
        raise RuntimeError("stop before external synthesis")

    provider.websocket_client = SimpleNamespace(synthesize_to_file=synthesize)
    from src.services.story_tts_provider import TTSProviderUnavailableError

    with pytest.raises(TTSProviderUnavailableError):
        provider.synthesize_scene(source, VOICE, 1.1)
    payload, = observed
    assert payload["text"] == "重庆的银行<#0.42#>关门了。"
    assert payload["audio_setting"]["sample_rate"] == 32000
    assert "audio_sample_rate" not in payload["audio_setting"]
    assert provider.build_async_create_payload(TEXT, VOICE, 1)["audio_setting"]["audio_sample_rate"] == 32000
    assert source["text"] == TEXT
    assert payload["voice_setting"] == {"voice_id": "", "speed": 1.1, "vol": 1, "pitch": 1, "emotion": "calm"}
    assert payload["timbre_weights"] == [
        {"voice_id": VOICE, "weight": 70}, {"voice_id": "female-tianmei", "weight": 30},
    ]
    assert "重庆/(chong2)(qing4)" in payload["pronunciation_dict"]["tone"]
    assert "银行/(yin2)(hang2)" in payload["pronunciation_dict"]["tone"]
    assert "曾" not in str(payload)


def test_dictionary_offsets_and_pause_are_mapped_back_to_printed_text():
    # Recorded shape of WS 2.8 HD. The provider expands each syllable into several
    # adjacent time ranges with the same source offsets. The markup takes 8 chars.
    def token(left, right, begin, end):
        return {"word_begin": left, "word_end": right, "time_begin": begin, "time_end": end}

    first = [token(0, 2, 43, 213), token(0, 2, 213, 640), token(2, 3, 640, 683),
             token(3, 5, 683, 1109), token(3, 5, 1109, 1323)]
    last = [token(13, 14, 2571, 2742), token(14, 15, 2742, 2913), token(15, 16, 2913, 3083)]
    frames = [{"timestamped_words": first}, {"timestamped_words": last}]
    rendered = "重庆的银行<#0.42#>关门了。"
    assert scene_words(frames, rendered, TEXT, 3600) == (
        (43, 0), (640, 2), (683, 3), (2571, 5), (2742, 6), (2913, 7),
    )
    first.insert(1, token(0, 2, 43, 213))
    assert scene_words(frames, rendered, TEXT, 3600) == ()


def test_pause_does_not_split_pronounced_words_or_touch_scene_edges(tmp_path):
    from src.services.narration_controls import effective_controls, mark_pauses

    rules = {"pauses": [
        {"after": "重", "ms": 100}, {"after": "银行", "ms": 420},
        {"after": "，", "ms": 300}, {"after": "了", "ms": 210},
    ]}
    line = "，重庆的银行，关门了。"
    assert mark_pauses(line, effective_controls(rules, line, VOICE)) == "，重庆的银行<#0.42#>，关门了。"


def test_role_with_same_voice_keeps_original_timbre_and_gets_dictionary():
    from src.services.story_cast_render import render_plan

    scene = {
        "narration_plan": {"segments": [{"paragraph_index": 0}]},
        "cast_plan": {
            "resolved": True, "voices": {"hero": {"voice": VOICE, "pitch": 0, "pace": 1}},
            "groups": [[{"text": "“重庆。”", "speaker": "hero"},
                        {"text": "她回头望了望银行。", "speaker": "narrator"}]],
        },
        "speech_controls": STYLE,
    }
    parts, _ = render_plan(scene, VOICE, 1.0)
    actor, narration = parts[0]
    assert actor["speech_controls"]["pronunciations"][0]["word"] == "重庆"
    assert "mix_voice_id" not in actor["speech_controls"]
    assert narration["speech_controls"]["mix_voice_id"] == "female-tianmei"


@pytest.mark.parametrize("requested", [240, 1020])
def test_real_mp3_pause_is_measured_and_later_word_cues_follow_the_edit(tmp_path, requested):
    import re
    import shutil
    import subprocess
    from pathlib import Path

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("requires FFmpeg")
    provider = MiniMaxTTSProvider(MiniMaxConfig.from_env({"MINIMAX_API_KEY": "local"}, voice_asset_dir=tmp_path))

    def synthesize(payload, output, on_progress=None):
        assert payload["text"] == f"甲<#{requested / 1000:.2f}#>乙"
        subprocess.run([
            ffmpeg, "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i",
            "aevalsrc='if(between(t,0.4,1.2),0,0.25*sin(440*2*PI*t))':s=32000:d=1.6",
            "-b:a", "128k", str(output),
        ], check=True)
        return [{"timestamped_words": [
            dict(word_begin=0, word_end=1, time_begin=0, time_end=380),
            dict(word_begin=9, word_end=10, time_begin=1200, time_end=1590),
        ]}]

    provider.websocket_client = SimpleNamespace(synthesize_to_file=synthesize)
    context = dict(text="甲乙", text_hash="constant", speech_controls={
        "pauses": [{"after": "甲", "ms": requested}],
    })
    speech = provider.synthesize_scene(context, VOICE, 1)
    output = tmp_path / Path(speech.storage_path).name
    observed = subprocess.run([
        ffmpeg, "-nostdin", "-hide_banner", "-i", str(output),
        "-af", "silencedetect=noise=-42dB:d=0.04", "-f", "null", "-",
    ], capture_output=True, check=True).stderr
    seconds, = re.findall(rb"silence_duration: ([0-9.]+)", observed)
    assert abs(1000 * float(seconds) - requested) < 10
    assert abs(speech.paragraph_cues[0].word_cues[-1][0] - (400 + requested)) < 10
    assert provider.synthesize_scene(context, VOICE, 1).paragraph_cues == speech.paragraph_cues
