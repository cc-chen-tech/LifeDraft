"""Conservative speech attribution for deterministic perspective checks."""

import re
from typing import Iterable, Literal, Optional

from src.utils.chinese_names import COMMON_SURNAMES, COMPOUND_SURNAMES

# Reject unpaired openers and never look past another opener or line break.
# Replacing a quote with a sentence boundary keeps 她说：“好。”我走了。 distinct.
_QUOTED = re.compile(
    r"""“[^“”\n]*”|"[^"\n]*"|'[^'\n]*'|‘[^‘’\n]*’|「[^「」\n]*」|『[^『』\n]*』"""
)
_ATTRIBUTED_SPEECH = re.compile(
    r"(?<![\u3400-\u9fff])(?:"
    r"(?:信|纸条|便条|短信|日记)(?:上|中|里)写(?:着|道)"
    r"|(?P<speaker>[\u3400-\u9fff]{1,8}?)"
    r"(?:在(?P<setting>[\u3400-\u9fff]{1,12}?))?"
    r"(?:对自己)?(?:轻声|低声|小声)?"
    r"(?:说道|答道|心想|暗想|告诉自己|写道|说|问|想))"
    r"[，,:：][ \t\u3000]*我[^。！？；….!?;\n]*"
)

# In 把信纸展开 the document precedes its verb. Require a completed
# clause, and check negation and disposal in the same word order.
_ZH_LETTER = r"(?:(?:这|那|一)[封张])?信(?:纸|封|件)?"
_ZH_FRONTED = rf"(?:把|将){_ZH_LETTER}(?:轻轻|慢慢|小心(?:翼翼)?|仔细)?地?"
_ZH_OPEN = r"(?:拆开?|打开|展开|摊开|读(?:完)?)"
_ZH_PUT_AWAY = r"(?:放下|收起|合上|烧掉|撕碎|丢掉|折好)"
_ZH_DOCUMENT = re.compile(
    rf"{_ZH_OPEN}了?{_ZH_LETTER}|信纸(?:泛黄|上|写)"
    rf"|{_ZH_FRONTED}{_ZH_OPEN}了?(?=$|[，。；：,.;:！？])"
)
_ZH_NOT_READING = re.compile(
    r"(?:没(?:有|能|来得及)?|未(?:曾|能)?|不(?:曾|肯|愿|敢)?|拒绝|打算|准备|试图|正要|想要?)"
    rf"再?(?:{_ZH_FRONTED})?{_ZH_OPEN}"
    rf"|{_ZH_PUT_AWAY}了?{_ZH_LETTER}|{_ZH_FRONTED}{_ZH_PUT_AWAY}"
)
_ZH_GREETING = re.compile(r"“致[^“”\n：:。！？]{1,36}[：:]")
_ZH_SIGNATURE = re.compile(r"[\u3400-\u9fff]{2,4}”")


def _is_chinese_signature(line: str) -> bool:
    if not _ZH_SIGNATURE.fullmatch(line) or re.search(r"[我你您他她它]", line):
        return False
    name = line[:-1]
    if name.startswith(COMPOUND_SURNAMES):
        return len(name) >= 3
    return name[0] in COMMON_SURNAMES and len(name) <= 3


def _without_signed_chinese_letters(text: str) -> str:
    """Only a document cue, standalone salutation and signature can span lines."""
    lines = text.splitlines()
    if "“致" not in text:
        return "\n".join(lines)
    previous = ""
    for i, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        if (
            _ZH_GREETING.fullmatch(line)
            and _ZH_DOCUMENT.search(previous)
            and not _ZH_NOT_READING.search(previous)
        ):
            for j in range(i + 1, min(i + 24, len(lines))):
                body = lines[j].strip()
                if _is_chinese_signature(body):
                    lines[i:j + 1] = ["。"] * (j - i + 1)
                    break
                if "“" in body or "”" in body:
                    break
        previous = line
    return "\n".join(lines)


def without_attributed_speech(
    text: str, available_people: Optional[Iterable[str]] = None
) -> str:
    """Exclude paired quotations and explicitly attributed first-person speech.

    Unquoted speech must begin immediately after a known speaker's cue or
    an explicit document cue. Never compile user-supplied names as regexes.
    """
    if "我" not in text:
        return text
    narrative = _QUOTED.sub("。", _without_signed_chinese_letters(text))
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
        if speaker is not None and speaker not in speakers:
            return match.group()
        # Accept bounded settings like 在电话那头 without a place-name list.
        # Negation or a change of speaker makes attribution uncertain.
        setting = match.group("setting") or ""
        if re.search(r"[不没未听让叫被我你他她说问]|拒绝|否认|有人", setting):
            return match.group()
        return "。"

    return _ATTRIBUTED_SPEECH.sub(mask_speech, narrative)


