"""Read complete prose responses without interpreting syntax inside a story."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any, Optional

# Older Chinese output went through punctuation normalization before caching.
# Only translate delimiters, never the commas or colons within a string value.
_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|“(?:\\.|[^”\\])*”|[：，]')


def _delimiter(match: re.Match[str]) -> str:
    token = match[0]
    if token.startswith("“"):
        return '"' + token[1:-1] + '"'
    return {"：": ":", "，": ","}.get(token, token)


_OBJECT_START = re.compile(r'"?(?:\[\s*)*(?:"\s*)?\{\s*')
_MARKDOWN = re.compile(r"(`{3,}|~{3,})(?:[ \t]*json)?\s*", re.IGNORECASE)


def _nonspace(text: str, i: int) -> int:
    while i < len(text) and text[i].isspace():
        i += 1
    return i


def _unique_object(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    # An ambiguous object is still a protocol document. Never pick its last body.
    data = dict(fields)
    return data if len(data) == len(fields) else {}


def _partial_object(decoder: json.JSONDecoder, text: str, start: int) -> bool:
    marker = _OBJECT_START.match(text, start)
    if not marker:
        return False
    key = marker.end()
    if key == len(text) or text.startswith(("\\", "“"), key):
        return True
    if text[key] != '"':
        return False
    try:
        _, end = decoder.raw_decode(text, key)
    except ValueError:
        return True
    # A standalone stage label like {"At the gate"} is not an object.
    end = _nonspace(text, end)
    return end == len(text) or text[end] == ":"


def _broken_list_end(decoder: json.JSONDecoder, text: str, start: int) -> Optional[int]:
    """Find the boundary of a cut or badly delimited list of quoted choices."""
    if text[start] != "[":
        return None
    pos = _nonspace(text, start + 1)
    separated = False
    while text.startswith('"', pos):
        try:
            _, end = decoder.raw_decode(text, pos)
        except ValueError:
            return len(text) if separated else None
        pos = _nonspace(text, end)
        # The grammar can also lose a comma between two quoted fields.
        if not text.startswith((",", '"', "“"), pos):
            break
        separated = True
        while text.startswith(",", pos):
            pos = _nonspace(text, pos + 1)
    if separated:
        if pos == len(text) or text.startswith("“", pos):
            return len(text)
        if text.startswith("]", pos):
            return pos + 1
    # Bracketed dialogue or a label followed by prose is not an options list.
    return None


def _read_documents(text: str, *, normalized: bool = False) -> Any:
    """Recognize a whole protocol response; preserve quoted documents in prose."""
    decoder = json.JSONDecoder(object_pairs_hook=_unique_object)
    offset = 0
    while True:
        fence = _MARKDOWN.match(text, offset)
        start = fence.end() if fence else offset
        if not text.startswith(("{", "[", '"'), start):
            return {} if not any(c.isalnum() for c in text[start:]) else None
        try:
            value, end = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            # A partial JSON key/value pair is structural evidence. A bracket
            # or a quotation by itself is still allowed in a story.
            if not normalized:
                raise
            # A damaged array can be followed by more documents or real
            # prose. Resume at its own closing bracket to distinguish them.
            boundary = _broken_list_end(decoder, text, start)
            if boundary is None:
                return {} if _partial_object(decoder, text, start) else None
            value, end = {}, boundary
        end = _nonspace(text, end)
        if fence:
            delimiter = fence[1]
            if not text.startswith(delimiter, end):
                return {} if isinstance(value, (dict, list)) else None
            end += len(delimiter)
            while text.startswith(delimiter[0], end):
                end += 1
            end = _nonspace(text, end)
        if end == len(text) and not offset:
            return value
        # A final line of ordinary dialogue is prose too. An encoded
        # document, even as the last string, is still a protocol response.
        if isinstance(value, str) and _envelope(value) is None:
            if end != len(text) or any(c.isalnum() for c in value):
                return None
        if end == len(text):
            return {}
        offset = end


def _document(text: str) -> Any:
    stripped = text.strip().strip("\ufeff").strip()
    if not stripped.startswith(("{", "[", '"', "```", "~~~")):
        return None
    try:
        return _read_documents(stripped)
    except (ValueError, RecursionError):
        return _read_documents(_TOKEN.sub(_delimiter, stripped), normalized=True)


def _envelope(text: str) -> Optional[dict[str, Any]]:
    # At most two quoted layers around the actual document. Check a single
    # bracketed line the same way as dialogue, without searching inside prose.
    for _ in range(3):
        data = _document(text)
        if isinstance(data, list):
            if len(data) != 1 or not isinstance(data[0], (dict, str)):
                return {}
            data = data[0]
        if not isinstance(data, str):
            return data if isinstance(data, dict) else None
        text = data
    return {}


def narrative_body(text: Any, field: str = "event_description", *, fragment: bool = False) -> str:
    """Unwrap only an entire document with one explicit, nonempty prose field."""
    if not isinstance(text, str):
        return ""
    data = _envelope(text)
    if data is not None:
        fields = {field, "story", "story_text"}
        if field == "rewritten_story":
            fields.update(("new_story", "event_description"))
        values = [data[name] for name in fields if name in data]
        if len(values) != 1 or not isinstance(values[0], str) or _envelope(values[0]) is not None:
            return ""
        text = values[0]
    # A raw or wrapped continuation can consist of just a closing quote.
    # Check the unwrapped text so this never relaxes the chapter contract.
    if fragment or field == "replacement":
        return text if text.strip() else ""
    return text if any(char.isalnum() for char in text) else ""


def is_plain_narrative(text: Any, field: str = "event_description") -> bool:
    """Cached content must already match the exact body used for its options and media."""
    return isinstance(text, str) and bool(text) and narrative_body(text, field) == text


class MissingNarrativeBody(ValueError):
    """No standalone body could be recovered from a prose response."""


def require_narrative(text: Any, field: str) -> str:
    body = narrative_body(text, field)
    if not body:
        raise MissingNarrativeBody("Empty narrative body")
    return body


def hold_preview(fragment: str) -> bool:
    """Buffer uncertain starts until the entire response can be checked."""
    return fragment.lstrip().startswith(("{", "[", "`", "~~~", '"', "\ufeff")) or not any(
        char.isalnum() for char in fragment
    )


def opening_stream(chunks: Iterator[Any]) -> Iterator[Any]:
    """Keep legacy SDK chunks intact on the usual path, including their stop reason."""
    held: list[Any] = []
    parts: list[str] = []
    finish = None
    for chunk in chunks:
        choices = getattr(chunk, "choices", None)
        if choices:
            finish = choices[0].finish_reason or finish
        elif isinstance(chunk, str):
            finish = "stop"
        delta = getattr(choices[0], "delta", None) if choices else None
        fragment = chunk if isinstance(chunk, str) else getattr(delta, "content", None)
        held.append(chunk)
        if not fragment:
            continue
        if not parts and fragment.strip() and not hold_preview(fragment):
            yield from held
            yield from chunks
            return
        parts.append(fragment)
    text = "".join(parts)
    body = require_narrative(text, "opening_story")
    if body == text:
        yield from held
    elif finish == "stop":
        yield body
    else:
        raise ValueError("Incomplete opening story")
