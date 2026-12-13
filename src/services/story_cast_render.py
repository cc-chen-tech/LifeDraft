"""Render immutable cast snapshots without changing public paragraph indices."""

from __future__ import annotations

from typing import Any, Optional

from src.services.story_cast import Record, fingerprint
from src.services.story_dialogue import clips, resolve_unknown
from src.services.story_tts_provider import GeneratedSpeech, ProgressCallback


def render_plan(context: Record, narrator: str, speed: float) -> tuple[list[list[Record]], str]:
    cast = context["cast_plan"]
    if not cast.get("resolved"):
        choices = context.get("speaker_choices", {})
        for group in cast["groups"]:
            for part in group:
                speaker = choices.get(str(part.get("quote")))
                if not part["speaker"] and (speaker == "narrator" or speaker in cast["voices"]):
                    part["speaker"] = speaker
        if any(not part["speaker"] for group in cast["groups"] for part in group):
            resolve_unknown(cast)
        cast["resolved"] = True
    entries = context["narration_plan"]["segments"]
    scenes = [clips(cast, i, narrator, speed, entry) for i, entry in enumerate(entries)]
    return scenes, fingerprint(["cast-chapter-v2", scenes])


def render_scene(
    provider: Any,
    context: Record,
    parts: list[Record],
    narrator: str,
    speed: float,
    commit: Optional[ProgressCallback],
) -> GeneratedSpeech:
    if "".join(part["text"] for part in parts) != context["text"]:
        raise ValueError("Cast plan does not match the original paragraph")
    paths = []
    audio: GeneratedSpeech
    for part in parts:
        if not part["text"].strip():
            continue
        clip = {
            **part,
            "text_hash": fingerprint(["cast-clip-v1", part]),
            "paragraphs": [part["text"]],
        }
        audio = provider.synthesize_scene(clip, part["voice"], part["speed"], on_progress=commit)
        if not audio.storage_path or audio.playback_mode != "audio":
            raise RuntimeError("Missing dialogue audio")
        paths.append(audio.storage_path)
    if len(paths) == 1:
        return audio
    audio = provider.assemble_scenes(
        paths, {**context, "cast_join": True}, narrator, speed, on_progress=commit
    )
    return audio
