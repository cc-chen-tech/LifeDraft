"""Render immutable cast snapshots without changing public paragraph indices."""

from __future__ import annotations

from typing import Optional, Protocol, TypeGuard

from src.services.story_cast import Record, fingerprint
from src.services.story_dialogue import clips, resolve_unknown
from src.services.story_tts_provider import GeneratedSpeech, ProgressCallback


class CastProvider(Protocol):
    """The optional scene methods required for multi-speaker narration."""

    def synthesize_scene(
        self,
        context: Record,
        voice_id: str,
        speed: float,
        /,
        on_progress: Optional[ProgressCallback] = None,
    ) -> GeneratedSpeech:
        """Synthesize a single speaker’s clip."""

    def assemble_scenes(
        self,
        paths: list[str],
        context: Record,
        voice_id: str,
        speed: float,
        /,
        on_progress: Optional[ProgressCallback] = None,
    ) -> GeneratedSpeech:
        """Join the clips of a paragraph in dialogue order."""


def supports_cast(provider: object) -> TypeGuard[CastProvider]:
    return callable(getattr(provider, "assemble_scenes", None)) and callable(
        getattr(provider, "synthesize_scene", None)
    )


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
    return scenes, fingerprint(["cast-chapter-v5", scenes])


def render_scene(
    provider: CastProvider,
    context: Record,
    parts: list[Record],
    narrator: str,
    speed: float,
    commit: Optional[ProgressCallback],
) -> GeneratedSpeech:
    if "".join(part["text"] for part in parts) != context["text"]:
        raise ValueError("Cast plan does not match the original paragraph")
    paths = []
    offsets = []
    position = 0
    for part in parts:
        if not part["text"].strip():
            continue
        clip = {
            **part,
            # Queue priority does not change the rendered audio or cache identity.
            "source_type": context.get("source_type"),
            "text_hash": fingerprint(["cast-clip-v1", part]),
            "paragraphs": [part["text"]],
        }
        audio = provider.synthesize_scene(clip, part["voice"], part["speed"], on_progress=commit)
        if not audio.storage_path or audio.playback_mode != "audio":
            raise RuntimeError("Missing dialogue audio")
        paths.append(audio.storage_path)
        offsets.append(position)
        position += len("".join(part["text"].split()))
    return provider.assemble_scenes(
        paths, {**context, "cast_join": True, "cast_offsets": offsets}, narrator, speed, on_progress=commit
    )
