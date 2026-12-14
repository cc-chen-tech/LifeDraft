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


def test_version_review_needs_real_verbatim_evidence_from_each_story():
    from scripts.compare_daily_novel import METRICS, validate

    pair = {
        "A": ["雨停了。"] + ["他取回了怀表。"] * 29,
        "B": ["雨停了。"] + ["他签下了租约。"] * 29,
    }
    scores = {
        label: {"day": 30, "quote": rows[-1], **dict.fromkeys(METRICS, 4)}
        for label, rows in pair.items()
    }
    validate(scores, pair)
    with pytest.raises(ValueError, match="evidence"):
        validate(dict(scores, A=scores["B"]), pair)
    with pytest.raises(ValueError, match="Invalid score"):
        validate(dict(scores, A=dict(scores["A"], pacing=True)), pair)


def test_blind_run_only_on_explicit_main_push_and_protected_job():
    from pathlib import Path
    import yaml

    workflow = Path(__file__).parents[1] / ".github/workflows/ci.yml"
    job = yaml.load(workflow.read_text(), Loader=yaml.BaseLoader)["jobs"]["novel-blind"]
    assert job["environment"] == "model-smoke"
    assert job["permissions"] == {"contents": "read"}
    assert job["if"] == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main' && "
        "startsWith(github.event.head_commit.message, '[novel-blind] ')"
    )
    assert "checkpoint" not in job["steps"][-1]["with"]["path"]


@pytest.mark.parametrize("bad", ["world", "narrative", "unstructured", None])
def test_blind_comparison_rejects_exhausted_extraction_even_with_valid_return_shape(bad):
    from types import SimpleNamespace
    from scripts.compare_daily_novel import require_extraction
    from src.ai.summary_generator import SummaryGenerator

    def response(**kwargs):
        if bad == "unstructured":
            return "场景的非结构化摘要。"
        if bad == phase:
            raise TimeoutError("provider timeout")
        return '{"summary":"故事摘要。"}' if phase == "narrative" else '{"fact_updates":[]}'

    generator = SummaryGenerator(SimpleNamespace(call=response))

    def extract():
        nonlocal phase
        with require_extraction(2):
            phase = "narrative"
            generator.compress_narrative("故事。", "回家", "zh")
            phase = "world"
            generator.extract_world_updates("故事。", "回家", "zh")

    phase = ""
    if bad:
        with pytest.raises(RuntimeError, match="degraded extraction"):
            extract()
    else:
        extract()
