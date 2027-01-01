"""Keep generated identity fields aligned on an explicit player rename."""

import re
from typing import Any


def looks_like_generated_session_name(name: str) -> bool:
    return bool(re.search(r"(测试|test|heartbeat|心跳).*\d", name, re.IGNORECASE))


def renamed_profile(
    settings: dict[str, Any], previous: Any, current: str,
) -> dict[str, Any]:
    """Update only mirrors of the previous player name, never authored people or prose."""
    if not isinstance(previous, str) or not previous.strip() or current == previous:
        return settings
    if looks_like_generated_session_name(current):
        return settings

    def mirrors(fields: dict[str, Any]) -> dict[str, Any]:
        return {
            key: current for key in ("name", "player_name")
            if fields.get(key) == previous
        }

    result = {**settings, **mirrors(settings)}
    for section in ("identity", "basic", "profile"):
        details = settings.get(section)
        if isinstance(details, dict) and (changes := mirrors(details)):
            result[section] = {**details, **changes}
    return result