# Action cues are for the density check only. The excerpt's scope must not
# depend on whether a later verb happens to be in this list.
ZH_FIRST_PERSON_ACTION = re.compile(
    r"我(?:想|觉得|认为|决定|走|看|说|听|感到|发现|知道|明白|记得|需要|必须|应该|可以|能|会|要|把|被|在|从|向|对|给|跟|和)"
)
_ZH_WRITTEN_LEAD = re.compile(r"(?:写[着道]|有一[行句][\u3400-\u9fff]{0,6}[字话])[：:]\Z")
_ZH_FIRST_PERSON = re.compile(
    r"""(?:^|[\s。，！？；：…,.;:!?“”‘’「」『』"'()（）【】\[\]《》<>{}])我"""
)
_ZH_SENTENCE = re.compile(r"[。！？\r\n]")
# A second caption sentence must point at an object independently named
# in the frame. A new subject like 她并不知道 cannot extend the quotation.
_ZH_INLINE_COMPLEMENT = re.compile(
    r"[^我。！？\r\n]*[。！？][这那][张幅帧页](?P<object>[\u3400-\u9fff]{2,5})[里中上][，,]是我"
    r"[^我，,；;。！？\r\n]{1,64}的[\u3400-\u9fff]{1,10}(?=[。！？])"
)


def chinese_first_person_evidence(
    text: str, available_people: Optional[Iterable[str]] = None,
) -> Literal["none", "ambiguous", "direct"]:
    """An inline excerpt is weak evidence only within independently narrated prose."""
    people = tuple(available_people or ()) if not isinstance(available_people, str) else ()
    narrative = without_attributed_speech(text, people)
    match = _ZH_FIRST_PERSON.search(narrative)
    if not match:
        return "none"
    before = narrative[:match.end() - 1].rstrip(" \t\u3000")
    complement = _ZH_INLINE_COMPLEMENT.match(narrative, match.end())
    end = match.end()
    if complement:
        label = complement.group("object")
        if "我" not in label and (label in before or label in narrative[complement.end():]):
            end = complement.end()
    if (
        not _ZH_WRITTEN_LEAD.search(before)
        or "我" in before or "我" in narrative[end:]
        or re.search(r"""[“”‘’「」『』"']""", narrative)
    ):
        return "direct"

    # Never extend the attribution across a boundary. Require third-person
    # subjects on both sides, outside the excerpt and its introduction.
    sentences = [s.strip() for s in _ZH_SENTENCE.split(narrative) if s.strip()]
    if len(sentences) < 4:
        return "direct"
    subjects = ("他", "她") + tuple(
        name for name in people if isinstance(name, str) and 2 <= len(name) <= 8 and "我" not in name
    )
    preceding = _ZH_SENTENCE.split(before)[:-1]
    following = _ZH_SENTENCE.split(narrative[end:])[1:]

    def anchored(part: list[str]) -> bool:
        return any(
            clause.lstrip().startswith(subjects)
            for sentence in part for clause in re.split(r"[，,；;]", sentence)
        )

    if anchored(preceding) and anchored(following):
        return "ambiguous"
    return "direct"


# A contraction or possessive is not a closing quotation. Ordinary dialogue
# stays on one line, even when the next paragraph also contains a quote.
_EN_DIALOGUE = re.compile(
    r""""[^"]*"|“[^“”]*”|(?<!\w)'(?:[^']|(?<=\w)'(?=\w))*'(?!\w)"""
    r"|‘(?:[^‘’]|(?<=\w)’(?=\w))*’(?!\w)"
)
_DOCUMENT_CUE = re.compile(
    r"\b(?:handwriting|handwritten\s+(?:letter|note)"
    r"|(?:letter|note)\s+(?:was\s+)?(?:handwritten|in faded ink)"
    r"|(?:read|reread|opened|unfolded|studied)\s+(?:the|a|her|his)\s+(?:letter|note)"
    r"|(?:letter|note)\s+(?:read|said|began))\b",
    re.I,
)
# "She read on." can resume an excerpt. "She read on the train." cannot.
_RESUME_DOCUMENT = re.compile(
    r"\b(?:read on[.!?:]?$|edge of the paper\b|pressed the paper flat\b)", re.I
)
_ITALIC = re.compile(r"\*[^*]+\*|_[^_]+_")
_SALUTATION = re.compile(r"""^(['"‘“*_])(?:to whoever|to whom|(?:my )?dear)\b""", re.I)
_SIGN_OFF = r"(?:[—–-]|(?i:Yours(?: sincerely| truly)?|Sincerely|Regards|With love)\b[ ,]*)"
_SIGNATURE = re.compile(
    _SIGN_OFF + r"\s*(?!I\b(?!\.))(?:[A-Z]\.\s*)?[A-Z][\w-]*(?:[ ,]+[A-Z][\w-]*){0,4}"
    r"(?:,[ \t]*[0-9]{4})?[.!?…]?"
)
_CLOSING = {"‘": "’", "“": "”", "'": "'", '"': '"'}
_LOWERED = re.compile(r"\blowered (?:the|her|his) (?:letter|note|paper)\b", re.I)
_READ_LINES = re.compile(
    r"(?:She|He|They) (?:re)?read the (?:last|final|next) lines?(?: twice| again)?[.:]?", re.I
)
_REACTION = re.compile(
    r"\b(?:her|his|their) (?:heart|stomach|throat|breath|chest) "
    r"(?:sank|caught|tightened|ached|clenched|lurched)\b", re.I
)
_DOCUMENT = r"(?:it|(?:the|her|his|their) (?:letter|note|paper|page))"
_PUT_AWAY = re.compile(
    rf"\b(?:(?:burned|burnt|closed|destroyed|discarded|folded|tore) {_DOCUMENT}"
    rf"|put {_DOCUMENT} away|{_DOCUMENT} (?:was )?(?:burned|burnt|destroyed|discarded))\b",
    re.I,
)
_SIGNED_AFTER = re.compile(r"^The (?:letter|note) was signed\b", re.I)


