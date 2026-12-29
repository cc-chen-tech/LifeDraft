"""Opt-in MiniMax voice design. A reservation is durable before the paid request."""

from __future__ import annotations

import os
import re
import time
from typing import Any, Callable, Optional

import httpx
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from src.database.models import Game, StoryCast, User
from src.observability.diagnostics import emit_diagnostic
from src.observability.model_telemetry import ModelCallContext, emit_model_call
from src.observability.request_context import current_request_context
from src.services.character_timbre import active_recipe
from src.services.minimax_config import MiniMaxConfig, build_minimax_config
from src.services.minimax_voice_catalog import is_supported_voice

Record = dict[str, Any]
_STAGES = {"child": "儿童", "teen": "少年", "young": "青年", "middle": "中年", "senior": "老年"}
_PITCH = {"child": 3, "teen": 1, "young": 0, "middle": -1, "senior": -2}
_ENDPOINT = "https://api.minimax.cn/v1/voice_design"


def allowance(db: Session, user_id: int) -> int:
    """An independently configured server ceiling, never a client entitlement."""
    raw = os.getenv("STORY_VOICE_DESIGN_MAX_PER_STORY", "")
    members = {s.strip() for s in os.getenv("STORY_VOICE_DESIGN_MEMBER_PUBLIC_IDS", "").split(",") if s.strip()}
    if not re.fullmatch(r"[1-9]|[12][0-9]|3[0-2]", raw) or not members:
        return 0
    config = build_minimax_config()
    if (not config.api_key or config.local_audio_enabled
            or os.getenv("STORY_TTS_PROVIDER", "minimax") != "minimax"):
        return 0
    member = db.get(User, user_id)
    return int(raw) if member and member.public_id in members else 0


def count(row: StoryCast) -> int:
    # An interrupted POST may have succeeded upstream. Never release a slot
    # just because no HTTP response reached this process.
    return sum(1 for actor in row.actors.values() if actor.get("design"))


def valid_id(value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]{5,127}", value):
        return False
    # Exclude credential prefixes even if their case or separator changes.
    return re.match(r"sk[-_]", value, flags=re.IGNORECASE) is None and not is_supported_voice(value)


def instructions(sound: Record) -> str:
    # These four fields come from fixed catalogue attributes and allowlisted
    # descriptors. Never send names, biographies or real dialogue to this API.
    age = _STAGES.get(sound["phase"], "")
    return (
        f"为虚构故事创作独立的{age}{sound['gender']}声。声线{sound['color']}，{sound['manner']}。"
        "自然交谈的普通话，清晰近讲，保留自然呼吸和稳定的个人音色。"
    )


def create(config: MiniMaxConfig, prompt: str) -> Record:
    request = current_request_context()
    ctx = ModelCallContext(
        request_id=request.request_id if request else "untracked",
        operation_id=request.operation_id if request else None, feature="tts",
        operation="voice_design", phase="provider", provider="minimax", model="voice_design",
    )
    started = time.monotonic()
    result: Record = {"status": "unavailable"}
    if not config.api_key or config.local_audio_enabled:
        return result
    try:
        response = httpx.post(
            _ENDPOINT, headers={"Authorization": "Bearer " + config.api_key},
            json={"prompt": prompt, "preview_text": "早上好，今天的风很轻。"},
            timeout=httpx.Timeout(22, connect=5), follow_redirects=False,
        )
        response.raise_for_status()
        body = response.json()
        if not isinstance(body, dict) or not isinstance(body.get("base_resp"), dict):
            raise ValueError("Invalid voice design response")
        code = str(body["base_resp"].get("status_code"))
        if code == "2061":
            result["status"] = "unsupported"
        if code != "0" or body.get("error") or not valid_id(body.get("voice_id")):
            raise ValueError("Voice design was not accepted")
    except (ValueError, httpx.HTTPError) as error:
        emit_model_call(ctx, "failure", started, error=error)
        emit_diagnostic("voice_stage", phase="design", outcome="fallback", reason=result["status"])
        return result
    emit_model_call(ctx, "success", started)
    return {"status": "issued", "id": body["voice_id"]}


def selected(actor: Record, phase: str, *, preview: bool = False) -> Optional[Record]:
    """Reuse the same server-side voice across ages. A preview must never activate it."""
    design = actor.get("design", {})
    allowed = ("ready",) if preview else ("issued", "ready")
    if actor.get("manual") or design.get("status") not in allowed or not valid_id(design.get("id")):
        return None
    start = _PITCH.get(design.get("phase", ""), 0)
    delta = _PITCH.get(phase, start) - start
    return {"id": design["id"], "pitch": max(-3, min(3, delta))}


