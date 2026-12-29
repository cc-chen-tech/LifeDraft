"""Deterministic guardrails for professional-risk guarantees in generated text.

The detector deliberately requires a professional domain marker and a strong
guarantee in the same sentence.  This keeps ordinary fictional danger and
uncertain discussions of law or medicine untouched.
"""

from __future__ import annotations

import re
import sys
from typing import Iterator, Literal, Optional

from config.feature_flags import get_feature

RiskDomain = Literal["legal", "medical"]

_LEGAL_DOMAIN = re.compile(
    r"竞业|法律|(?P<person>律师)|合规|规避|监管|法规|审批|实际控制|代持|亲属名义|"
    r"母亲名义|父亲名义|父母名义|政策|备案|认证|税务|"
    r"\b(?:lawyer|legal|compliance|compliant|non[- ]?compete|regulat(?:ion|ory)|"
    r"actual control|beneficial owner|relative(?:'s)? name)\b",
    re.IGNORECASE,
)
_MEDICAL_DOMAIN = re.compile(
    r"治疗|病情|医疗|(?P<person>医生)|用药|药物|手术|透析|诊断|疗效|"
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
    r"(?:(?P<quantifier>任何(?:一[\u4e00-\u9fff])?|一[\u4e00-\u9fff]?)(?P<noun>[\u4e00-\u9fff]*))?"
    r"|没有(?P<bare>[\u4e00-\u9fff]+)"
    r")" + _CLAIM_MARKS
)
# A negated subject can bind a positive copula. Accept only a single
# domain term in that slot, never a condition or a relative clause.
_NEGATIVE_COPULA = re.compile(
    r"(?:没有(?:(?:任何一|哪一?|一)[\u4e00-\u9fff]|任何)(?P<zh>[\u4e00-\u9fff]+)是"
    r"|\bno\s+(?P<en>[a-z'-]+)\s+(?:is|was|are|were)(?P<again>\s+not|n['’]t)?\s+)"
    + _CLAIM_MARKS,
    re.I,
)
_DENIAL = re.compile(
    r"""(?:(?:并非|并不|不是|不能|无法|不可能|不)(?:完全)?|"""
    r"""\b(?:is|was|are|were)(?P<neg>\s+not|n['’]t)\s+)""" + _CLAIM_MARKS,
    re.I,
)


class _NoScope(Exception):
    """Optional diagnostics must not initialize an expensive language model."""


def _tokens(text: str, shadow: bool) -> tuple[tuple[str, str], ...]:
    if shadow:
        # Even importing the word segmenter can exceed the comparison window.
        coverage = sys.modules.get("src.game.world_projection_coverage")
        ready = getattr(coverage, "ready_pos_tokens", None)
        if ready is None or not (tokens := ready(text)):
            raise _NoScope()
        return tokens
    from src.game.world_projection_coverage import _pos_tokens

    return _pos_tokens(text)


