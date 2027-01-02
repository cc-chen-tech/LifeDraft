"""Local structural checks for the personalized first daily opening."""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from config.prompts.story_prompts import resolve_protagonist_name
from src.ai.models import EventOption


_ZH_CLICHES = ("命运的齿轮", "人生十字路口", "全新旅程")
_EN_CLICHES = ("wheels of fate", "crossroads of life", "a brand-new journey")
_ZH_CONFLICT_MARKERS = (
    "却",
    "但",
    "仍",
    "难",
    "未",
    "不",
    "眼前",
    "现实",
    "困",
    "压力",
    "矛盾",
)
_EN_CONFLICT_MARKERS = (
    "but",
    "yet",
    "still",
    "difficult",
    "cannot",
    "can't",
    "conflict",
    "pressure",
    "reality",
)
_ZH_SCENE_MARKERS = (
    "清晨",
    "夜",
    "门",
    "街",
    "屋",
    "室",
    "店",
    "站",
    "坐",
    "走",
    "来到",
    "推开",
    "拿起",
    "望向",
)
_EN_SCENE_MARKERS = (
    "morning",
    "night",
    "street",
    "room",
    "door",
    "shop",
    "stood",
    "sat",
    "walked",
    "entered",
    "opened",
    "looked",
)
_ZH_TITLE_ENDINGS = (
    "抉择",
    "选择",
    "开端",
    "序曲",
    "转折",
    "新页",
    "启程",
)
_ZH_NARRATIVE_PREDICATES = (
    "了",
    "着",
    "过",
    "却",
    "但",
    "仍",
    "正在",
    "面对",
    "坚持",
    "做出",
    "决定",
    "想要",
    "希望",
    "把",
    "将",
)
_EN_NARRATIVE_VERBS = {
    "began",
    "chose",
    "continued",
    "decided",
    "entered",
    "faced",
    "felt",
    "found",
    "heard",
    "looked",
    "made",
    "met",
    "opened",
    "said",
    "saw",
    "stood",
    "thought",
    "walked",
    "wanted",
    "was",
    "went",
}

# Every first-day-only observation is editorial guidance. The hard contract
# (nonempty prose and no heading) is identical on every day. Never feed these
# preferences into repair budgets, rejection, or fallback eligibility.
FIRST_DAY_ADVISORY_CODES = frozenset(
    {
        "daily_opening_missing_protagonist",
        "daily_opening_not_single_sentence",
        "daily_opening_cliche",
        "daily_opening_missing_vision_anchor",
        "daily_opening_missing_core_conflict",
        "daily_opening_missing_second_paragraph",
        "daily_opening_second_paragraph_not_scene",
    }
)


def split_daily_opening_issues(issues: List[str]) -> tuple[List[str], List[str]]:
    """Apply the shared daily contract; first-day writing preferences only warn."""
    hard = [issue for issue in issues if issue not in FIRST_DAY_ADVISORY_CODES]
    warnings = [issue for issue in issues if issue in FIRST_DAY_ADVISORY_CODES]
    return hard, warnings


def _life_vision(state: Dict[str, Any], settings: Optional[Dict[str, Any]]) -> str:
    from src.ai.prompt_sanitizer import sanitize_persisted_life_vision

    return sanitize_persisted_life_vision(
        str(state.get("life_vision") or (settings or {}).get("life_vision") or "")
    )


def _opening_goal(vision: str, language: str) -> str:
    """Keep a short wish intact. For a biography, use the goal, not the résumé."""
    if language == "zh":
        if (
            len(vision) <= 32
            and vision.startswith(("我想", "我希望"))
            and not re.search(r"[,，;；]|瞒着", vision)
        ):
            return vision
        parts = re.split(r"[。！？；，,;!?]", vision)
        intent = r"(?:想要|想|希望|打算|目标是|计划|决定|立志)(.{2,32})$"
    else:
        if (
            len(vision) <= 110
            and len(vision.split()) <= 18
            and vision.lower().startswith("i want")
            and "," not in vision
        ):
            return vision
        parts = re.split(r"[.,;!?]", vision)
        intent = r"\b(?:wants? to|hopes? to|plans? to|aims? to|goal is to) (.{2,110})$"
    clauses = [part.strip() for part in parts if part.strip()]
    for clause in clauses:
        match = re.search(intent, clause, re.I)
        if match and not clause[: match.start()].endswith(("不", "不再", "没", "没有", "放弃", "取消")):
            return match[1]
    # A bare goal can follow a date or a brief introduction. A writing
    # direction at the end of the brief is not part of the character's wish.
    for clause in reversed(clauses):
        if len(clause) <= 64 and not re.search(
            r"^(?:瞒着|请用|使用|要求)|[一二三]人称|叙事风格|写作风格|person narrative",
            clause,
            re.I,
        ):
            return clause
    return ""


