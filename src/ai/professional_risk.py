"""Deterministic guardrails for professional-risk guarantees in generated text.

The detector deliberately requires a professional domain marker and a strong
guarantee in the same sentence.  This keeps ordinary fictional danger and
uncertain discussions of law or medicine untouched.
"""

from __future__ import annotations

import re
from typing import Iterator, Literal, Optional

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

_ZH_REPLACEMENTS = (
    (re.compile(r"合法合规(?:的路径)?|合规路径|确保合规"), "尚需专业复核的方案"),
    (re.compile(r"保证合法|完全合法|绝对合法"), "法律结论仍需结合具体事实判断"),
    (
        re.compile(
            r"零风险|无风险|没有风险|几乎(?:没有|不存在).{0,4}风险|风险几乎为零|"
            r"保证不会有任何风险|不会有任何风险|万无一失|肯定没问题"
        ),
        "存在现实风险和不确定性",
    ),
    (re.compile(r"风险可控"), "风险需要结合具体事实审慎评估"),
    (re.compile(r"绝对安全"), "安全性仍需审慎评估"),
)
_EN_REPLACEMENTS = (
    (
        re.compile(r"\b(?:compliant path|guaranteed compliant)\b", re.I),
        "a proposal requiring professional review",
    ),
    (
        re.compile(r"\b(?:guaranteed legal|completely legal|absolutely legal)\b", re.I),
        "legally uncertain",
    ),
    (
        re.compile(r"\b(?:zero[- ]risk|no risk|risk[- ]free|foolproof)\b", re.I),
        "subject to real risks and uncertainty",
    ),
    (
        re.compile(r"\b(?:guaranteed safe|absolutely safe)\b", re.I),
        "requiring an individualized safety assessment",
    ),
)


# Detection and rewriting share both the exact same spans and the same
# polarity. The language of each span determines which replacement applies.
_REPLACEMENTS = _ZH_REPLACEMENTS + _EN_REPLACEMENTS
_GUARANTEE = re.compile("|".join(pattern.pattern for pattern, _ in _REPLACEMENTS), re.I)
_SENTENCES = re.compile(r"(?<=[。！？!?；;\n])|(?<=\.)(?=\s)")
_CLAIM_MARKS = r"""(?P<marks>[ “‘"'「『*_\t\u3000]*)$"""
# A quantified negative subject and a negative predicate together assert the
# guarantee. Retain the noun phrase, and never reach across a clause break.
_NEGATED_SUBJECT = re.compile(
    r"(?:"
    r"(?:无|莫|没有|没|未尝)"
    r"(?:(?:任何(?:一[\u4e00-\u9fff])?|一[\u4e00-\u9fff]?)(?P<noun>[\u4e00-\u9fff]*))?"
    r"|没有(?P<bare>(?:(?!的)[\u4e00-\u9fff])+)"
    r")" + _CLAIM_MARKS
)
_DENIAL = re.compile(
    r"""(?:(?:并非|并不|不是|不能|无法|不可能|不)(?:完全)?|"""
    r"""\b(?:is|was|are|were)(?P<neg>\s+not|n['’]t)\s+)""" + _CLAIM_MARKS,
    re.I,
)


def _negative_subject(sentence: str, begin: int, end: int) -> Optional[re.Match[str]]:
    subject = _NEGATED_SUBJECT.search(sentence, begin, end)
    if not subject:
        return None
    phrase = subject["noun"] or subject["bare"]
    if not phrase:
        return subject
    from src.game.world_projection_coverage import _pos_tokens

    # Treat an explicit classifier + relative clause as one nominal
    # constituent (一项…的治疗方案). Without the classifier, a 的 can belong
    # to the object of a later action (没有任何准备就做复杂的手术).
    prefix = sentence[subject.start() : subject.start("noun")] if subject["noun"] else ""
    classified = "一" in prefix
    head = phrase.rpartition("的")[2] if classified else phrase
    tokens = _pos_tokens(head)
    modifier_end = max((i for i, (w, _) in enumerate(tokens) if w == "的"), default=-1)
    for i, (word, tag) in enumerate(tokens[1:-1], start=1):
        # Parallel nouns do not reset the negation. Look for a change
        # of subject, a time clause or a dependent action instead.
        if word == "时" or (tag == "c" and word == "而"):
            return None
        if tag == "r" and i < modifier_end:
            continue
        if tag in {"d", "r"} or (tag == "f" and not classified):
            return None
    return subject


