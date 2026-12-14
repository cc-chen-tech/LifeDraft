"""Offline regression samples for the narrative styles, with no model or TTS calls."""

import csv
from pathlib import Path

import pytest

from src.services.story_cast import LABELS, assign, people
from src.services.story_dialogue import clips

with (Path(__file__).parent / "fixtures" / "story_cast_styles.csv").open(
    encoding="utf-8"
) as source:
    SAMPLES = list(csv.DictReader(source))


@pytest.mark.unit
@pytest.mark.parametrize("row", SAMPLES, ids=lambda row: row["style_id"])
def test_two_scene_cast_without_context_model(row):
    hero, other = row["hero"], row["other"]
    state = dict(
        player_name=hero,
        character_settings=dict(gender=row["gender"], age=int(row["age"])),
        age=int(row["age"]),
        characters={other: dict(gender=row["other_gender"], age=int(row["other_age"]))},
        narrative_style=row["style_id"],
    )
    actors = {}
    voices = {}
    narrator = LABELS["新闻女声"]
    for scene, expected in [("opening", [hero, other]), ("reply", row["reply_speakers"].split())]:
        text = row[scene]
        plan = assign(people(state), [text], actors, narrator)
        for actor in plan["voices"].values():
            sound = (actor["voice"], actor["pitch"])
            assert voices.setdefault(actor["name"], sound) == sound
        assert voices[hero] != voices[other]
        rendered = clips(plan, 0, narrator, 1, {})
        assert "".join(part["text"] for part in rendered) == text
        lines = [p for p in plan["groups"][0] if "quote" in p]
        assert len(lines) == len(expected)
        for line, name in zip(lines, expected):
            speaker = line["speaker"]
            if speaker is None:
                # Context-dependent replies may fall back, never guess the wrong actor.
                assert scene == "reply"
                assert any(line["text"] in p["text"] and p["voice"] == narrator for p in rendered)
            else:
                assert (
                    "旁白" if speaker == "narrator" else plan["voices"][speaker]["name"]
                ) == name


def test_every_available_style_has_exactly_one_two_scene_fixture():
    import json

    folder = Path(__file__).parents[1] / "config" / "styles"
    configured = [
        json.loads(p.read_text(encoding="utf-8"))["style_id"] for p in folder.glob("*.style.json")
    ]
    assert sorted(configured) == sorted(row["style_id"] for row in SAMPLES)
    assert len(configured) == len(set(configured))
