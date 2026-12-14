"""History-shaped regressions with original, non-user fixtures and offline audio."""

import pytest

from src.services.story_cast import LABELS, PROFILES, assign, people

pytestmark = pytest.mark.unit
NARRATOR = LABELS["新闻女声"]


def test_mentioned_only_actor_can_be_identified_as_a_senior_when_introduced():
    state = {
        "player_name": "林川",
        "character_settings": {"gender": "男"},
        "characters": {"陆怀安": {"gender": "男"}},
    }
    actors = {}

    def read(day, text):
        plan = assign(people(state), [text], actors, NARRATOR, position=day)
        return next(v for v in plan["voices"].values() if v["name"] == "陆怀安")

    before = read(1, "信上只有三个字，陆怀安。")
    introduction = "一位须发皆白的老者，手持竹杖，正是老馆长陆怀安。陆怀安说：“到了。”"
    mature = read(3, introduction)
    assert PROFILES[mature["voice"]].high >= 65
    assert mature["voice"] != LABELS["搞笑大爷"]
    assert read(4, "陆怀安说：“走吧。”") == mature
    assert read(1, "信上只有三个字，陆怀安。") == before
    assert read(5, "陆怀安说：“再会。”") == mature
    assert all(a["age"] is None for a in actors.values())


@pytest.mark.parametrize(
    "text",
    [
        "老人身旁，站着林川。",
        "老者，正是林川的老师。",
        "她说：“那位老者，正是林川。”",
        "林川扶着一位白发苍苍的老者。",
    ],
)
def test_senior_description_must_be_attributed_to_the_person(text):
    heroes = people(dict(player_name="林川", character_settings=dict(gender="男")))
    assert (
        assign(heroes, [text], {}, NARRATOR)["voices"]["hero"]
        == assign(heroes, ["林川说：“早。”"], {}, NARRATOR)["voices"]["hero"]
    )


def test_dense_paragraph_balances_and_trims_across_decoder_batches(tmp_path):
    import array
    import math
    import shutil
    import subprocess

    from src.services.minimax_config import MiniMaxConfig
    from src.services.minimax_story_tts_provider import MiniMaxTTSProvider

    if not shutil.which("ffmpeg"):
        pytest.skip("requires ffmpeg")
    provider = MiniMaxTTSProvider(
        config=MiniMaxConfig.from_env(env={"MINIMAX_API_KEY": "test"}, voice_asset_dir=tmp_path)
    )
    for name, gain in (("normal", 0.16), ("quiet", 0.04)):
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                f"aevalsrc='if(between(t,0.3,1.1),{gain}*sin(440*2*PI*t),0)':s=32000:d=1.4",
                str(tmp_path / f"{name}.mp3"),
            ],
            check=True,
            timeout=10,
        )
    paths = ["normal.mp3"] * 32 + ["quiet.mp3"]
    result = provider.assemble_scenes(paths, dict(cast_join=True, text_hash="dense"), NARRATOR, 1)
    assert len(result.paragraph_cues) == 1
    assert 33000 < result.duration_ms < 35000
    data = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-i",
            str(tmp_path / result.storage_path.split("/")[-1]),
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
    samples = array.array("h", data)

    def db(section):
        return 10 * math.log10(sum(x * x for x in section) / len(section) / 32768**2)

    assert abs(db(samples[8000:14400]) - db(samples[-14400:-8000])) < 2
    # Between the last two tones the inter-batch join must also be trimmed.
    silent = [
        i
        for i in range(len(samples) - 25600, len(samples) - 14400, 160)
        if max(map(abs, samples[i : i + 160])) < 60
    ]
    assert 14 <= len(silent) <= 27
    assert not list(tmp_path.glob(".*"))


def test_named_courier_alias_and_unlisted_speaker_have_different_outcomes():
    from src.services.story_dialogue import clips

    text = "信使脸色一变，沉声道：“驿站到了。”"
    state = {"player_name": "林川", "character_settings": {"gender": "男"}}
    missing = assign(people(state), [text], {}, NARRATOR)
    assert missing["groups"][0][-1]["speaker"] is None
    assert all(p["voice"] == NARRATOR for p in clips(missing, 0, NARRATOR, 1, {}))
    state["characters"] = {"北驿信使": {"aliases": ["信使"], "gender": "男"}}
    plan = assign(people(state), [text], {}, NARRATOR)
    key = plan["groups"][0][-1]["speaker"]
    assert plan["voices"][key]["name"] == "北驿信使"
    assert clips(plan, 0, NARRATOR, 1, {})[-1]["voice"] != NARRATOR