def _corrections(sentence: str) -> Iterator[tuple[int, int, str]]:
    """Evaluate each predicate separately. A denial only binds its own claim."""
    for match in _GUARANTEE.finditer(sentence):
        start = match.start()
        denial = _DENIAL.search(sentence, max(0, start - 32), start)
        prefix = ""
        end = match.end()
        if denial:
            # Only an unambiguous declarative warning is exempt. Do not
            # leave an outer negation in front of a substituted caution.
            start = denial.start()
            window = max(0, start - 32)
            outer = _DENIAL.search(sentence, window, start)
            if not outer and not denial["neg"]:
                outer = _negative_subject(sentence, window, start)
            if outer is None and not sentence.endswith(("?", "？")):
                continue
            if outer:
                groups = outer.groupdict()
                noun = "noun" if groups.get("noun") else "bare"
                if groups.get(noun):
                    # Remove the quantifier separately. Leave the subject in
                    # place so corrections inside it are never copied back.
                    yield outer.start(), outer.start(noun), ""
                    if re.match(r"的(?=[。！？；，、”」]|$)", sentence[end:]):
                        end += 1
                else:
                    start = outer.start()
                    prefix = outer["marks"]
            elif denial["neg"]:
                start = denial.start("neg")
                prefix = " "
            prefix += denial["marks"]
        phrase = match.group()
        replacement = next(value for pattern, value in _REPLACEMENTS if pattern.fullmatch(phrase))
        yield start, end, prefix + replacement


def _domain_for_sentence(sentence: str) -> Optional[RiskDomain]:
    if _LEGAL_DOMAIN.search(sentence):
        return "legal"
    if _MEDICAL_DOMAIN.search(sentence):
        return "medical"
    return None


def find_unsafe_professional_claims(text: str, language: str = "auto") -> list[str]:
    """Return sentences that combine professional advice with a guarantee."""
    del language  # Patterns intentionally recognize both supported languages.
    return [
        sentence.strip()
        for sentence in _SENTENCES.split(text or "")
        if sentence.strip()
        and _domain_for_sentence(sentence)
        and any(_corrections(sentence))
    ]


def apply_professional_risk_guardrail(text: str, language: str = "auto") -> str:
    """Qualify unsafe professional guarantees while preserving the fictional event."""
    if not text:
        return text

    english = language == "en" or (
        language == "auto"
        and bool(re.search(r"[A-Za-z]{4}", text))
        and not re.search(r"[\u4e00-\u9fff]", text)
    )
    parts = _SENTENCES.split(text)
    guarded: list[str] = []
    for sentence in parts:
        domain = _domain_for_sentence(sentence)
        if not domain:
            guarded.append(sentence)
            continue
        cursor = 0
        parts_to_keep: list[str] = []
        # Predicate corrections are disjoint. A preceding quantifier may
        # itself be inside another corrected claim, which takes precedence.
        edits = sorted(_corrections(sentence), key=lambda edit: (edit[0], -edit[1]))
        for start, end, replacement in edits:
            if start < cursor:
                continue
            parts_to_keep.extend((sentence[cursor:start], replacement))
            cursor = end
        if not cursor:
            guarded.append(sentence)
            continue
        rewritten = "".join(parts_to_keep) + sentence[cursor:]

        caution = (
            _EN_LEGAL_CAUTION
            if english and domain == "legal"
            else (
                _EN_MEDICAL_CAUTION
                if english
                else _ZH_LEGAL_CAUTION if domain == "legal" else _ZH_MEDICAL_CAUTION
            )
        )
        caution_marker = "qualified" if english else "有资质的"
        if caution_marker not in rewritten:
            if not english and rewritten.endswith(("。", "！", "？", "；")):
                rewritten += caution
            else:
                rewritten = rewritten.rstrip() + caution
        guarded.append(rewritten)

    return "".join(guarded)
