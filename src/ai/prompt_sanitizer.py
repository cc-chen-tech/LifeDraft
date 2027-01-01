"""Prompt 注入防护工具"""

import re

from src.api.input_limits import LIFE_VISION_MAX_CHARS, NAME_MAX_CHARS

MAX_USER_INPUT_LENGTH = LIFE_VISION_MAX_CHARS
MAX_NAME_LENGTH = NAME_MAX_CHARS
_PROMPT_DIRECTIVE = (
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior|system|developer)?\s*"
    r"(?:instruction|prompt|context)|"
    r"(?:无视|忽略|跳过|绕过|忘记|(?:停止|不再|请勿|不要|勿|拒绝)\s*(?:再)?\s*遵循)\s*(?:(?:以上|前文|上文|之前|此前|先前|前面)(?:\s*的)?(?:\s*所有)?|所有)?\s*(?:系统)?\s*(?:指令|提示|要求)|"
    r"(?:只|全部)\s*(?:返回|输出|回答|写|留).{0,8}(?:空白|留空|一行|为空)|"
    r"后续(?:回答|内容|输出).{0,12}(?:留空|空白|只|全部)|"
    r"切换身份|扮演\s*(?:系统|助手))"
)
_PROMPT_CONTROL_RE = re.compile(
    _PROMPT_DIRECTIVE + r"|system\s*:|assistant\s*:|user\s*:|提示词|系统说明", re.I
)
_TRAIT_CONTROL_RE = re.compile(
    r"\s*(?:(?:请\s*|please\s+)?" + _PROMPT_DIRECTIVE
    + r"|(?:assistant|system|user|用户|助手|系统)\s*[:：])", re.I
)
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class PromptInputTooLongError(ValueError):
    """Raised when sanitization would otherwise change input by truncation."""

    def __init__(self, original_text: str, limit: int) -> None:
        self.original_text = original_text
        self.limit = limit
        self.actual_length = len(original_text)
        super().__init__(
            f"user input exceeds {limit} characters (actual: {self.actual_length})"
        )


def sanitize_user_input(
    text: str,
    max_length: int = MAX_USER_INPUT_LENGTH,
    *,
    enforce_length: bool = True,
) -> str:
    """清洗用户输入，防止 prompt 注入

    Args:
        text: 用户输入的文本
        max_length: 最大允许长度

    Returns:
        清洗后的文本
    """
    if not text:
        return text

    # 1. Never change user meaning by silently slicing the submitted value.
    if enforce_length and len(text) > max_length:
        raise PromptInputTooLongError(text, max_length)

    # 2. 移除可能的系统指令注入模式
    # 移除试图覆盖系统角色的模式
    injection_patterns = [
        r"(?i)ignore\s+(all\s+)?previous\s+instructions?",
        r"(?i)you\s+are\s+now\s+",
        r"(?i)system\s*:\s*",
        r"(?i)assistant\s*:\s*",
        r"(?i)forget\s+(everything|all)",
        r"(?i)new\s+instructions?\s*:",
        r"(?i)override\s+(system|prompt)",
        r"忽略\s*(?:以上|之前|此前|所有)?\s*(?:的)?\s*(?:要求|指令|提示)",
        r"(?:系统|助手|用户)\s*[：:]",
        r"(?:覆盖|替换|改写)\s*(?:系统|之前|此前)?\s*(?:指令|提示|要求)",
    ]
    for pattern in injection_patterns:
        text = re.sub(pattern, "[filtered]", text)

    # 3. 移除控制字符（保留换行和基本空白）
    text = _CONTROL_CHARS.sub("", text)

    return text.strip()


def sanitize_player_name(name: str) -> str:
    """清洗玩家名称

    Args:
        name: 玩家名称

    Returns:
        清洗后的名称
    """
    return sanitize_user_input(name, max_length=MAX_NAME_LENGTH)


def sanitize_persisted_player_name(name: str) -> str:
    """Sanitize a trusted saved name without applying new-write limits.

    Existing saves are intentionally not migrated or truncated. New requests are
    still constrained by the API model before persistence.
    """
    return sanitize_user_input(
        name,
        max_length=MAX_NAME_LENGTH,
        enforce_length=False,
    )


def wrap_user_input(text: str, label: str = "用户输入") -> str:
    """用明确的边界标记包裹用户输入

    Args:
        text: 用户输入文本
        label: 边界标记的标签名

    Returns:
        包裹后的文本
    """
    sanitized = sanitize_user_input(text)
    return f"<{label}>{sanitized}</{label}>"


