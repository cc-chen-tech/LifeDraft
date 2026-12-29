"""Optional evidence for an unfinished sentence in an existing consistency check."""

from __future__ import annotations

import re

_BOUNDARY = re.compile(r"""[。！？.!?][”’"'」』）)]*|[\r\n]""")


def needs_ending_review(text: str) -> bool:
    """Ask about a boundary, never infer a grammatical error from a word."""
    if not isinstance(text, str) or not (end := text.rstrip()):
        return False
    if end[-1] in "，,、：:；;":
        end = end[:-1].rstrip()
    if not end or not end[-1].isalnum():
        return False
    # A signature can follow the last sentence without its own full stop.
    return not _BOUNDARY.split(end)[-1].lstrip().startswith(("—", "–", "--"))
