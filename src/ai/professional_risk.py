"""Deterministic guardrails for professional-risk guarantees in generated text.

The detector deliberately requires a professional domain marker and a strong
guarantee in the same sentence.  This keeps ordinary fictional danger and
uncertain discussions of law or medicine untouched.
"""

from __future__ import annotations

import re
from typing import Iterator, Literal, Optional

from src.ai.ending_review import needs_ending_review
from src.ai.quoted_passages import quoted_passages

RiskDomain = Literal["legal", "medical"]

_LEGAL_DOMAIN = re.compile(
    r"竞业|法律|律师|合规|规避|监管|法规|审批|实际控制|代持|亲属名义|"
    r"母亲名义|父亲名义|父母名义|政策|备案|认证|税务|"
    r"\b(?:lawyer|legal|compliance|compliant|non[- ]?compete|regulat(?:ion|ory)|"
    r"actual control|beneficial owner|relative(?:'s)? name)\b",
    re.IGNORECASE,
)
_MEDICAL_DOMAIN = re.compile(
    r"治疗|病情|医疗|医生|用药|药物|手术|透析|诊断|疗效|"
    r"\b(?:medical|medicine|doctor|clinician|treatment|therapy|surgery|"
    r"diagnosis|drug|medication|dialysis)\b",
    re.IGNORECASE,
)
# Explicit risk/safety assertions can continue a qualified statement.
# General assurances require professional context in their own clause.
_ZH_EXPLICIT = (
    r"零风险|无风险|没有风险|几乎(?:没有|不存在).{0,4}风险|风险几乎为零|"
    r"风险可控|保证合法|完全合法|绝对合法|合法合规(?:的路径)?|确保合规|合规路径|"
    r"绝对安全|保证不会有任何风险|不会有任何风险"
)


def _compound_forms(phrase: str) -> tuple[str, str]:
    """Use both spellings of compound modifiers in previews and final checks."""
    return phrase.replace(" ", "-"), phrase


_EN_PHRASES = (
    *_compound_forms("zero risk"), "no risk", *_compound_forms("risk free"),
    "guaranteed legal", "guaranteed compliant", "guaranteed safe",
    "completely legal", "absolutely legal", "absolutely safe", "compliant path",
)
_EN_EXPLICIT = r"\b(?:" + "|".join(map(re.escape, _EN_PHRASES)) + r")\b"
_PREVIEW_STARTS = sorted({phrase.split()[0] for phrase in _EN_PHRASES if " " in phrase})
_EN_PARTIAL = re.compile(r"\b(?:" + "|".join(_PREVIEW_STARTS) + r") \Z", re.IGNORECASE)
_EXPLICIT_GUARANTEE = _ZH_EXPLICIT + "|" + _EN_EXPLICIT
_ZH_GUARANTEE = re.compile(_ZH_EXPLICIT + r"|万无一失|肯定没问题")
_EN_GUARANTEE = re.compile(_EN_EXPLICIT + r"|\bfoolproof\b", re.IGNORECASE)
_GUARANTEE = re.compile(_ZH_GUARANTEE.pattern + "|" + _EN_GUARANTEE.pattern, re.IGNORECASE)


_ZH_LEGAL_CAUTION = (
    "现实中的法律与合规结论取决于具体事实；涉及亲属名义、实际控制、利益冲突或"
    "规避义务时尤其存在风险，应由有资质的法律专业人士复核。"
)
_ZH_MEDICAL_CAUTION = (
    "医疗结果因个体情况而异，安全性和疗效均不能预先保证，应由有资质的医疗专业人士评估。"
)
_EN_LEGAL_CAUTION = (
    " Real-world legal and compliance outcomes depend on the specific facts; arrangements involving "
    "a relative's name, actual control, conflicts of interest, or evasion of obligations carry risk "
    "and should be reviewed by a qualified legal professional."
)
_EN_MEDICAL_CAUTION = " Medical outcomes vary by individual and cannot be guaranteed; consult a qualified medical professional."


def _domain_for_sentence(sentence: str) -> Optional[RiskDomain]:
    if _LEGAL_DOMAIN.search(sentence):
        return "legal"
    if _MEDICAL_DOMAIN.search(sentence):
        return "medical"
    return None