def _negative_subject(
    sentence: str, begin: int, end: int, nominal: bool, shadow: bool
) -> tuple[Optional[re.Match[str]], bool]:
    """Return the scope of the outer negative and whether its role is uncertain."""
    subject = _NEGATED_SUBJECT.search(sentence, begin, end)
    if not subject or not (subject["noun"] or subject["bare"]):
        return subject, False
    term = (subject["quantifier"] or "") + (subject["noun"] or subject["bare"])
    tokens = _tokens(term, shadow)
    if not tokens:
        return subject, True
    if tokens[0][0] == "任何":
        tokens = tokens[1:]
    counted = bool(tokens and tokens[0][1] == "m")
    if counted:
        tokens = tokens[1:]
    relative = max((i for i, (w, _) in enumerate(tokens) if w == "的"), default=-1)
    for i, (word, tag) in enumerate(tokens[1:-1], 1):
        # In a nominal modifier an adverb can qualify an adjective, and a
        # conjunction can join two actions. Only split a separate clause.
        action = tokens[i + 1][1] == "v"
        if word == "时" or (
            tag == "f" and (i > relative and not counted or action and tokens[0][1] != "p")
        ):
            return (subject, True) if tag == "f" and i < relative else (None, False)
        separates = tag == "c" and word not in ("与", "和", "或")
        if i > relative and (tag in {"d", "ad", "r", "zg"} or separates):
            return None, False
        if action and i + 2 < relative and (tag in {"d", "ad", "zg"} or separates):
            # An actor before the predicate can govern the entire modifier.
            # POS tags cannot tell a reported assertion from a nested action.
            # Preserve the statement for review instead of exempting it.
            if i == 1 and tokens[0][1] in {"n", "r"}:
                return subject, True
            if word not in ("都", "也"):
                if i > 1 and (separates or tokens[0][1] == "v" and tokens[i - 1][1] == "n"):
                    return subject, True
                return None, False

    if len(tokens) < 2 or len(tokens) == 2 and subject["noun"]:
        return subject, False
    first, pos = tokens[0]
    topic = _LEGAL_DOMAIN.fullmatch(first) or _MEDICAL_DOMAIN.fullmatch(first)
    if relative >= 0:
        if subject["bare"] and relative == 1:
            return None, False
        embedded = (
            relative >= 3 and pos in {"n", "vn", "v"} and tokens[1][1] in {"n", "v", "vn", "ad"}
        )
        return subject, bool(subject["bare"] or embedded and not counted)
    if any(tag == "c" for _, tag in tokens):
        return subject, False

    # The same surface form can be a noun compound or a speaker introducing
    # another proposition. Never manufacture evidence by deleting 没有.
    if subject["bare"]:
        left = _tokens(sentence[: subject.start()], shadow) if subject.start() else ()
        if left:
            actor = _LEGAL_DOMAIN.fullmatch(left[-1][0]) or _MEDICAL_DOMAIN.fullmatch(left[-1][0])
            if actor and actor["person"]:
                return None, False
    if len(tokens) >= 3 and (topic and topic["person"] or pos == "r" and tokens[1][1] != "m"):
        return None, False
    if len(tokens) >= 4 and any(tag == "v" for _, tag in tokens[2:-1]):
        return subject, True
    if topic or counted:
        return subject, bool(
            counted and len(tokens) >= 3 and len(first) == 1 and tokens[1][1] == "v"
        )
    # A complete verb-object compound can itself qualify a noun.
    # This only selects the form of review; neither branch is an exemption.
    second, tag = tokens[1]
    if (
        nominal
        and len(tokens) >= 3
        and tag == "v"
        and len(second) == 2
        and not _domain_for_sentence(tokens[-1][0])
    ):
        left_part, right_part = _tokens(second[0], shadow), _tokens(second[1], shadow)
        if left_part and right_part and left_part[0][1] == "v" and right_part[0][1] in {"n", "m"}:
            return subject, False
    return subject, len(tokens) >= 3 or bool(_domain_for_sentence(tokens[-1][0]))


def _review_prefix(sentence: str) -> str:
    # One sentence: a trailing length cut cannot leave the disputed quote
    # in place while silently removing its qualification.
    if not re.search(r"[\u4e00-\u9fff]", sentence):
        role = "legal" if _LEGAL_DOMAIN.search(sentence) else "medical"
        return (
            "(This unverified claim is not a professional guarantee, "
            f"consult a qualified {role} professional) "
        )
    caution = _ZH_LEGAL_CAUTION if _LEGAL_DOMAIN.search(sentence) else _ZH_MEDICAL_CAUTION
    return "（" + caution[:-1].replace("；", "，") + "，以下说法未经核实，不能作为专业保证）"


def _disputed_quote(sentence: str, start: int, shadow: bool) -> bool:
    lead, colon, _ = sentence[:start].rpartition("：")
    if not colon:
        return False
    # Do not mistake a preceding notice for the speaker of a quote.
    if lead.startswith("（") and "）" not in lead:
        return True
    lead = lead.rsplit("）", 1)[-1]
    if _domain_for_sentence(lead) and not re.search("[这那]", lead):
        return False
    from src.ai.narrative_perspective import is_pronoun_speech_cue

    if is_pronoun_speech_cue(lead.strip()):
        return False
    intro = _tokens(lead, shadow)
    if not intro:
        return True
    return (len(intro) == 1 and intro[0][1] == "n") or sum(tag == "v" for _, tag in intro) > 1