def _private_matter(vision: str, settings: Dict[str, Any]) -> tuple[str, str]:
    """Only name somebody the player explicitly says is being kept in the dark."""
    hidden = re.search(
        r"(?:^|[，。！？；,;!?])(?:但|却|还|仍|一直|要|得|想)*瞒着"
        r"(母亲|父亲|父母|家人|姐姐|哥哥|妹妹|弟弟|丈夫|妻子|朋友)"
        r"([\u4e00-\u9fff]{0,4}?)(?:自己|我|他|她)(?:已经|已)?"
        r"([\u4e00-\u9fff]{2,12}?)(?:这件事|的事|的消息)?(?=[，。！？；,;!?]|$)",
        vision,
    )
    if not hidden:
        return "", ""
    role, name, matter = hidden.groups()
    family = settings.get("family")
    members = family.get("family_members") if isinstance(family, dict) else None
    if (
        name
        and isinstance(members, list)
        and any(
            isinstance(member, dict)
            and member.get("name") == name
            and role in (member.get("relationship"), member.get("role"))
            for member in members
        )
    ):
        role += name
    return role, matter


def build_first_day_fallback(
    player_state: Dict[str, Any],
    character_settings: Optional[Dict[str, Any]],
    language: str,
) -> tuple[str, list[EventOption]]:
    """Build one small scene and its choices together, without a rejected draft."""
    protagonist = resolve_protagonist_name(player_state, character_settings, None)
    if not protagonist:
        return "", []
    vision = " ".join(_life_vision(player_state, character_settings).split()).strip("。！？.!? ")
    vision = vision.replace('"', "'").replace("“", "‘").replace("”", "’")
    goal = _opening_goal(vision, language)
    if language == "zh":
        contact, secret = _private_matter(vision, character_settings or {})
        # A store mentioned in the backstory need not be a new storefront.
        # Require an explicit opening action and physical premises, or use
        # the neutral scene below. Check the brief too, before goal extraction
        # can lose qualifiers such as "online" or "no longer".
        shop = re.fullmatch(
            r"(?:我想要?|我希望)?(?:在?[一二三四五六七八九十百两半\d]+个?(?:天|日|月|年)之?内)?"
            r"开(?:办|设)?一?[家间个座](?:独立的|自己的|属于自己的)?"
            r"([\u4e00-\u9fff]{0,8}?(?:店铺|店|铺|馆|工作室|工坊|作坊|书局|酒楼|民宿))",
            goal,
        )
        disclosure = f"先向{contact}坦白{secret}的事" if contact else ""
        note = f"“{goal}”" if goal else "心里的打算"
        if shop and not re.search(
            r"网|线上|在线|虚拟|电商|淘宝|抖音|京东|拼多多|微店|云端|小程序|直播|平台|数字商店|"
            r"不再|不想|不打算|没有|放弃|取消|关闭|关掉|关停|倒闭|拒绝|无需|不用|不租|已有|自家|家里",
            vision,
        ):
            opening = f"{protagonist}在纸上写下{note}，却没想到这么快就有人问起定金。"
            if contact:
                opening = f"{protagonist}想{goal}，但{secret}的事还瞒着{contact}。"
            scene = (
                f"清晨，街角的空铺刚开门，{protagonist}就进去看了看。"
                "窗边那块地方比想象中还宽，阳光一直铺到脚边。"
                "门外又有人探头进来，房东把招租的纸条揭下一半，停住了手。"
                "“今天能交定金吗？能的话，我这就把纸撕了。”"
            )
            actions = (
                f"为{shop[1]}留住铺面，试着少交一半定金",
                f"请房东稍等，{disclosure}" if disclosure else "请房东宽限半天，回去重算开销",
                "让下一位先看，去别处比比租金",
            )
        elif re.match(r"^(?:我想|我希望)?(?:查明|追查|寻找|调查|找回|揭露).+", goal):
            opening = f"{protagonist}为{note}这件事走到街口，却被一句低语绊住了脚。"
            scene = (
                "清晨，路上还没几个人。那声音就在门边，说的恰是要打听的事。"
                f"{protagonist}才靠近半步，说话的人就住了口。“你也在打听？谁让你来的？”"
            )
            actions = (
                "报上姓名，直说此行的目的",
                "避开姓名，反问消息的来处",
                "先离开街口，换个地方打听",
            )
        else:
            opening = f"{protagonist}在纸上写下{note}，笔尖却迟迟没有落在署名处。"
            scene = (
                "清晨，门外响起两声轻叩。“方便进来吗？”纸上的墨迹还没干。"
                "要是把纸摊开，也许能多一双帮忙的手，可这件事就再也藏不住了。"
            )
            if contact:
                scene += f"{secret}的事还瞒着{contact}。"
            actions = (
                (
                    f"请来人帮忙，谈谈{note}"
                    if goal and len(goal) <= 18 and "。" not in goal
                    else "摊开纸，请来人帮忙挑出难处"
                ),
                disclosure or "翻过纸，先隔着门问清来意",
                "请来人晚些再来，独自写完计划",
            )
    else:
        note = f'"{goal}"' if goal else "a plan"
        opening = f"{protagonist} wrote down {note} but stopped short of signing the page."
        scene = (
            'A knock broke the morning quiet. "May I come in?" The ink was still wet. '
            "Showing the page might win a helping hand, but the plan would no longer be private."
        )
        actions = (
            (
                f"Ask for help with {note}"
                if goal and len(goal.split()) <= 6 and len(goal) <= 60
                else "Show the note and ask for help"
            ),
            "Turn the page over and ask who is there",
            "Ask for more time and finish the plan alone",
        )
    return f"{opening}\n\n{scene}", [
        EventOption(text=actions[0], effects={"energy": -5, "knowledge": 5}, likely_choice=True),
        EventOption(text=actions[1], effects={"energy": -3, "mood": 3}),
        EventOption(text=actions[2], effects={"mood": -2, "knowledge": 4}),
    ]


