"""Render immutable cast snapshots without changing public paragraph indices."""

from __future__ import annotations

from typing import Optional, Protocol, TypeGuard

from src.observability.diagnostics import emit_diagnostic
from src.services.narration_controls import effective_controls
from src.services.story_cast import Record, fingerprint
from src.services.story_dialogue import clips, resolve_unknown
from src.services.story_tts_provider import GeneratedSpeech, ProgressCallback, TTSProviderUnavailableError
from src.services.story_voice_design import VoiceDesigner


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


def resolve_cast(context: Record) -> None:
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


def render_plan(
    context: Record, narrator: str, speed: float, designs: Optional[dict[str, Record]] = None,
) -> tuple[list[list[Record]], str]:
    resolve_cast(context)
    cast = context["cast_plan"]
    if designs:
        # Do not copy private provider IDs into the persisted job context.
        voices = dict(cast["voices"])
        for key, choice in designs.items():
            voices[key] = {**voices[key], "designed": choice}
        cast = {**cast, "voices": voices}
    entries = context["narration_plan"]["segments"]
    controls = context.get("speech_controls") or {}
    scenes = [clips(cast, i, narrator, speed, entry,
                    separate_narrator=bool(controls.get("mix_voice_id"))) for i, entry in enumerate(entries)]
    for group in scenes:
        for part in group:
            effective = effective_controls(
                controls, part["text"], part["voice"], narrator=part.pop("narrator", False),
            )
            # Narrator controls and a role's own blend never stack.
            if blend := part.pop("blend", None):
                part["character_blend"] = True
                effective.update(blend)
            if effective:
                part["speech_controls"] = effective
    return scenes, fingerprint(["cast-chapter-v5", scenes])


_VOICE_ERRORS = {"20132", "2042", "2043", "2054", "2061"}


def synthesize_role(
    provider: CastProvider, clip: Record, voice: str, speed: float,
    commit: Optional[ProgressCallback] = None, designer: Optional[VoiceDesigner] = None,
) -> GeneratedSpeech:
    """A declined voice can use the normal recipe. Never retry a content or rate rejection."""
    custom = clip.get("designed")
    if custom and (designer is None or designer.can_use(custom)):
        try:
            sound = provider.synthesize_scene(clip, voice, speed, on_progress=commit)
        except TTSProviderUnavailableError as error:
            if getattr(error.__cause__, "provider_code", None) not in _VOICE_ERRORS:
                raise
            if designer is not None:
                designer.record(custom, False)
            emit_diagnostic("voice_stage", phase="design", outcome="fallback", reason="voice_unavailable")
        else:
            if designer is not None and sound.storage_path and sound.playback_mode == "audio":
                designer.record(custom, True)
            return sound
    if custom:
        clip = dict(clip)
        clip.pop("designed")
        clip["text_hash"] = fingerprint(["voice-fallback-v1", clip["text_hash"]])
    try:
        return provider.synthesize_scene(clip, voice, speed, on_progress=commit)
    except TTSProviderUnavailableError as error:
        if not clip.get("character_blend") or getattr(error.__cause__, "provider_code", None) not in _VOICE_ERRORS:
            raise
        controls = dict(clip.get("speech_controls", {}))
        controls.pop("mix_percent", None)
        controls.pop("mix_voice_id", None)
        emit_diagnostic("voice_stage", phase="synthesis", outcome="fallback", reason="blend_unavailable")
        plain = {**clip, "text_hash": fingerprint(["base-voice-v1", clip["text_hash"]]),
                 "speech_controls": controls}
        return provider.synthesize_scene(plain, voice, speed, on_progress=commit)


def render_scene(
    provider: CastProvider,
    context: Record,
    parts: list[Record],
    narrator: str,
    speed: float,
    commit: Optional[ProgressCallback],
    designer: Optional[VoiceDesigner] = None,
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
        audio = synthesize_role(provider, clip, part["voice"], part["speed"], commit, designer)
        if not audio.storage_path or audio.playback_mode != "audio":
            raise RuntimeError("Missing dialogue audio")
        paths.append(audio.storage_path)
        offsets.append(position)
        position += len("".join(part["text"].split()))
    return provider.assemble_scenes(
        paths, {**context, "cast_join": True, "cast_offsets": offsets}, narrator, speed, on_progress=commit
    )
