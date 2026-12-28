"""Private per-character recipes made from supported catalogue voices."""

from __future__ import annotations

import hashlib
import re
from typing import Any, Optional

Record = dict[str, Any]

# Use only a limited description of how someone sounds. A biography can also
# include private facts, quoted instructions and names of unrelated people.
_TONES = (
    ("低沉|浑厚|低哑|低音|低缓", "低沉", -1),
    ("清亮|清脆|明亮|高亢|明快", "清亮", 1),
    ("温润|温和|亲切|儒雅", "温润", 0),
    ("柔和|温柔|轻柔|细腻|腼腆", "柔和", 0),
    ("沙哑|沙质|粗犷|粗粝", "略带沙质", -1),
    ("冷静|冷峻|果断|严肃|威严|沉稳", "沉稳", -1),
    ("活泼|热情|开朗|好奇|爽朗", "明快", 1),
)
_MANNERS = (
    ("干练|果断|利落|警官|军官", "咬字利落，收尾干脆"),
    ("安静|内向|内敛|克制|含蓄|文静", "说话克制，句尾轻收"),
    ("缓慢|从容|慢条斯理|不紧不慢|沉稳", "从容舒缓，停连清楚"),
    ("爽朗|热情|活泼|开朗|外向", "语气明朗，节奏轻快"),
    ("温和|耐心|亲切|温柔|慈祥", "语气亲切，吐字舒缓"),
)


def recipe(
    key: str, phase: str, person: Record, primary: str, gender: str, tone: str,
    alternatives: list[str], actors: dict[str, Record], pitch: int, pace: float,
) -> Record:
    """Reserve a reproducible blend, keeping its main voice recognisable."""
    description = person["description"] + " " + person.get("speaking_style", "")
    identity = description + " " + person.get("identity_label", "")
    color, offset = next(
        ((label, shift) for regex, label, shift in _TONES if re.search(regex, description)),
        (tone, 0),
    )
    manner = next((value for regex, value in _MANNERS if re.search(regex, identity)), "语速适中，吐字自然")
    result: Record = {
        "primary": primary, "gender": gender, "color": color, "manner": manner,
        "phase": phase, "pitch": max(-3, min(3, pitch + offset)),
    }
    if not alternatives:
        # For a single suitable voice, vary delivery within the same small
        # limits as normal dialogue. Never borrow an adult voice for a child.
        taken = {
            (t["pitch"], t.get("pace", pace))
            for other, actor in actors.items() if other != key
            for t in actor.get("timbres", {}).values() if t.get("primary") == primary and not t.get("blend")
        }
        base_pace = min(1.03, max(0.97, pace))
        for rate in (base_pace, 0.97, 1.03, 0.99, 1.01, 1.02, 0.98):
            for shift in (result["pitch"], 0, 2, -2, 1, -1, 3, -3):
                if (shift, rate) not in taken:
                    result.update(pitch=shift, pace=rate)
                    return result
        return result
    # A stable seed spreads even identical twins across the available range.
    # Check the actual saved assignments too, including actors who are offstage.
    used = {
        (t["blend"]["mix_voice_id"], t["blend"]["mix_percent"])
        for other, actor in actors.items() if other != key
        for t in actor.get("timbres", {}).values() if t.get("primary") == primary and t.get("blend")
    }
    seed = hashlib.sha256(f"{key}/{color}/{manner}".encode()).digest()
    first = (seed[0] % 15) + (0 if offset < 0 else 5 if offset == 0 else 10)
    choices = (
        (voice, 14 + (first + i * 7) % 25)
        for voice in alternatives for i in range(25)
    )
    secondary, share = next((choice for choice in choices if choice not in used),
                            (alternatives[0], 14 + first))
    result["blend"] = {"mix_voice_id": secondary, "mix_percent": share}
    return result


def active_recipe(actor: Record) -> Optional[Record]:
    if actor.get("manual"):
        return None
    sound = actor.get("timbres", {}).get(actor.get("current_phase"))
    return sound if isinstance(sound, dict) else None