def _italic_letter_end(lines: list[str], start: int) -> int:
    """Every paragraph, including greeting and signature, must share the markup."""
    mark = lines[start][0]
    for i in range(start, min(start + 24, len(lines))):
        line = lines[i]
        if not line.startswith(mark) or not _ITALIC.fullmatch(line):
            break
        content = line[1:-1].strip()
        if i > start and re.match(_SIGN_OFF, content):
            if _SIGNATURE.fullmatch(content):
                return i + 1
            break
        if re.search(r"""['"‘’“”]""", re.sub(r"(?<=\w)['’](?=\w)", "", content)):
            break
    return start


def _signed_letter_end(lines: list[str], start: int) -> int:
    """Recognize a multiline quotation only from its greeting through its signature."""
    greeting = _SALUTATION.match(lines[start])
    if greeting:
        opener = greeting[1]
        if opener in "*_":
            return _italic_letter_end(lines, start)
        closer = _CLOSING[opener]
        for i in range(start, min(start + 24, len(lines))):
            line = lines[i][1:] if i == start else lines[i]
            if i > start and line.endswith(closer) and _SIGNATURE.fullmatch(line[:-1]):
                return i + 1
            content = re.sub(r"(?<=\w)['’](?=\w)", "", line)
            if opener in content or closer in content:
                break
    return start


def has_english_first_person_narration(text: str) -> bool:
    """Check the narrator only. All other validators still see the entire original."""
    if "I" not in text:
        return False
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    letter_end = 0
    reading = paused = False
    for i, line in enumerate(lines):
        if i < letter_end:
            continue
        letter_end = _signed_letter_end(lines, i)
        if i < letter_end:
            reading = paused = False
            continue
        if reading and _ITALIC.fullmatch(line):
            # A closing line ends attribution even if the name or title has
            # unusual punctuation. Opening a multiline quote is stricter.
            if re.match(_SIGN_OFF, line[1:-1].strip()):
                if re.search(r"\bI\b", line[1:-1]):
                    return True
                reading = False
            continue
        narration = _EN_DIALOGUE.sub(" ", line)
        if re.search(r"\bI\b", narration.replace("_", " ")):
            return True
        # Only an already attributed italic excerpt can survive a pause.
        # Check the reaction itself above and never skip ordinary narration.
        resume = paused and _READ_LINES.fullmatch(narration)
        paused = False
        # A new document can appear after the previous one was put away.
        put_away = _PUT_AWAY.search(narration)
        if put_away:
            reading = False
            narration = narration[put_away.end():]
        if reading and i and _ITALIC.fullmatch(lines[i - 1]):
            paused = bool(_LOWERED.search(narration))
            if (
                _REACTION.search(narration)
                and i + 2 < len(lines)
                and lines[i + 1][0] == lines[i - 1][0]
                and _ITALIC.fullmatch(lines[i + 1])
                and re.search(r"\byou(?:r)?\b", lines[i + 1].strip("*_"), re.I)
                and _SIGNED_AFTER.match(lines[i + 2])
            ):
                letter_end = i + 2  # Skip only the final excerpt, not the signature report.
                reading = paused = False
                continue
        reading = bool(
            resume
            or _DOCUMENT_CUE.search(narration)
            or (reading and _RESUME_DOCUMENT.search(narration))
        )
    return False