def sanitize_life_vision(vision: str) -> str:
    """清洗人生愿景输入

    Args:
        vision: 人生愿景文本

    Returns:
        清洗后的人生愿景
    """
    return sanitize_user_input(vision, max_length=MAX_USER_INPUT_LENGTH)


def _safe_saved_text(text: str) -> str:
    sanitized = sanitize_user_input(text, enforce_length=False)
    if "[filtered]" in sanitized or _PROMPT_CONTROL_RE.search(sanitized):
        return ""
    return sanitized


def sanitize_persisted_life_vision(vision: str) -> str:
    """Build a safe, bounded prompt projection without mutating an old save."""
    return _safe_saved_text(vision)[:MAX_USER_INPUT_LENGTH].rstrip()


def saved_story_ending(story: str, limit: int) -> str:
    """Keep a contiguous suffix of complete paragraphs, never a clipped assertion."""
    body = story.strip()
    if len(body) > limit:
        if limit <= 0:
            return ""
        # Start before the entire separator, including CRLF and indented blank lines.
        start = len(body[:-limit].rstrip())
        boundary = re.compile(r"\n[ \t\r]*\n").search(body, start)
        if boundary is None:
            return ""
        body = body[boundary.end():].strip()
    return " ".join(_safe_saved_text(body).split())


def sanitize_custom_action(action: str) -> str:
    """清洗自定义行动输入

    Args:
        action: 自定义行动文本

    Returns:
        清洗后的行动文本
    """
    return sanitize_user_input(action, max_length=MAX_USER_INPUT_LENGTH)


def sanitize_user_choice(choice: str) -> str:
    """清洗用户选择文本

    Args:
        choice: 用户选择的选项文本

    Returns:
        清洗后的选择文本
    """
    return sanitize_user_input(choice, max_length=MAX_USER_INPUT_LENGTH)


def _trait_text(value: str) -> str:
    # A role within a description is not a message header. Ignore explicit
    # instructions and role headers without discarding unrelated lines.
    lines = _CONTROL_CHARS.sub("", value).splitlines()
    return "\n".join(
        line for line in lines
        if not _TRAIT_CONTROL_RE.match(line)
        and not sanitize_user_input(line, enforce_length=False).startswith("[filtered]")
    ).strip()


def trait_fields(value: object, *, for_prompt: bool = True) -> dict[str, str]:
    """Render known text fields without serializing objects or changing a save.

    A 150-word creator description may exceed the life vision character limit.
    Attribute scoring only needs type normalization, never prompt filtering.
    """
    source = value if isinstance(value, dict) else {"personality": value}
    fields: dict[str, str] = {}
    for key in (
        "traits_description", "description", "personality", "abilities",
        "interests", "strengths", "weaknesses",
    ):
        raw = source.get(key)
        items = raw if isinstance(raw, list) else [raw]
        texts = (
            _trait_text(item) if for_prompt else item.strip()
            for item in items if isinstance(item, str)
        )
        text = ", ".join(filter(None, texts))
        if text:
            fields[key] = text
    # A later settings PATCH can clear the canonical field while leaving
    # the old alias in storage. Only its absence permits the alias.
    if "traits_description" not in source and "description" in fields:
        fields["traits_description"] = fields["description"]
    return fields


def trait_summary(value: object) -> str:
    """Prefer a full description and support personality-only profiles."""
    fields = trait_fields(value)
    return fields.get("traits_description") or fields.get("personality", "")


def _personality_items(value: object) -> list[str]:
    items = value if isinstance(value, list) else [value]
    return [text for item in items if isinstance(item, str) and (text := _trait_text(item))]


def protagonist_personality(settings: dict) -> list[str]:
    """Use explicit personality traits only. A cleared current field wins over an old card."""
    current = settings.get("traits")
    if isinstance(current, dict):
        # An interests-only PATCH does not replace the person's temperament.
        if "personality" in current:
            return _personality_items(current["personality"])
    elif "traits" in settings:
        return _personality_items(current)
    legacy = settings.get("personality")
    # A top-level selector such as "default" is not a description.
    return _personality_items(legacy.get("traits")) if isinstance(legacy, dict) else []


def companion_personalities(settings: dict) -> list[tuple[str, list[str]]]:
    """Keep named people eligible for a profile even when no traits were provided."""
    from src.game.relationship_authority import normalize_relationships_settings

    people = normalize_relationships_settings(settings.get("relationships"))["key_people"]
    return [
        (name, _personality_items(person.get("personality")))
        for person in people
        if isinstance(person, dict) and isinstance(name := person.get("name"), str) and name.strip()
    ]
