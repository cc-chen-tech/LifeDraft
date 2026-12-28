"""Validated reading preferences and a small, immutable per-story snapshot."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from typing_extensions import Self

from src.services.minimax_voice_catalog import canonical_voice_id, is_story_voice_supported

# Only unambiguous multi-character readings. A reader's own entries take priority.
_DEFAULTS = {
    "重庆": "chong2 qing4", "银行": "yin2 hang2", "行长": "hang2 zhang3",
    "音乐": "yin1 yue4", "重逢": "chong2 feng2",
    "厦门": "xia4 men2", "长安": "chang2 an1",
}
PAUSE_TAG = re.compile(r"<#(\d{1,2}(?:\.\d{1,2})?)#>")


class Pronunciation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    word: str = Field(min_length=1, max_length=12, pattern=r"^[\u3400-\u9fff]+$")
    pinyin: str = Field(min_length=2, max_length=100)

    @model_validator(mode="after")
    def check_syllables(self) -> Self:
        syllables = self.pinyin.lower().replace("ü", "v").split()
        if len(syllables) != len(self.word) or not all(
            re.fullmatch("[a-z]{1,6}[1-5]", syllable) for syllable in syllables
        ):
            raise ValueError("请给每个汉字填写带声调数字的拼音，音节之间用空格分隔")
        self.pinyin = " ".join(syllables)
        return self


class SpeechPause(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    after: str = Field(min_length=1, max_length=24, pattern=r"^[^<>\r\n#]+$")
    ms: int = Field(strict=True, ge=50, le=3000, multiple_of=10)


class SpeechControls(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pronunciations: list[Pronunciation] = Field(default_factory=list, max_length=32)
    mix_voice_id: Optional[str] = None
    mix_percent: int = Field(default=30, strict=True, ge=1, le=99)
    pauses: list[SpeechPause] = Field(default_factory=list, max_length=8)

    @field_validator("mix_voice_id")
    @classmethod
    def known_voice(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not is_story_voice_supported(value):
            raise ValueError("混音请选用朗读音色库中的音色")
        return canonical_voice_id(value)

    @model_validator(mode="after")
    def unique_rules(self) -> Self:
        if len({p.word for p in self.pronunciations}) != len(self.pronunciations):
            raise ValueError("同一个词只能指定一种读音")
        if len({r.after for r in self.pauses}) != len(self.pauses):
            raise ValueError("同一个词只能指定一种停顿时长")
        return self

    def sample(self) -> str:
        words = [p.word for p in self.pronunciations[:2]]
        if self.pauses and self.pauses[0].after not in words:
            words.append(self.pauses[0].after)
        if not words:
            return "夜色渐深，故事才刚刚开始。"
        return "她在纸上写下" + "、".join(words) + "，然后抬起了头。"


def effective_controls(raw: Any, text: str, voice_id: str, *, narrator: bool = True) -> dict[str, Any]:
    """Avoid sending unrelated names to the provider or invalidating unrelated recordings."""
    raw = raw if isinstance(raw, dict) else {}
    result: dict[str, Any] = {}
    custom = {p["word"]: p["pinyin"] for p in raw.get("pronunciations", []) if p["word"] in text}
    words = {w: v for w, v in _DEFAULTS.items() if w in text and
             not any(word in w or w in word for word in custom)}
    words.update(custom)
    if words:
        result["pronunciations"] = [
            {"word": w, "pinyin": words[w]} for w in sorted(words, key=lambda s: (-len(s), s))
        ]
    other = raw.get("mix_voice_id")
    if narrator and other and other != canonical_voice_id(voice_id):
        result.update(mix_voice_id=other, mix_percent=raw.get("mix_percent", 30))
    pauses = [rule for rule in raw.get("pauses", []) if rule["after"] in text]
    if pauses:
        result["pauses"] = sorted(pauses, key=lambda rule: (-len(rule["after"]), rule["after"]))
    return result


def audio_key(original: str, controls: Any) -> str:
    if not controls:
        return original
    value = json.dumps(["speech-v1", original, controls], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(value.encode()).hexdigest()


def mark_pauses(text: str, controls: dict[str, Any]) -> str:
    rules = controls.get("pauses")
    if not rules or PAUSE_TAG.search(text):
        return text
    protected: set[int] = set()
    for word in controls.get("pronunciations", []):
        for match in re.finditer(re.escape(word["word"]), text):
            protected.update(range(match.start() + 1, match.end()))
    times = {r["after"]: r["ms"] for r in rules}
    output = []
    end = 0
    # Never add silence outside spoken text, inside a dictionary word or
    # adjacent to another pause. Bound added silence even for common characters.
    for match in re.finditer("|".join(map(re.escape, times)), text):
        pos = match.end()
        if pos in protected or not any(c.isalnum() for c in text[end:pos]):
            continue
        if not any(c.isalnum() for c in text[pos:]):
            break
        output.append(text[end:pos] + f"<#{times[match.group()] / 1000:.2f}#>")
        end = pos
        if len(output) == 8:
            break
    return "".join(output) + text[end:]


def apply_controls(
    payload: dict[str, Any], text: str, controls: dict[str, Any], *, websocket: bool,
) -> None:
    if words := controls.get("pronunciations"):
        payload["pronunciation_dict"] = {"tone": [
            item["word"] + "/" + "".join(f"({s})" for s in item["pinyin"].split()) for item in words
        ]}
    if controls.get("pauses"):
        payload["text"] = payload["text"].removesuffix(text) + mark_pauses(text, controls)
    # The long-form asynchronous endpoint has no timbre_weights field.
    if websocket and controls.get("mix_voice_id"):
        voice = payload["voice_setting"]
        weight = controls["mix_percent"]
        payload["timbre_weights"] = [
            {"voice_id": voice["voice_id"], "weight": 100 - weight},
            {"voice_id": controls["mix_voice_id"], "weight": weight},
        ]
        voice["voice_id"] = ""
