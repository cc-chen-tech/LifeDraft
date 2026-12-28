"""Language detection utilities."""

from typing import Any, Dict


def detect_language_from_state(state_data: Dict[str, Any]) -> str:
    """
    读取存档语言，旧档缺失时根据时代描述推断。

    Args:
        state_data: 游戏状态字典，包含 character_settings

    Returns:
        语言代码：'zh' 或 'en'

    Logic:
        - 如果 era_description 全部是 ASCII 字符（不含中文），返回 'en'
        - 否则返回 'zh'（默认）
    """
    explicit = state_data.get("language")
    if isinstance(explicit, str) and explicit in ("zh", "en"):
        return explicit
    character_settings = state_data.get("character_settings", {})
    if not character_settings:
        return "zh"

    era_obj = character_settings.get("era", {})
    era_desc = era_obj.get("era_description", "") if isinstance(era_obj, dict) else ""
    if era_desc and all(ord(c) < 128 for c in era_desc.replace(" ", "")):
        return "en"

    return "zh"
