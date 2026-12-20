"""Text quality helpers for generated narrative."""

from __future__ import annotations

import re
from typing import Optional

from src.ai.professional_risk import apply_professional_risk_guardrail


def normalize_chinese_punctuation(text: Optional[str]) -> Optional[str]:
    """Normalize obvious English punctuation artifacts in Chinese prose."""
    if text is None:
        return None
    if not text:
        return text

    normalized: str = text

    # 英文括号、引号与句点类统一
    normalized = normalized.replace("(", "（").replace(")", "）")

    quote_char_count = 0
    quote_converted_chars: list[str] = []
    for char in normalized:
        if char == '"':
            quote_char_count += 1
            quote_converted_chars.append("“" if quote_char_count % 2 == 1 else "”")
        else:
            quote_converted_chars.append(char)
    normalized = "".join(quote_converted_chars)

    normalized = re.sub(r"\.{2,}", lambda m: "。" * len(m.group(0)), normalized)
    normalized = normalized.replace(".", "。")
    numeric_comma = "\uFFF0"
    normalized = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", numeric_comma, normalized)
    normalized = normalized.replace(",", "，").replace(numeric_comma, ",")
    normalized = normalized.replace("?", "？")
    normalized = normalized.replace("!", "！")
    normalized = normalized.replace(";", "；")
    normalized = normalized.replace(":", "：")

    # 典型对话片段兼容
    normalized = normalized.replace("：\"", "：“")
    normalized = normalized.replace(':"', "：“")
    normalized = normalized.replace('",', "”，")
    normalized = normalized.replace('."', "。”")
    normalized = normalized.replace('?"', "？”")
    normalized = normalized.replace('!"', "！”")

    # 清理标点后多余空格
    # Keep paragraph breaks: \s also matches newlines and erases model output structure.
    normalized = re.sub(r"([：，。！？；])[ \t]+([^\n])", r"\1\2", normalized)
    return normalized


# Only strip verifiable state records. Substrings such as "供暖系统："
# or a sentence discussing rules are ordinary prose, including in brackets.
_STAT_NAME = r"(?:energy|mood|knowledge|wealth|精力值?|情绪值?|知识值?|财富值?)(?:\s*[:：])?\s*"
_STAT = rf"{_STAT_NAME}[+-]\s*\d+"
_VALUE = rf"{_STAT_NAME}(?:[+-]\s*)?\d+"
_VALUES = rf"{_VALUE}(?:\s*[,，、;；]\s*{_VALUE})*"
_LABEL = r"(?:状态栏?|系统|数值|判定)"
# Absolute numbers require an explicit label and a complete record, never
# just a word next to a number (e.g. a sign reading "Energy 80").
STATE_RECORD = re.compile(
    rf"【{_LABEL}[:：]\s*{_VALUES}\s*】"
    rf"|(?:【{_LABEL}】|(?:^|(?<=[。！？\n]))(?:系统判定|状态栏?|系统|数值|判定)[:：])"
    rf"\s*{_VALUES}(?=[ \t]*(?:[。！？\r\n]|$))",
    re.I,
)
INTERNAL_STATE_PATTERNS = [
    STATE_RECORD,
    re.compile(
        rf"(?:【{_LABEL}】\s*|(?:系统判定|状态栏|系统|数值|判定)[:：]\s*)?"
        rf"(?<![a-zA-Z]){_STAT}(?:\s*[,，、;；]\s*{_STAT})*",
        re.I,
    ),
]


def has_prose(text: str) -> bool:
    """An otherwise successful reply can contain just punctuation or whitespace."""
    return any(char.isalnum() for char in text)


def validate_narrative_quality(
    text: str,
    language: str = "zh",
    perspective: str = "second",
    min_chars: Optional[int] = None,
    max_chars: Optional[int] = None,
) -> list[str]:
    """Return deterministic quality issues that should never leak into narrative."""
    issues: list[str] = []
    stripped = text.strip()
    if min_chars is not None and min_chars > 0 and len(stripped) < min_chars:
        issues.append("story_too_short")
    if max_chars is not None and max_chars > 0 and len(stripped) > max_chars:
        issues.append("story_too_long")

    if any(pattern.search(text) for pattern in INTERNAL_STATE_PATTERNS):
        issues.append("internal_state_leak")

    if language == "zh" and perspective == "second":
        has_second_person = bool(re.search(r"(^|[。！？\n])\s*你", text))
        has_first_person = bool(re.search(r"(^|[。！？\n])\s*我", text))
        if has_second_person and has_first_person:
            issues.append("mixed_perspective")

    paragraphs = [p.strip() for p in re.split(r"\n\s*\n|\n", text) if p.strip()]
    short_paragraphs = [p for p in paragraphs if len(p) <= 12]
    if len(paragraphs) >= 5 and len(short_paragraphs) / len(paragraphs) > 0.6:
        issues.append("over_fragmented_paragraphs")

    return issues


def _remove_internal_state_leaks(text: str) -> str:
    cleaned = text
    for pattern in INTERNAL_STATE_PATTERNS:
        cleaned = pattern.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _merge_over_fragmented_lines(text: str) -> str:
    blocks = re.split(r"\n\s*\n", text)
    merged_blocks: list[str] = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue

        current = ""
        paragraphs: list[str] = []
        for line in lines:
            if not current:
                current = line
            elif len(current) < 80 and len(line) <= 40:
                current += line if current.endswith(("“", "‘")) else line
            else:
                paragraphs.append(current)
                current = line
        if current:
            paragraphs.append(current)
        merged_blocks.append("\n\n".join(paragraphs))
    return "\n\n".join(merged_blocks)


def _close_unbalanced_chinese_quotes(text: str) -> str:
    if text.count("“") > text.count("”"):
        return text.rstrip() + "”"
    return text


def normalize_generated_story(
    text: str,
    language: str = "zh",
    perspective: str = "second",
) -> str:
    """Normalize generated prose before it is shown or persisted."""
    normalized = text.strip()
    if language == "zh":
        normalized = normalize_chinese_punctuation(normalized) or normalized
    normalized = _remove_internal_state_leaks(normalized)

    issues = validate_narrative_quality(normalized, language=language, perspective=perspective)
    if "over_fragmented_paragraphs" in issues:
        normalized = _merge_over_fragmented_lines(normalized)

    normalized = re.sub(r"[ \t]+\n", "\n", normalized)
    normalized = re.sub(r"\n{3,}", "\n\n", normalized)
    if language == "zh":
        normalized = _close_unbalanced_chinese_quotes(normalized)
    normalized = apply_professional_risk_guardrail(normalized, language=language)
    return normalized.strip()