def hold_for_professional_context(fragment: str) -> bool:
    """Defer a preview, never reject prose, while its attribution is missing."""
    return bool(_GUARANTEE.search(fragment) or _EN_PARTIAL.search(fragment))


def find_unsafe_professional_claims(text: str, language: str = "auto") -> list[str]:
    """Return sentences that combine professional advice with a guarantee."""
    del language  # Patterns intentionally recognize both supported languages.
    return [
        sentence.strip()
        for sentence in re.split(r"(?<=[。！？!?；;\n])|(?<=[.])\s+", text or "")
        if sentence.strip()
        and _domain_for_sentence(sentence)
        and _GUARANTEE.search(sentence)
    ]


def _english(text: str, language: str) -> bool:
    return language == "en" or (
        language == "auto"
        and bool(re.search(r"[A-Za-z]{4}", text))
        and not re.search(r"[\u4e00-\u9fff]", text)
    )


def _notice(domain: RiskDomain, english: bool) -> str:
    if domain == "legal":
        return _EN_LEGAL_CAUTION if english else _ZH_LEGAL_CAUTION
    return _EN_MEDICAL_CAUTION if english else _ZH_MEDICAL_CAUTION


def _claim_span(match: re.Match[str]) -> tuple[int, int]:
    # A short wildcard gap in the detector can cross a quotation mark.
    # Prefer the full claim within one side of the boundary. Never remove
    # a closing quote or a field that belongs to the next speaker.
    phrase = match[0]
    boundary = re.search(r"""[“”‘’「」『』"']""", phrase)
    if not boundary:
        return match.span()
    for part in re.finditer(r"""[^“”‘’「」『』"']+""", phrase):
        nested = match.re.search(part[0])
        if nested:
            base = match.start() + part.start()
            return base + nested.start(), base + nested.end()
    return match.start(), match.start() + boundary.start()


def guard_display_claims(
    text: str, language: str, *, checked_opening: bool = False,
) -> Optional[str]:
    """Protect direct replies in either language. Never publish an unresolved claim."""
    guarded = _correct_claims(text, language, _GUARANTEE, checked_opening=checked_opening)
    return None if find_unsafe_professional_claims(guarded) else guarded


def apply_professional_risk_guardrail(text: str, language: str = "auto") -> str:
    """Drafts keep the existing hard recheck for unsupported language."""
    return _correct_claims(text, language)


def _correct_claims(
    text: str, language: str, pattern: Optional[re.Pattern[str]] = None,
    *, checked_opening: bool = False,
) -> str:
    """Withhold only the claim. Keep the original speaker, polarity and adjacent prose."""
    if not text or not _GUARANTEE.search(text):
        return text
    english = _english(text, language)
    mask = _EN_MASK if english else _ZH_MASK
    if pattern is None:
        pattern = _EN_GUARANTEE if english else _ZH_GUARANTEE
    shown: set[str] = set()
    pending: list[str] = []
    changes: list[tuple[int, int, str]] = []
    quotes = quoted_passages(text, closed=True)
    quote = next(quotes, None)
    start = outside = 0
    for sentence in re.split(r"(?<=[。！？!?；;\n])|(?<=[.])(?=\s)", text):
        end = start + len(sentence)
        domain = _domain_for_sentence(sentence)
        if domain and pattern.search(sentence):
            for match in pattern.finditer(sentence):
                left, right = _claim_span(match)
                changes.append((start + left, start + right, mask))
            notice = _notice(domain, english)
            if notice not in shown:
                pending.append(notice)
                shown.add(notice)
        start = end
        # Wait for the first complete boundary outside the quotation,
        # including any speech tag. A line break in dialogue is not one.
        while quote and quote.end() <= end:
            quote = next(quotes, None)
        if quote and quote.start() < end:
            continue
        if pending:
            unfinished = end == len(text) and needs_ending_review(text)
            if unfinished and checked_opening and english and outside == 0:
                # A checked opening can already have a visible first word.
                # Keep the same separate footer regardless of packet sizes.
                pos = end
                value = "\n\n" + "".join(pending).lstrip()
            elif unfinished:
                # A caution must not complete a trailing sentence.
                pos = outside + len(text[outside:]) - len(text[outside:].lstrip())
                value = "".join(pending).lstrip() + (" " if english else "")
            else:
                pos = end - int(sentence.endswith("\n"))
                value = "".join(pending)
            changes.append((pos, pos, value))
            pending.clear()
        outside = end

    pieces = []
    cursor = 0
    for start, end, value in sorted(changes):
        pieces.extend((text[cursor:start], value))
        cursor = end
    pieces.append(text[cursor:])
    return "".join(pieces)


