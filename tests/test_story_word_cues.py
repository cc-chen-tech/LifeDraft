"""Word timing from MiniMax to the reusable paragraph and chapter audio."""

import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.services import minimax_story_tts_provider as tts
from src.services.minimax_config import MiniMaxConfig
from src.services.story_cast_render import render_scene

pytestmark = pytest.mark.unit


def word(text, offset, start, end):
    return dict(
        word=text, word_begin=offset, word_end=offset + len(text), time_begin=start, time_end=end
    )


@pytest.fixture
def provider(tmp_path):
    return tts.MiniMaxTTSProvider(
        MiniMaxConfig.from_env(env={"MINIMAX_API_KEY": "test"}, voice_asset_dir=tmp_path)
    )


def test_scene_word_cues_survive_cache_and_ignore_vocal_cue_and_spaces(
    provider, monkeypatch, tmp_path
):
    calls = []

    def synthesize(payload, output_path, on_progress=None):
        calls.append(payload["text"])
        output_path.write_bytes(b"sound")
        return [
            {"timestamped_words": [word("(sighs)", 0, 0, 150), word("你", 8, 190.3, 300)]},
            {"timestamped_words": [word("好", 12, 710, 850)]},
        ]

    provider.websocket_client = SimpleNamespace(synthesize_to_file=synthesize)
    monkeypatch.setattr(tts, "_validated_audio_duration_ms", lambda *_: 1000)
    context = dict(text="你，  好。", text_hash="scene1", vocal_cue="(sighs)")
    first = provider.synthesize_scene(context, "warm_female", 1)
    cached = provider.synthesize_scene(context, "warm_female", 1)
    assert calls == ["(sighs) 你，  好。"]
    assert first.paragraph_cues[0].word_cues == ((190, 0), (710, 2))
    assert cached.paragraph_cues == first.paragraph_cues
    # A different recording under the same name must never inherit these times.
    (tmp_path / Path(first.storage_path).name).write_bytes(b"new recording")
    assert not provider.synthesize_scene(context, "warm_female", 1).paragraph_cues[0].word_cues


@pytest.mark.parametrize(
    "words",
    [
        None,
        "malformed",
        [None],
        [word("雨", 0, 0, 200)],
        [word("雨", 0, 0, 200), word("停", 1, 0, 200)],
        [word("雨", 0, 100, 200), word("停", 1, 50, 90)],
        [word("雨", 0, float("nan"), 200), word("停", 1, 400, 600)],
        [word("雨", 0, 100, 200), word("停", 1, 1200, 1500)],
        [word("雨", 0, 100, 200), word("停", 12, 410, 490)],
    ],
)
def test_incomplete_or_invalid_words_keep_the_audio_playable(provider, monkeypatch, words):
    def synthesize(payload, output_path, on_progress=None):
        output_path.write_bytes(b"sound")
        return [{"timestamped_words": words}]

    provider.websocket_client = SimpleNamespace(synthesize_to_file=synthesize)
    monkeypatch.setattr(tts, "_validated_audio_duration_ms", lambda *_: 1000)
    result = provider.synthesize_scene(dict(text="雨停。", text_hash="invalid"), "warm_female", 1)
    assert result.duration_ms == 1000 and not result.paragraph_cues[0].word_cues


def test_cast_word_times_follow_trimmed_audio_then_remain_paragraph_relative(provider, tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("Requires FFmpeg")
    clip = tmp_path / "clip.mp3"
    subprocess.run(
        [
            ffmpeg,
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "aevalsrc='if(between(t,0.4,0.8),0.15*sin(440*2*PI*t),0)':s=32000:d=1.2",
            str(clip),
        ],
        check=True,
        timeout=10,
    )

    def synthesize(payload, output_path, on_progress=None):
        output_path.write_bytes(clip.read_bytes())
        return [{"timestamped_words": [word("好", 0, 400, 800)]}]

    provider.websocket_client = SimpleNamespace(synthesize_to_file=synthesize)
    part = dict(text="好。", voice="warm_female", speed=1)
    parts = [part, {**part, "text": " "}, part, part]
    context = dict(text="好。 好。好。", text_hash="cast")
    cast = render_scene(provider, context, parts, "warm_female", 1, None)
    cues = cast.paragraph_cues[0].word_cues
    assert [offset for _, offset in cues] == [0, 2, 4]
    assert [ms for ms, _ in cues] == pytest.approx([400, 1000, 1600], abs=15)
    assert (
        render_scene(provider, context, parts, "warm_female", 1, None).paragraph_cues
        == cast.paragraph_cues
    )
    chapter = provider.assemble_scenes(
        [cast.storage_path] * 2, {"text_hash": "chapter"}, "warm_female", 1
    )
    assert chapter.paragraph_cues[1].start_ms > 2000
    assert [p.word_cues for p in chapter.paragraph_cues] == [cues, cues]
    cached = provider.assemble_scenes(
        [cast.storage_path] * 2, {"text_hash": "chapter"}, "warm_female", 1
    )
    assert cached.paragraph_cues == chapter.paragraph_cues


def test_cast_without_sample_measurement_still_assembles(monkeypatch, tmp_path):
    attempted = []

    def run(argv, **kwargs):
        graph = argv[argv.index("-filter_complex") + 1]
        attempted.append("astats@" in graph)
        if attempted[-1]:
            raise subprocess.CalledProcessError(1, argv, stderr=b"No such filter: astats")
        Path(argv[-1]).write_bytes(b"assembled")
        return b""

    monkeypatch.setattr(tts, "_run_ffmpeg", run)
    monkeypatch.setattr(tts, "_cast_gain", lambda *_: 0.0)
    output = tmp_path / "dialogue.mp3"
    report = tts._assemble_cast(
        "ffmpeg", [tmp_path / "a.mp3", tmp_path / "b.mp3"], output, 10, None, measure=True
    )
    assert attempted == [True, False]
    assert output.read_bytes() == b"assembled" and report == b""


def test_cast_decode_error_with_sample_logs_is_not_retried(monkeypatch, tmp_path):
    attempts = []

    def run(argv, **kwargs):
        attempts.append(argv)
        stderr = b"[astats@head1 @ foo] Number of samples: 123\nError decoding input stream"
        raise subprocess.CalledProcessError(1, argv, stderr=stderr)

    monkeypatch.setattr(tts, "_run_ffmpeg", run)
    monkeypatch.setattr(tts, "_cast_gain", lambda *_: 0.0)
    with pytest.raises(subprocess.CalledProcessError):
        tts._assemble_cast(
            "ffmpeg",
            [tmp_path / "a.mp3", tmp_path / "b.mp3"],
            tmp_path / "out.mp3",
            10,
            None,
            measure=True,
        )
    assert len(attempts) == 1


def test_cast_trimming_can_add_one_boundary_sample_but_not_an_arbitrary_length():
    from src.services.minimax_word_cues import join_cast_words

    # FFmpeg 8.1 silenceremove can retain one extra boundary sample at
    # each facing edge when a line starts or ends directly on speech.
    def cues(extra):
        report = b"".join(
            f"[astats@{stage}{index}] Number of samples: {count}\n".encode()
            for index, counts in enumerate(
                [(32000, 32000, 32001), (32000, 32001, 32001 + extra), (32000, 32001, 32001)]
            )
            for stage, count in zip(("input", "head", "kept"), counts)
        )
        return join_cast_words([((0, 0),)] * 3, [0, 2, 4], [32000] * 3, report)

    assert cues(1) == ((0, 0), (1000, 2), (2000, 4))
    assert cues(2) == ()