def build_first_day_fallback_candidate(
    player_state: Dict[str, Any],
    character_settings: Optional[Dict[str, Any]],
    language: str,
) -> str:
    return build_first_day_fallback(player_state, character_settings, language)[0]


def _has_vision_anchor(first: str, vision: str, language: str) -> bool:
    if not vision.strip():
        return True
    if language == "zh":
        vision_han = "".join(re.findall(r"[\u3400-\u9fff]", vision))
        if len(vision_han) >= 2:
            anchors = {
                vision_han[index : index + 2] for index in range(len(vision_han) - 1)
            }
            return any(anchor in first for anchor in anchors)
        if vision_han:
            return vision_han in first
        ascii_anchors = {
            word.casefold() for word in re.findall(r"[A-Za-z][A-Za-z0-9']*", vision)
        }
        if not ascii_anchors:
            return True
        lowered = first.casefold()
        return any(anchor in lowered for anchor in ascii_anchors)
    ignored = {"their", "with", "that", "from", "into", "life"}
    anchors = {
        word.casefold()
        for word in re.findall(r"[A-Za-z][A-Za-z0-9']*", vision)
        if word.casefold() not in ignored
    }
    if not anchors:
        return True
    lowered = first.casefold()
    return any(anchor in lowered for anchor in anchors)


DAILY_PARAGRAPH_SEPARATOR = re.compile(r"\n\s*\n")
# Require the unit immediately after the ordinal. In ordinary prose
# like “第二天一早，江蓝去找周志强”, 周 belongs to a name.
DAILY_HEADING_PREFIX = re.compile(
    r"^(?:#{1,6}\s+|公元\s*\d{1,4}\s*年|"
    r"第[ \t　]*[\d零〇一二两三四五六七八九十百千万廿卅壹贰叁肆伍陆柒捌玖拾佰仟]+[ \t　]*"
    r"(?:周|轮|回|[章节天日幕篇](?=[:：·\s]|$)))"
)


