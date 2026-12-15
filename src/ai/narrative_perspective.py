"""Conservative speech attribution for deterministic perspective checks."""

import re
from typing import Iterable, Optional

# Reject unpaired openers and never look past another opener or line break.
# Replacing a quote with a sentence boundary keeps 她说：“好。”我走了。 distinct.
_QUOTED = re.compile(
    r"""“[^“”\n]*”|"[^"\n]*"|'[^'\n]*'|‘[^‘’\n]*’|「[^「」\n]*」|『[^『』\n]*』"""
)
_ATTRIBUTED_SPEECH = re.compile(
    r"(?<![\u3400-\u9fff])(?:"
    r"(?:信|纸条|便条|短信|日记)(?:上|中|里)写(?:着|道)"
    r"|(?P<speaker>[\u3400-\u9fff]{1,8}?)"
    r"(?:在[\u3400-\u9fff]{0,10}(?:[里中上旁下边前后间内]|门口|车站|街角|站台))?"
    r"(?:对自己)?(?:轻声|低声|小声)?"
    r"(?:说道|答道|心想|暗想|告诉自己|写道|说|问|想))"
    r"[，,:：][ \t\u3000]*我[^。！？；….!?;\n]*"
)


def without_attributed_speech(
    text: str, available_people: Optional[Iterable[str]] = None
) -> str:
    """Exclude paired quotations and explicitly attributed first-person speech.

    Unquoted speech must begin immediately after a known speaker's cue or
    an explicit document cue. Never compile user-supplied names as regexes.
    """
    if "我" not in text:
        return text
    narrative = _QUOTED.sub("。", "\n".join(text.splitlines()))
    if "我" not in narrative:
        return narrative

    speakers = {"他", "她"}
    if available_people and not isinstance(available_people, str):
        speakers.update(
            name.strip()
            for name in available_people
            if isinstance(name, str) and len(name) <= 8 and "我" not in name
        )

    def mask_speech(match: re.Match[str]) -> str:
        speaker = match.group("speaker")
        return "。" if speaker is None or speaker in speakers else match.group()

    return _ATTRIBUTED_SPEECH.sub(mask_speech, narrative)