_SENTENCE_END = re.compile(r"[。！？!?]+|\.")
_GUARD_END = re.compile(r"([。！？!?；;]|\n(?:[^\S\n]*\n)*|\.(?=\s|$))")


def summary_passages(text: str) -> Iterator[str]:
    """Only divide at complete sentences outside quotations."""
    quotes = quoted_passages(text, closed=True)
    quote = next(quotes, None)
    start = 0
    for stop in _SENTENCE_END.finditer(text):
        while quote and quote.end() <= stop.start():
            quote = next(quotes, None)
        end = stop.end()
        if quote and quote.start() <= stop.start():
            if end != quote.end() - 1:
                continue
            end = quote.end()
        if stop[0] == ".":
            if end < len(text) and not text[end].isspace():
                continue
            if end > stop.end():
                # A quoted period does not end a guard span. Keep a professional
                # attribution or guarantee on the other side of that boundary.
                tail = _GUARD_END.search(text, end)
                context = text[end:tail.end() if tail else len(text)]
                if _domain_for_sentence(context) or _GUARANTEE.search(context):
                    continue
        yield text[start:end]
        start = end
    if start < len(text):
        yield text[start:]


# The English word boundaries here may touch CJK prose without a space.
_SUMMARY_GUARANTEE = re.compile(_GUARANTEE.pattern, re.I | re.ASCII)
_LINKED_GUARANTEE = re.compile(_EXPLICIT_GUARANTEE, re.I | re.ASCII)


_ZH_MASK = "〔已隐去〕"
_EN_MASK = "(redacted)"


def is_display_correction(text: object) -> bool:
    """Do not promote an earlier display-only qualification to new evidence."""
    if not isinstance(text, str):
        return False
    normalized = "".join(text.split())
    return any(
        marker in normalized and "".join(notice.split()) in normalized
        for marker, notice in (
            (_ZH_MASK, _ZH_MEDICAL_CAUTION), (_ZH_MASK, _ZH_LEGAL_CAUTION),
            (_EN_MASK, _EN_MEDICAL_CAUTION), (_EN_MASK, _EN_LEGAL_CAUTION),
        )
    )


def guard_summary_claims(text: str, language: str = "auto") -> str:
    """Withhold only the claim, never infer a new opinion or change its speaker."""
    if not text:
        return text
    english = _english(text, language)
    mask = _EN_MASK if english else _ZH_MASK
    parts: list[str] = []
    notices: list[str] = []
    connected = False
    for passage in summary_passages(text):
        # Keep delimiters intact. Only a clause containing both pieces of
        # evidence can start a correction. A later guarantee in the same
        # passage may qualify it, but cannot retroactively change the lead.
        if connected and "\n" in passage[:len(passage) - len(passage.lstrip())]:
            connected = False
        for clause in _GUARD_END.split(passage):
            if clause.count("\n") > 1:
                connected = False
            domain = _domain_for_sentence(clause)
            if domain and _SUMMARY_GUARANTEE.search(clause):
                connected = True
                clause = _SUMMARY_GUARANTEE.sub(mask, clause)
                notice = _notice(domain, english)
                if notice not in notices:
                    notices.append(notice)
            elif connected:
                clause = _LINKED_GUARANTEE.sub(mask, clause)
            parts.append(clause)
        # Only an attributed quotation can end without a guard boundary.
        connected = connected and not any(
            end.end() == len(passage) for end in _GUARD_END.finditer(passage)
        )
    if not notices:
        return text
    return "".join(parts).rstrip() + "\n" + "".join(notices).lstrip()