def test_dense_history_does_not_split_public_paragraphs_or_change_quoted_numbers():
    from src.ai.narration_plan import build_legacy_narration_plan
    from src.services.story_cast_render import render_plan

    state = {
        "player_name": "方明",
        "character_settings": {"gender": "男", "age": 42},
        "characters": {"小禾": {"gender": "女", "age": 9}},
    }
    paragraph = "".join(
        f"{name}说：“第{n}次，还是一点四。”" for n, name in enumerate(["方明", "小禾"] * 15, 1)
    )
    paragraphs = [paragraph, "纸上写着“一点四”。"]
    cast = assign(people(state), paragraphs, {}, NARRATOR)
    context = dict(cast_plan=cast, narration_plan=build_legacy_narration_plan(paragraphs))
    scenes, digest = render_plan(context, NARRATOR, 1)
    assert [len(g) for g in scenes] == [60, 1]
    assert ["".join(p["text"] for p in g) for g in scenes] == paragraphs
    assert all(p["voice"] == NARRATOR for p in scenes[0][::2] + scenes[1])
    characters = [p["voice"] for p in scenes[0][1::2]]
    assert characters == characters[:2] * 15
    assert PROFILES[characters[0]].high >= 42 and PROFILES[characters[1]].high <= 12
    assert render_plan(context, NARRATOR, 1) == (scenes, digest)


def test_manual_voice_and_explicit_age_win_over_an_elderly_introduction():
    state = dict(player_name="林川", character_settings=dict(gender="男", age=16))
    text = ["老者，正是林川。林川说：“好。”"]
    voice = assign(people(state), text, {}, NARRATOR)["voices"]["hero"]["voice"]
    assert PROFILES[voice].high <= 20
    actors = {}
    state["character_settings"].pop("age")
    assign(people(state), ["林川走来。"], actors, NARRATOR)
    actors["hero"]["manual"] = LABELS["真诚青年"]
    assert (
        assign(people(state), text, actors, NARRATOR)["voices"]["hero"]["voice"]
        == LABELS["真诚青年"]
    )


def test_chronological_replay_separates_written_text_from_missing_speakers():
    import json
    from pathlib import Path
    from scripts.story_cast_replay import replay

    data = json.loads(
        (Path(__file__).parent / "fixtures/story_cast_history.json").read_text(encoding="utf-8")
    )
    report = replay(data)
    assert report["quotes"] == 8
    first, second, last = report["chapters"]
    assert first["cast"]["方明"] == last["cast"]["方明"]
    assert first["cast"]["小禾"] == second["cast"]["小禾"]
    assert second["cast"]["陆怀安"] == last["cast"]["陆怀安"]
    data["chapters"][-1].pop("choices")
    with pytest.raises(ValueError, match="speaker mismatch"):
        replay(data)
    data["chapters"][-1].pop("expected")
    assert replay(data)["chapters"][-1]["unresolved"] == 1


def test_crowded_cast_shares_with_a_mentioned_role_before_the_lead():
    data = dict(
        player_name="方明",
        character_settings=dict(gender="男", age=46, traits=["温和"]),
        characters={
            "陈平": dict(gender="男", age=46, personality="强势"),
            "林川": dict(gender="男", age=46, personality="温和"),
        },
    )
    actors = {}
    assign(people(data), ["方明说：“再见。”陈平说：“再见。”"], actors, NARRATOR)
    plan = assign(people(data), ["陈平已离开。方明问：“走吗？”林川答：“走。”"], actors, NARRATOR)
    sounds = {v["name"]: (v["voice"], v["pitch"]) for v in plan["voices"].values()}
    assert sounds["方明"][0] != sounds["林川"][0]
    assert sounds["陈平"][0] == sounds["林川"][0]
    assert sounds["陈平"][1] != sounds["林川"][1]