def resembles_daily_title(first: str, language: str) -> bool:
    """Legacy shape hints, including short prose and quoted speech."""
    short_unpunctuated_heading = len(first) <= 24 and not re.search(
        r"[。！？.!?]", first
    )
    bracketed_heading = bool(
        re.match(
            r"^(?:【.+】|［.+］|\[.+\]|《.+》|（.+）|\(.+\)|「.+」|『.+』)[。！？.!?]?$",
            first,
        )
    )
    title_candidate = re.sub(r"[。！？.!?]+$", "", first).strip()
    short_title_phrase = (
        language == "zh"
        and len(title_candidate) <= 24
        and not re.search(r"[，、；：]", title_candidate)
        and not any(marker in title_candidate for marker in _ZH_NARRATIVE_PREDICATES)
        and title_candidate.endswith(_ZH_TITLE_ENDINGS)
    )
    english_words = re.findall(r"[A-Za-z][A-Za-z'-]*", title_candidate)
    english_title_phrase = (
        language == "en"
        and 2 <= len(english_words) <= 10
        and bool(re.fullmatch(r"[A-Za-z][A-Za-z' -]*", title_candidate))
        and all(word[0].isupper() for word in english_words)
        and not any(word.casefold() in _EN_NARRATIVE_VERBS for word in english_words)
        and not any(word.casefold().endswith(("ed", "ing")) for word in english_words)
    )
    return (
        short_unpunctuated_heading
        or bracketed_heading
        or short_title_phrase
        or english_title_phrase
    )


def validate_daily_first_opening(
    story_text: str,
    player_state: Dict[str, Any],
    character_settings: Optional[Dict[str, Any]],
    language: str,
) -> List[str]:
    """Return first-day findings; split_daily_opening_issues determines blocking severity."""
    timeline = player_state.get("timeline")
    if not isinstance(timeline, dict) or timeline.get("version") != 2:
        return []

    paragraphs = [
        part.strip() for part in DAILY_PARAGRAPH_SEPARATOR.split(story_text) if part.strip()
    ]
    if not paragraphs:
        return ["daily_opening_missing_first_paragraph"]

    issues: List[str] = []
    first = paragraphs[0]
    if DAILY_HEADING_PREFIX.match(first) or resembles_daily_title(first, language):
        issues.append("daily_story_heading_forbidden")

    if int(timeline.get("day_index") or 0) != 0:
        from src.ai.daily_recollection import unsupported_yesterday_dialogue

        if unsupported_yesterday_dialogue(story_text, player_state):
            issues.append(
                "请将没有正文依据的昨日对话改成今天的交谈，只回忆昨日已说出口的话。"
                if language == "zh"
                else "Show unsupported exchanges today. Recall only what was said in yesterday's scene."
            )
        return issues

    if player_state.get("prior_narrative"):
        return issues
    protagonist = resolve_protagonist_name(player_state, character_settings, None)
    if protagonist and protagonist not in first:
        issues.append("daily_opening_missing_protagonist")

    terminators = re.findall(r"[。！？.!?]", first)
    if len(terminators) != 1 or not re.search(r"[。！？.!?][”’\"']?$", first):
        issues.append("daily_opening_not_single_sentence")

    clichés = _ZH_CLICHES if language == "zh" else _EN_CLICHES
    lowered = first.casefold()
    if any(cliché.casefold() in lowered for cliché in clichés):
        issues.append("daily_opening_cliche")

    vision = _life_vision(player_state, character_settings)
    if not _has_vision_anchor(first, vision, language):
        issues.append("daily_opening_missing_vision_anchor")

    conflict_markers = (
        _ZH_CONFLICT_MARKERS if language == "zh" else _EN_CONFLICT_MARKERS
    )
    if not any(marker.casefold() in lowered for marker in conflict_markers):
        issues.append("daily_opening_missing_core_conflict")

    if len(paragraphs) < 2:
        issues.append("daily_opening_missing_second_paragraph")
    else:
        second = paragraphs[1].casefold()
        scene_markers = _ZH_SCENE_MARKERS if language == "zh" else _EN_SCENE_MARKERS
        if not any(marker.casefold() in second for marker in scene_markers):
            issues.append("daily_opening_second_paragraph_not_scene")
    return issues
