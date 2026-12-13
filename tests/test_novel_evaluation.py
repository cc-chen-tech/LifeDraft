"""Contracts for offline paired replay and blinded reading exports."""

import json

import pytest

from scripts.evaluate_daily_novel import (
    export_pair,
    fixture,
    replay,
)

pytestmark = pytest.mark.unit


def test_novel_replay_exercises_both_prompt_builders_for_thirty_days():
    report = replay(fixture())
    assert report["mode"] == "offline"
    assert report["days"] == 30
    assert report["vision_in_both"] == [30, 30]
    assert report["branch_memory"] == [29, 29]
    assert report["crossovers"] == [0, 0]


def test_replay_requires_a_real_fork():
    events = fixture()
    events[0].options[1].text = events[0].options[0].text
    with pytest.raises(ValueError, match="distinct"):
        replay(events)


def test_blind_export_separates_key_and_omits_choice_and_private_state(tmp_path):
    stories = [
        [
            {"event_description": "开头", "choice": secret, "postprocessing": "隐藏记录"},
            {"event_description": ending, "choice": "继续"},
        ]
        for secret, ending in [("告知", "门开着"), ("隐瞒", "门关了")]
    ]
    export_pair(tmp_path, stories)
    key = json.loads((tmp_path / "key.json").read_text(encoding="utf-8"))
    for label, index in key.items():
        text = (tmp_path / "blind" / f"{label}.txt").read_text(encoding="utf-8")
        assert stories[index][-1]["event_description"] in text
        assert stories[1 - index][-1]["event_description"] not in text
        assert not any(word in text for word in ("隐藏记录", "告知", "隐瞒"))
    assert sorted(key.values()) == [0, 1]
    assert (tmp_path / "blind" / "rubric.md").exists()


def test_replay_detects_a_leaked_action():
    events = fixture()
    events[1].event_description += events[0].options[0].text
    report = replay(events)
    assert report["crossovers"][0] == 0
    assert report["crossovers"][1] >= 1