def plan_request(
    db: Session, user_id: int, row: StoryCast, context: Record, *, actors: Optional[Record] = None,
) -> None:
    if not row.design_limit or context["source_type"] == "recommended_prefetch":
        return
    limit = min(row.design_limit, allowance(db, user_id))
    if limit:
        roster = row.actors if actors is None else actors
        roles = {
            key: {"phase": sound["phase"], "prompt": instructions(sound)}
            for key in context["cast_plan"]["voices"]
            if (sound := active_recipe(roster.get(key, {})))
        }
        if roles:
            context["design_request"] = {"revision": row.revision, "limit": limit, "roles": roles}


class VoiceDesigner:
    """Fence each mutation by the voice worker's lease and the save's optimistic version."""

    def __init__(self, db: Session, user_id: int, context: Record, config: MiniMaxConfig,
                 commit: Callable[[], None]) -> None:
        self.db = db
        self.user_id = user_id
        self.context = context
        self.config = config
        self.commit = commit
        self.request = context["design_request"]

    def _row(self) -> Optional[StoryCast]:
        row = (self.db.query(StoryCast).join(Game, Game.game_id == StoryCast.game_id)
               .filter(Game.user_id == self.user_id, StoryCast.game_id == self.context["game_id"],
                       StoryCast.scope == self.context["cast_scope"]).populate_existing().one_or_none())
        if (not row or not row.enabled or row.revision != self.request["revision"]
                or not row.design_limit or allowance(self.db, self.user_id) < row.design_limit):
            self.db.rollback()
            return None
        return row

    def _save(self, row: StoryCast, key: str, design: Record) -> None:
        row.actors = {**row.actors, key: {**row.actors[key], "design": design}}
        self.db.flush()
        self.commit()

    def _one(self, key: str, description: Record) -> Optional[Record]:
        row = self._row()
        if row is None:
            return None
        actor = row.actors.get(key, {})
        phase = description["phase"]
        if actor.get("manual") or not actor.get("sample"):
            self.db.rollback()
            return None
        if actor.get("design"):
            reserved_at = actor["design"].get("reserved_at", 0)
            end = time.monotonic() + max(0.0, min(30.0, reserved_at + 30 - time.time()))
            heartbeat = time.monotonic()
            while actor["design"]["status"] == "reserved" and time.monotonic() < end:
                self.db.rollback()
                if time.monotonic() - heartbeat >= 4:
                    self.commit()
                    heartbeat = time.monotonic()
                time.sleep(0.2)
                row = self._row()
                if row is None:
                    return None
                actor = row.actors.get(key, {})
                if not actor.get("design"):
                    self.db.rollback()
                    return None
            saved = selected(actor, phase)
            self.db.rollback()
            return saved
        if (count(row) >= min(row.design_limit, self.request["limit"])
                or any(a.get("design", {}).get("status") == "unsupported" for a in row.actors.values())):
            self.db.rollback()
            return None
        self._save(row, key, {"status": "reserved", "reserved_at": time.time()})
        # No transaction spans a provider call. The reservation already counts
        # against the cap, including during a timeout, crash or second worker.
        result = create(self.config, description["prompt"])
        row = self._row()
        if row is None or row.actors.get(key, {}).get("design", {}).get("status") != "reserved":
            self.db.rollback()
            return None
        if result.get("id") and any(a.get("design", {}).get("id") == result["id"] for a in row.actors.values()):
            result = {"status": "unavailable"}
        result["phase"] = phase
        self._save(row, key, result)
        return selected({"design": result}, phase)

    def provision(self) -> dict[str, Record]:
        if (self.context["source_type"] == "recommended_prefetch" or not self.config.api_key
                or self.config.local_audio_enabled):
            return {}
        speakers = dict.fromkeys(
            part["speaker"] for group in self.context["cast_plan"]["groups"] for part in group
            if part.get("quote") is not None and part["speaker"] in self.request["roles"]
        )
        designs = {}
        for key in speakers:
            try:
                sound = self._one(key, self.request["roles"][key])
            except StaleDataError:
                # Another chapter won a slot. Re-read what it actually claimed.
                self.db.rollback()
                try:
                    sound = self._one(key, self.request["roles"][key])
                except StaleDataError:
                    self.db.rollback()
                    sound = None
            if sound:
                designs[key] = {**sound, "actor": key}
        return designs

    def can_use(self, choice: Record) -> bool:
        """Recheck opt-in immediately before a potentially billable first use."""
        row = self._row()
        if row is None:
            return False
        actor = row.actors.get(choice["actor"], {})
        active = selected(actor, "unknown")
        self.db.rollback()
        return bool(active and active["id"] == choice["id"])

    def record(self, choice: Record, success: bool) -> None:
        """Promote only after successful speech, never from design sample audio."""
        row = self._row()
        if row is None:
            return
        key = choice["actor"]
        design = row.actors.get(key, {}).get("design", {})
        status = "ready" if success else "unavailable"
        if (design.get("id") != choice["id"] or design.get("status") not in ("issued", "ready")
                or design.get("status") == status):
            self.db.rollback()
            return
        try:
            self._save(row, key, {**design, "status": status})
        except StaleDataError:
            self.db.rollback()