def _corrections(sentence: str, *, shadow: bool = False) -> Iterator[tuple[int, int, str]]:
    """Evaluate each predicate separately. A denial only binds its own claim."""
    reviewed = False
    for match in _GUARANTEE.finditer(sentence):
        start = match.start()
        denial = _DENIAL.search(sentence, max(0, start - 32), start)
        prefix = ""
        end = match.end()
        copula = _NEGATIVE_COPULA.search(sentence, max(0, start - 48), start)
        if copula:
            topic = copula["zh"] or copula["en"]
            if _LEGAL_DOMAIN.fullmatch(topic) or _MEDICAL_DOMAIN.fullmatch(topic):
                if copula["again"]:
                    review = " " + copula["marks"] + "exempt from professional assessment"
                    yield copula.start("again"), end, review
                    continue
                if not sentence.endswith(("?", "？")) and not _DENIAL.search(
                    sentence, max(0, copula.start() - 32), copula.start()
                ):
                    continue
        if denial:
            # Only an unambiguous declarative warning is exempt. Do not
            # leave an outer negation in front of a substituted caution.
            start = denial.start()
            window = max(0, start - 32)
            outer = _DENIAL.search(sentence, window, start)
            uncertain = False
            if not outer and not denial["neg"]:
                outer, uncertain = _negative_subject(
                    sentence, window, start, sentence[end:].startswith("的"), shadow
                )
                # A bounded parse cannot prove the absence of an outer
                # negation. Never silently exempt a longer noun phrase.
                if outer is None and window:
                    earlier = _NEGATED_SUBJECT.search(sentence, 0, start)
                    uncertain = bool(earlier and earlier.start() < window)
            if denial["neg"] and re.search(r"\bno\s+(?:[\w'-]+\s+)+$", sentence[:start], re.I):
                # The subject may be qualified or reporting another claim.
                # Do not rewrite an attribution as an assertion by the speaker.
                uncertain = True
            malformed = re.search("[，,]", match.group()) or _GUARANTEE.search(match.group(), 1)
            if not malformed and not sentence.endswith(("?", "？")):
                if uncertain or outer is None and _disputed_quote(sentence, start, shadow):
                    # A complete, adjacent qualification only covers an
                    # unresolved denial, never a separate guarantee.
                    notice = _review_prefix(sentence)
                    edge = len(sentence) - len(sentence.lstrip())
                    if not reviewed and not sentence.startswith(notice, edge):
                        yield edge, edge, notice
                    reviewed = True
                    continue
                if outer is None:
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


def shadow_claim_action(text: str) -> Optional[str]:
    """Report only the proposed treatment of a legacy match, never its text."""
    try:
        action = None
        for sentence in _SENTENCES.split(text):
            if not _domain_for_sentence(sentence) or not _GUARANTEE.search(sentence):
                continue
            action = action or "warning"
            for start, end, _ in _corrections(sentence, shadow=True):
                if start != end:
                    return "correction"
                action = "notice"
        return action
    except _NoScope:
        return None


def _qualify_claims(sentence: str) -> str:
    cursor = 0
    parts_to_keep: list[str] = []
    # Insert the notice before a correction at the same position. A quantifier may
    # itself be inside another corrected claim, which takes precedence.
    edits = sorted(
        _corrections(sentence), key=lambda edit: (edit[0], edit[0] != edit[1], -edit[1])
    )
    for start, end, replacement in edits:
        if start < cursor:
            continue
        parts_to_keep.extend((sentence[cursor:start], replacement))
        cursor = end
    return "".join(parts_to_keep) + sentence[cursor:]


def find_unsafe_professional_claims(text: str, language: str = "auto") -> list[str]:
    """Return sentences that combine professional advice with a guarantee."""
    del language  # Patterns intentionally recognize both supported languages.
    scoped = get_feature("professional_claim_scope")
    return [
        sentence.strip()
        for sentence in _SENTENCES.split(text or "")
        if sentence.strip()
        and _domain_for_sentence(sentence)
        and (_GUARANTEE.search(sentence) if not scoped else any(_corrections(sentence)))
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
    scoped = get_feature("professional_claim_scope")
    guarded: list[str] = []
    for sentence in parts:
        domain = _domain_for_sentence(sentence)
        if not domain or not _GUARANTEE.search(sentence):
            guarded.append(sentence)
            continue
        if scoped:
            rewritten = _qualify_claims(sentence)
            if rewritten == sentence:
                guarded.append(sentence)
                continue
        else:
            # Preserve the previous single-language replacement and notice
            # until the independent, sampled comparison has been reviewed.
            rewritten = sentence
            for pattern, replacement in (_EN_REPLACEMENTS if english else _ZH_REPLACEMENTS):
                rewritten = pattern.sub(replacement, rewritten)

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
