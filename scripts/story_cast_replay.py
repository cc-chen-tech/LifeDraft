"""Offline, chronological replay of local stories and recorded classifier answers."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from src.services.story_cast import LABELS, assign, people, remember_lines
from src.services.story_dialogue import clips, resolve_unknown
from src.services.story_voice_reading import split_story_paragraphs


def replay(data: dict[str, Any]) -> dict[str, Any]:
    """Report unresolved quotes separately from intentional narration. Never call a model."""
    if not data["chapters"]:
        raise ValueError("No chapters")
    narrator = LABELS["新闻女声"]
    actors: dict[str, Any] = {}
    reports: list[dict[str, Any]] = []
    for day, chapter in enumerate(data["chapters"]):
        paragraphs = split_story_paragraphs(chapter["text"])
        plan = assign(people(data["state"], day // 365), paragraphs, actors, narrator, position=day)
        # Use the production parser even for malformed recorded responses.
        reply = json.dumps(chapter.get("choices", {}), ensure_ascii=False)
        resolve_unknown(plan, SimpleNamespace(call=lambda **_: reply))
        remember_lines(actors, plan)
        speakers = []
        lengths = []
        for i, group in enumerate(plan["groups"]):
            parts = clips(plan, i, narrator, 1, {})
            if "".join(p["text"] for p in parts) != paragraphs[i]:
                raise ValueError(f"Day {day + 1}, paragraph {i + 1}: text mismatch")
            lengths.append(len(parts))
            for line in group:
                if "quote" not in line:
                    continue
                key = line["speaker"]
                speakers.append(
                    plan["voices"][key]["name"]
                    if key in plan["voices"]
                    else "旁白" if key == "narrator" else "?"
                )
        if "expected" in chapter and speakers != chapter["expected"]:
            raise ValueError(f"Day {day + 1}: speaker mismatch, got {speakers}")
        cast = {
            v["name"]: [v["voice"], v["pitch"]]
            for v in plan["voices"].values()
            if v["name"] in speakers
        }
        reports.append(
            dict(
                day=day + 1,
                speakers=speakers,
                unresolved=speakers.count("?"),
                clips_per_paragraph=lengths,
                cast=cast,
            )
        )
    return dict(
        days=len(reports), quotes=sum(len(r["speakers"]) for r in reports), chapters=reports
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            replay(json.loads(args.source.read_text(encoding="utf-8"))),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
