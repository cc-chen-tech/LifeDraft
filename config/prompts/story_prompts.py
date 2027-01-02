"""Story generation prompts."""

import re
from typing import Any, Dict, Optional

from config.feature_flags import get_feature
from config.prompts._helpers import (
    _build_available_people_constraint,
    _build_character_habits_context,
    _build_common_story_constraints,
    _build_continuation_mandate,
    _build_critical_summary,
    _build_era_anachronism_constraints,
    _build_established_facts_context,
    _build_foreshadowing_context,
    _build_full_character_context,
    _build_logic_constraints,
    _build_new_character_intro_context,
    _build_pending_storylines_context,
    _build_time_context,
    _build_world_model_constraints,
    _collect_available_people,
    _format_people_names,
    build_realistic_modern_world_boundary,
)
from src.ai.daily_scene import (
    active_thread_source, daily_records, next_day_actions, option_direction, recent_decisions,
    scene_direction, writing_choice_outcome,
)
from src.ai.budgets import (
    NarrativeKind,
    resolve_option_length_requirement,
    resolve_prompt_length_requirement,
)
from src.ai.prompt_sanitizer import sanitize_persisted_player_name, sanitize_user_choice, trait_summary
from src.game.daily_chapter_length import daily_chapter_length
from src.game.daily_timeline import is_daily_timeline, normalize_daily_timeline
from src.game.prior_narrative import narrative_person, perspective_of, prior_context as backstory
from src.game.profile_name import looks_like_generated_session_name
from src.game.relationship_authority import (
    build_required_cast_constraints, companion_context, extract_required_key_people,
)
from src.game.story_origin import dated_story_era

_LEGACY_EVENT_PARAGRAPH_ZH = (
    "适时换段，每段控制在200-400字，禁止出现超过600字无换行的超长段落"  # LEGACY_COMPAT
)
_LEGACY_EVENT_PARAGRAPH_EN = "Change paragraphs appropriately. Keep each paragraph between 200-400 words. NO paragraphs exceeding 600 words without a break"  # LEGACY_COMPAT
_LEGACY_EVENT_SCHEMA_ZH = (
    "对情况的生动描述（1500-2000字，包含大量人物对话）"  # LEGACY_COMPAT
)
_LEGACY_EVENT_SCHEMA_EN = (
    "A vivid description (1500-2000 words with extensive dialogue)"  # LEGACY_COMPAT
)
_LEGACY_CONTINUATION_PARAGRAPH_ZH = (
    "每段控制在150-300字，适时换段，禁止出现超过500字无换行的超长段落"  # LEGACY_COMPAT
)
_LEGACY_CONTINUATION_PARAGRAPH_EN = "Keep each paragraph between 150-300 words. Change paragraphs appropriately. NO paragraphs exceeding 500 words without a break"  # LEGACY_COMPAT

# ==================== 自定义选择相关 Prompts ====================


_CHINESE_NAME_RE = re.compile(r"^[\u4e00-\u9fff]{2,4}$")
_PROTAGONIST_MARKER_RE = re.compile(r"([\u4e00-\u9fff]{2,4})[（(]\s*玩家角色\s*[）)]")


def _prompt_relationships(
    state: Dict[str, Any], settings: Optional[Dict[str, Any]], protagonist: str,
) -> dict[str, Any]:
    """Use the same roster for a preset writer and its option generator.

    Recognized cards and historical option effects can both create scores.
    A score alone cannot turn an alternate address or a place into another
    named person. Keep the original records for settlement and open casts.
    """
    scores = companion_context(state, "relationships", protagonist)
    if not is_daily_timeline(state) or not get_feature("daily_choice_payoff"):
        return scores
    if not extract_required_key_people(settings or {}):
        return scores
    allowed = {
        person["name"].strip() for person in _collect_available_people(settings)
        if isinstance(person.get("name"), str)
    }
    return {name: value for name, value in scores.items() if name in allowed}


def _clean_protagonist_name(raw_name: Any) -> str:
    if not raw_name:
        return ""
    return sanitize_persisted_player_name(str(raw_name)).strip()


def _extract_marked_protagonist_name(value: Any) -> str:
    if isinstance(value, dict):
        for nested_value in value.values():
            name = _extract_marked_protagonist_name(nested_value)
            if name:
                return name
        return ""
    if isinstance(value, list):
        for item in value:
            name = _extract_marked_protagonist_name(item)
            if name:
                return name
        return ""
    if not isinstance(value, str):
        return ""

    match = _PROTAGONIST_MARKER_RE.search(value)
    if not match:
        return ""
    name = _clean_protagonist_name(match.group(1))
    return name if _CHINESE_NAME_RE.match(name) else ""


def _extract_settings_protagonist_name(
    character_settings: Optional[Dict[str, Any]],
) -> str:
    if not character_settings:
        return ""

    for section_key in ("identity", "basic", "profile"):
        section = character_settings.get(section_key)
        if isinstance(section, dict):
            name = _clean_protagonist_name(
                section.get("name") or section.get("player_name")
            )
            if name:
                return name

    for key in ("name", "player_name"):
        name = _clean_protagonist_name(character_settings.get(key))
        if name:
            return name

    return _extract_marked_protagonist_name(character_settings)


def resolve_protagonist_name(
    player_state: Dict[str, Any],
    character_settings: Optional[Dict[str, Any]],
    explicit_name: Optional[str],
) -> str:
    """Resolve the canonical protagonist name from explicit input, state, or settings."""
    explicit_clean = _clean_protagonist_name(explicit_name)
    settings_clean = _extract_settings_protagonist_name(character_settings)
    player_clean = _clean_protagonist_name(
        player_state.get("player_name") or player_state.get("name")
    )

    if explicit_clean and not (
        settings_clean and looks_like_generated_session_name(explicit_clean)
    ):
        return explicit_clean
    return settings_clean or explicit_clean or player_clean


def _resolve_protagonist_name(
    player_state: Dict[str, Any],
    character_settings: Optional[Dict[str, Any]],
    explicit_name: Optional[str],
) -> str:
    return resolve_protagonist_name(player_state, character_settings, explicit_name)


def _build_protagonist_identity_instruction(
    protagonist_name: str,
    gender_text: str,
    language: str,
) -> str:
    if not protagonist_name and not gender_text:
        return ""

    if language == "zh":
        lines = ["\n【主角身份硬约束】"]
        if protagonist_name:
            lines.append(
                f"主角名称是：{protagonist_name}。必须始终使用这个名字称呼主角，"
                "禁止编造其他名字，绝对禁止把主角改名为任何其他历史人物、模板人物或新名字。"
            )
        if gender_text:
            lines.append(
                f"主角性别是：{gender_text}。叙事代词、称谓和社会身份必须与该性别一致。"
            )
        lines.append(
            "如果时代背景会联想到知名人物，也只能作为背景参照，不能替换主角身份。"
        )
        return "\n".join(lines)

    lines = ["\n[Protagonist Identity - Hard Constraint]"]
    if protagonist_name:
        lines.append(
            f"The protagonist's exact name is: {protagonist_name}. Always use this name. "
            "Never rename the protagonist as a historical figure, template character, or new invented name."
        )
    if gender_text:
        lines.append(
            f"The protagonist's gender is: {gender_text}. Pronouns, titles, and social identity must match it."
        )
    lines.append(
        "If the era evokes famous figures, treat them only as background references, never as the protagonist."
    )
    return "\n".join(lines)


def _build_round_pacing_guard(language: str) -> str:
    if language == "zh":
        return """

[MUST] 【回合节奏硬约束 - 违反即重新生成】
- 每个回合只推进一个主事件，只设置一个核心决策点。
- 本回合只能覆盖当前周当前阶段的一个连续场景，或一组直接相连的场景。
- 禁止在同一回合塞入多个会议、评审、复盘、预热、发布、下周安排等不相干事件。
- 禁止把下一周或下一个回合的实际剧情提前写完；后续事项最多作为一句背景伏笔，不展开成新事件。"""

    return """

[MUST] [Round Pacing Hard Constraint - violation means regeneration]
- Each round may advance only one main event and set up only one core decision point.
- This round may cover only one continuous scene, or a short chain of directly connected scenes.
- Do not pack multiple meetings, reviews, retrospectives, warmups, launches, or next-week plans into the same round.
- Do not pre-write the actual plot of the next week or next round; future matters may appear only as one brief foreshadowing sentence."""


def _extract_gender_text(character_settings: Optional[Dict[str, Any]]) -> str:
    gender_info = (character_settings or {}).get("gender")
    if isinstance(gender_info, dict):
        return str(gender_info.get("gender") or "").strip()
    if isinstance(gender_info, str):
        return gender_info.strip()
    return ""


def _settings_text(character_settings: Optional[Dict[str, Any]]) -> str:
    if not character_settings:
        return ""
    parts: list[str] = []
    for value in character_settings.values():
        if isinstance(value, dict):
            parts.extend(str(item) for item in value.values() if item)
        elif value:
            parts.append(str(value))
    return " ".join(parts)


def _is_modern_story_setting(character_settings: Optional[Dict[str, Any]]) -> bool:
    dated_era = dated_story_era(character_settings or {})
    if dated_era:
        return dated_era == "modern"
    text = _settings_text(character_settings)
    if not text:
        return True
    ancient_cues = [
        "古代",
        "唐朝",
        "宋朝",
        "元朝",
        "明朝",
        "清朝",
        "江湖",
        "宫廷",
        "修仙",
    ]
    if any(cue in text for cue in ancient_cues):
        return False
    modern_cues = [
        "现代",
        "当代",
        "2020",
        "2021",
        "2022",
        "2023",
        "2024",
        "互联网",
        "职场",
        "都市",
    ]
    if any(cue in text for cue in modern_cues):
        return True

    realistic_cues = [
        "产品经理",
        "公司",
        "创业",
        "职业",
        "工作",
        "上班",
        "同事",
        "大学",
        "学校",
        "¥",
        "元",
    ]
    if any(cue in text for cue in realistic_cues):
        return True

    realistic_sections = {"basic", "career", "education", "family", "relationships"}
    settings = character_settings or {}
    return any(section in settings for section in realistic_sections)


def _zh_chapter_label(total_chapter: int) -> str:
    chapter_number_zh = [
        "一",
        "二",
        "三",
        "四",
        "五",
        "六",
        "七",
        "八",
        "九",
        "十",
        "十一",
        "十二",
        "十三",
        "十四",
        "十五",
        "十六",
        "十七",
        "十八",
        "十九",
        "二十",
    ]
    if total_chapter <= len(chapter_number_zh):
        return f"第{chapter_number_zh[total_chapter - 1]}回"
    return f"第{total_chapter}回"


def _round_name(round_index: int, language: str) -> str:
    names = ("周一", "周中", "周末") if language == "zh" else ("Monday", "Midweek", "Weekend")
    if 0 <= round_index < len(names):
        return names[round_index]
    return f"第{round_index + 1}轮" if language == "zh" else f"Round {round_index + 1}"


def _zh_timeline_title(week_index: int, round_index: int) -> str:
    return f"第{week_index + 1}周·{_round_name(round_index, 'zh')}"


def _decision_week(decision: Dict[str, Any]) -> str:
    """Stored decisions use the same zero-based weeks as the current state."""
    index = decision.get("week")
    if type(index) is int and index >= 0:
        return str(index + 1)
    return "?"


def _build_zh_chapter_constraint(
    total_chapter: int,
    week_index: int,
    round_index: int,
    character_settings: Optional[Dict[str, Any]],
) -> str:
    is_first_chapter = total_chapter == 1
    if _is_modern_story_setting(character_settings):
        timeline_title = _zh_timeline_title(week_index, round_index)
        return f"""
【时间线标题约束 - 必须严格遵守】
- 本段故事是整体叙事的第{total_chapter}章，对应时间线：{timeline_title}
- {'这是故事开篇，之前没有任何情节，绝对禁止提及"上回""上次""之前"等暗示前情的内容' if is_first_chapter else '可以自然承接前文，但严禁编造不在上文提供的历史中的过往事件'}
- 开头必须以现代时间线标题开场："{timeline_title} 现场标题"
- 标题应短促、写实、贴近现实主义或职场题材；禁止使用章回体、七字对仗或古风标题
- 标题后空一行，再开始正文
"""

    chapter_label = _zh_chapter_label(total_chapter)
    return f"""
【章节号约束 - 必须严格遵守】
- 本段故事是整体叙事的{chapter_label}（第{total_chapter}章）
- {'这是故事的开篇第一回，之前没有任何情节，绝对禁止提及"上回""上次""之前"等暗示前情的内容' if is_first_chapter else '可以自然承接前文，但严禁编造不在上文提供的历史中的过往事件'}
- 故事开头必须使用"{chapter_label}"作为章节标识，然后接一句7字对仗标题（如"{chapter_label} 寒冬初遇知音少"）
- 章节标题后空一行，再开始正文
"""


def get_custom_choice_effects_prompt(
    character_settings: dict,
    current_state: dict,
    language: str = "zh",
) -> str:
    """
    生成自定义选择效果的 system prompt。

    Args:
        character_settings: 角色设定
        current_state: 当前玩家状态
        language: 语言

    Returns:
        System prompt 字符串
    """
    import json

    if language == "zh":
        return f"""你是一个人生模拟游戏的叙事引擎。玩家选择了一个自定义的行动，请根据当前情境和玩家的选择，生成合理的属性变化。

角色设定：{json.dumps(character_settings or {}, ensure_ascii=False)}
当前状态：精力={current_state.get('energy', 50)}, 情绪={current_state.get('mood', 50)}, 学识={current_state.get('knowledge', 50)}

属性变化范围说明：
- energy(精力): -20到20，负值表示累了，正值表示休息恢复
- mood(情绪): -20到20，负值表示不开心，正值表示开心
- knowledge(学识): -10到15，正值表示学到东西

注意：属性变化应该合理，不要过于极端。大多数情况下变化应该在 -10 到 10 之间。

请仅返回JSON格式的属性变化：
{{
  "energy": 0,
  "mood": 0,
  "knowledge": 0
}}"""
    else:
        return f"""You are a narrative engine for a life simulation game. The player chose a custom action. Based on the current situation and player's choice, generate reasonable attribute changes.

Character settings: {json.dumps(character_settings or {}, ensure_ascii=False)}
Current state: Energy={current_state.get('energy', 50)}, Mood={current_state.get('mood', 50)}, Knowledge={current_state.get('knowledge', 50)}

Attribute change ranges:
- energy: -20 to 20, negative means tired, positive means rested
- mood: -20 to 20, negative means unhappy, positive means happy
- knowledge: -10 to 15, positive means learned something

Note: Changes should be reasonable, not extreme. Most changes should be between -10 and 10.

Return ONLY JSON format:
{{
  "energy": 0,
  "mood": 0,
  "knowledge": 0
}}"""


def get_custom_choice_result_prompt(
    character_settings: dict,
    current_state: dict,
    language: str = "zh",
    length_requirement: Optional[str] = None,
) -> str:
    """
    生成自定义选择完整结果（包含故事续写和属性变化）的 system prompt。

    Args:
        character_settings: 角色设定
        current_state: 当前玩家状态
        language: 语言

    Returns:
        System prompt 字符串
    """
    import json

    required_cast_context = build_required_cast_constraints(
        character_settings or {}, language
    )
    modern_world_boundary = build_realistic_modern_world_boundary(
        character_settings or {}, language
    )
    era_constraints = _build_era_anachronism_constraints(
        character_settings or {}, language
    )
    authority_context_parts = [
        part
        for part in [required_cast_context, modern_world_boundary, era_constraints]
        if part
    ]
    if language == "zh":
        authority_context = (
            "\n【人设与世界边界硬约束】\n" + "\n".join(authority_context_parts)
            if authority_context_parts
            else ""
        )
    else:
        authority_context = (
            "\n[Character and World Boundary Hard Constraints]\n"
            + "\n".join(authority_context_parts)
            if authority_context_parts
            else ""
        )

    voice = perspective_of(current_state)
    if language == "zh":
        localized_length = length_requirement or resolve_prompt_length_requirement(
            NarrativeKind.CONTINUATION, "expert", language
        )
        return f"""你是一个人生模拟游戏的叙事引擎。玩家选择了一个自定义的行动，你需要：
1. 根据当前情境和玩家的选择，生成合理的故事续写（{localized_length}）
2. 生成合理的属性变化（必须符合逻辑）
3. 采用{narrative_person(voice, language)}叙述，对话和信件原文的每一段都用成对的“…”标明，即使中间穿插了人物的反应。

角色设定：{json.dumps(character_settings or {}, ensure_ascii=False)}
当前状态：精力={current_state.get('energy', 50)}, 情绪={current_state.get('mood', 50)}, 学识={current_state.get('knowledge', 50)}
{authority_context}

属性变化范围说明：
- energy(精力): -20到20，负值表示累了，正值表示休息恢复
- mood(情绪): -20到20，负值表示不开心，正值表示开心
- knowledge(学识): -10到15，正值表示学到东西

注意：属性变化应该合理，不要过于极端。大多数情况下变化应该在 -10 到 10 之间。

请返回JSON格式：
{{
  "story_continuation": "故事续写...",
  "effects": {{
    "energy": 0,
    "mood": 0,
    "knowledge": 0
  }}
}}"""
    else:
        localized_length = length_requirement or resolve_prompt_length_requirement(
            NarrativeKind.CONTINUATION, "expert", language
        )
        direction = "Narrate in third person" if voice == "third" else f"Use {voice}-person narration"
        return f"""You are a narrative engine for a life simulation game. The player chose a custom action. You need to:
1. Generate a reasonable story continuation ({localized_length}) based on the situation and choice
2. Generate reasonable attribute changes (must be logical)
3. {direction}. Enclose each paragraph of dialogue and letters in paired “…” marks, including after a reaction. Avoid Markdown italics.

Character settings: {json.dumps(character_settings or {}, ensure_ascii=False)}
Current state: Energy={current_state.get('energy', 50)}, Mood={current_state.get('mood', 50)}, Knowledge={current_state.get('knowledge', 50)}
{authority_context}

Attribute change ranges:
- energy: -20 to 20, negative means tired, positive means rested
- mood: -20 to 20, negative means unhappy, positive means happy
- knowledge: -10 to 15, positive means learned something

Note: Changes should be reasonable, not extreme. Most changes should be between -10 and 10.

Return JSON format:
{{
  "story_continuation": "Story continuation...",
  "effects": {{
    "energy": 0,
    "mood": 0,
    "knowledge": 0
  }}
}}"""


def get_custom_choice_user_prompt(
    event_description: str,
    custom_text: str,
    language: str = "zh",
) -> str:
    """
    生成自定义选择的 user prompt。

    Args:
        event_description: 事件描述
        custom_text: 用户自定义选择文本（已清洗）
        language: 语言

    Returns:
        User prompt 字符串
    """
    if language == "zh":
        return f"""当前情境：
{event_description}

玩家的选择：{custom_text}

只返回一个 JSON 对象，首字符为 {{，末字符为 }}。将全部故事写入 story_continuation 字符串，段落间用 \\n\\n 分隔。将属性变化写入同一对象的 effects 字段。对象外不要输出正文或其他内容。"""
    else:
        return f"""Current situation:
{event_description}

Player's choice: {custom_text}

Return one JSON object starting with {{ and ending with }}. Put the entire story in the story_continuation string, separating paragraphs with \\n\\n. Include effects in the same object. No text outside the object."""


# ==================== 事件生成 Prompts ====================


def get_event_generation_prompt(
    player_state: Dict[str, Any],
    language: str = "en",
    current_phase: str = "early_career",
    character_settings: Optional[Dict[str, Any]] = None,
    opening_story: Optional[str] = None,
    last_event_description: Optional[str] = None,
    four_week_summary: Optional[str] = None,
    yearly_summary: Optional[str] = None,
    game_date_info: Optional[Dict[str, Any]] = None,
    pending_storylines: Optional[list] = None,
    established_facts: Optional[list] = None,
    world_model: Optional[Any] = None,
    quality_level: str = "expert",
) -> str:
    """
    Generate the prompt for AI event generation.

    Args:
        player_state: Current player state dictionary
        language: Language code ('en' or 'zh')
        current_phase: Current life phase description
        character_settings: Character background settings
        opening_story: The opening story text for narrative continuity
        last_event_description: The last event description for continuity
        four_week_summary: Recent 4-week summary for context
        yearly_summary: Yearly summary (randomly included) for context
        game_date_info: Game-internal date info for time consistency
        pending_storylines: Unresolved storylines for narrative continuity
        world_model: Optional WorldModel instance for consistency constraints

    Returns:
        Formatted prompt string
    """

    if language == "zh":
        return _get_chinese_prompt(
            player_state,
            current_phase,
            character_settings,
            opening_story,
            last_event_description,
            four_week_summary,
            yearly_summary,
            game_date_info,
            pending_storylines,
            established_facts,
            world_model=world_model,
            quality_level=quality_level,
        )
    else:
        return _get_english_prompt(
            player_state,
            current_phase,
            character_settings,
            opening_story,
            last_event_description,
            four_week_summary,
            yearly_summary,
            game_date_info,
            pending_storylines,
            established_facts,
            world_model=world_model,
            quality_level=quality_level,
        )


def _get_english_prompt(
    player_state: Dict[str, Any],
    current_phase: str,
    character_settings: Optional[Dict[str, Any]] = None,
    opening_story: Optional[str] = None,
    last_event_description: Optional[str] = None,
    four_week_summary: Optional[str] = None,
    yearly_summary: Optional[str] = None,
    game_date_info: Optional[Dict[str, Any]] = None,
    pending_storylines: Optional[list] = None,
    established_facts: Optional[list] = None,
    world_model: Optional[Any] = None,
    quality_level: str = "expert",
) -> str:
    """English prompt template."""

    age = player_state.get("age", 22)
    energy = player_state.get("energy", 70)
    mood = player_state.get("mood", 60)
    knowledge = player_state.get("knowledge", 50)
    relationships = _prompt_relationships(
        player_state, character_settings, resolve_protagonist_name(player_state, character_settings, None)
    )

    rel_str = ", ".join(
        [f"{name}({affinity})" for name, affinity in relationships.items()]
    )
    if not rel_str:
        rel_str = "None"

    phase_descriptions = {
        "early_career": "early career phase (just starting out)",
        "establishing": "establishment phase (building career and relationships)",
        "growth": "growth phase (expanding opportunities)",
        "consolidation": "consolidation phase (stabilizing life)",
    }
    phase_desc = phase_descriptions.get(current_phase, current_phase)

    # Build character context and available people
    character_context, available_people = _build_full_character_context(
        character_settings, "en"
    )
    available_people_str = _build_available_people_constraint(available_people, "en")
    required_cast_context = build_required_cast_constraints(
        character_settings or {}, "en"
    )

    # Build time context
    time_context = _build_time_context(game_date_info, "en")

    # Build pending storylines context
    storylines_context = _build_pending_storylines_context(pending_storylines, "en")

    # Build established facts context
    facts_context = _build_established_facts_context(established_facts, "en")

    # Build world model constraints
    world_model_context = _build_world_model_constraints(
        world_model, "en", established_facts
    )

    # Build logic constraints
    logic_constraints = _build_logic_constraints(game_date_info, "en")

    # Build era anachronism constraints
    era_constraints = _build_era_anachronism_constraints(character_settings, "en")

    # Build decision history summary
    history_str = "None"
    decision_history = player_state.get("decision_history", [])
    if decision_history:
        recent_decisions = decision_history[-5:]  # Last 5 decisions
        history_parts = []
        for d in recent_decisions:
            history_parts.append(
                f"Week {_decision_week(d)}: {d.get('choice')} (Event: {d.get('event')[:50]}...)"
            )
        history_str = "\n".join(history_parts)

    # ★ 拐点提取：从较多的历史中提取关键信息，帮助AI识别重复模式
    recent_topics_str = ""
    if len(decision_history) > 5:
        older_decisions = decision_history[-30:-5]  # 6-30个前的决策
        if older_decisions:
            topic_parts = []
            for d in older_decisions:
                event_snippet = d.get("event", "")[:80]
                topic_parts.append(f"W{_decision_week(d)}: {event_snippet}")
            recent_topics_str = "\n".join(topic_parts)

    # ★ 构建更早历史上下文字符串（避免在f-string中使用反斜杠）
    older_history_section_en = ""
    if recent_topics_str:
        older_history_section_en = (
            "\n\n【Older History Summaries - MUST NOT repeat these plots】\n"
            + recent_topics_str
        )

    length_requirement = resolve_prompt_length_requirement(
        NarrativeKind.ROUND, quality_level, "en"
    )
    option_length_requirement = resolve_option_length_requirement("en")
    paragraph_rule = (
        "Break the story into coherent paragraphs; do not return one oversized unbroken block"
        if get_feature("unified_narrative_budgets")
        else _LEGACY_EVENT_PARAGRAPH_EN
    )
    event_schema_description = (
        "A vivid description that follows the required narrative budget"
        if get_feature("unified_narrative_budgets")
        else _LEGACY_EVENT_SCHEMA_EN
    )
    prompt = f"""You are a "fate engine" for a life simulation game. Generate a life event that requires the player to make a meaningful choice.

MOST IMPORTANT REQUIREMENTS:
1. **MUST use third-person narration** ("he/she" not "I/you"), keep consistent perspective throughout
2. {length_requirement}, with dialogue, scene descriptions, and key moments. Write it with depth and engagement.

【Complete Character Settings - MUST STRICTLY FOLLOW】
{character_context if character_context else "Standard modern young adult"}{available_people_str}
{required_cast_context}{time_context}

【近期历史 - 禁止重复相似情节】
{history_str}{older_history_section_en}

【Current Player State】
Age: {age} years old
Energy: {energy}/100
Mood: {mood}/100
Knowledge: {knowledge}/100
Key Relationships: {rel_str}{storylines_context}{facts_context}{world_model_context}

【Generation Requirements - MUST STRICTLY FOLLOW】
1. **CRITICAL: Event must be highly relevant to character settings**:
   - **Era Background**: Must strictly match character's era (if ancient, cannot have "company", "client proposal", "mentor" etc. modern concepts)
   - **Occupation/Identity**: Must match character's identity (if student, cannot have workplace events; if spy, cannot have ordinary company work)
   - **Family Background**: If family situation is special, reflect it in the event
   - **Personality Traits**: Event must match character's personality (introverted/extroverted, adventurous/conservative, etc.)
   - **Social Relationships**: **All people in the event MUST and ONLY come from the "Available People List"**, cannot create new people
2. Event must relate to at least two state values (energy, mood, knowledge, or relationships)
3. Event should fit the "{phase_desc}" life stage and strictly match character settings
4. Provide exactly 3 options, each clearly listing effects on [energy, mood, knowledge]; each option should be {option_length_requirement} and rewrite any option over 16 words
5. **{length_requirement} - engaging and immersive**:
   - Write it as a compelling scene with depth
   - Include 3-5 meaningful dialogue exchanges
   - Include essential dialogue, expressions, actions, inner thoughts
   - Use quotation marks for dialogue, e.g.: She said, "Why are you here today?"
   - Focus on the key decision point while building atmosphere
6. **Proper Punctuation (violation = failure)**:
   - Dialogue MUST be wrapped in quotation marks
   - Every sentence MUST end with a period, question mark, or exclamation mark
   - Use commas and semicolons for clause breaks; no run-on sentences over 30 words without punctuation
   - No paragraphs without any punctuation
   - Do not mix Chinese and English punctuation
   - **Paragraph breaks**: {paragraph_rule}
7. Options should present real trade-offs - no option should be clearly superior
8. Relationship effects should be specified as "relationships": {{"name": +/-value}}, **name MUST come from Available People List**
9. **IMPORTANT: Based on the character's personality, abilities, interests, and life vision, mark each option with "likely_choice": true/false to indicate what the character would most likely choose. At least one option should have likely_choice: true.**
10. **ABSOLUTELY FORBIDDEN to generate events that don't match character background**, for example:
    - Ancient character encounters "company", "client proposal", "mentor", "Friday after work" etc. modern concepts
    - Student character encounters "company innovation competition", "client proposal" etc. workplace events
    - Spy character encounters "company innovation competition", "client proposal" etc. ordinary workplace events
    - Event contains people not in the "Available People List"
11. **CRITICAL: Each generated event should be completely different from recent history. Avoid repeating the same plot and options. Be creative and create diverse life scenarios.**
    - **FORBIDDEN opening patterns**: Do not start with "XX sat in the study", "candles flickered", "dawn was breaking" or similar cliché openings that have been used before
    - **FORBIDDEN repeated props**: Do not reuse the same props (e.g. "three documents on the desk", "a letter", "a report") across consecutive events
    - **FORBIDDEN repeated entrances**: Do not have characters always "push open the door" or "walk in quickly" - vary how characters appear
    - **FORBIDDEN atmosphere recycling**: Do not repeat the same weather/atmosphere descriptions (rain, fog, candlelight shadows)
    - **Vary story structure**: Start from different moments (mid-conversation, mid-action, a surprising discovery) rather than always from "morning in a room"
    - **Vary conflict types**: Rotate between interpersonal conflicts, moral dilemmas, unexpected discoveries, external crises, personal growth moments{logic_constraints}
{era_constraints}
13. **NO FOURTH-WALL BREAKING**: The story must NEVER contain meta-commentary, references to 'game', 'simulation', 'system', 'stats', 'energy points', 'mood value', etc. No author asides, no addressing the reader, no explaining creative intent. The story must remain fully immersed in the character's world.
14. **DO NOT FABRICATE PAST EVENTS**: Any past events referenced in the story MUST come from the context provided above. ABSOLUTELY FORBIDDEN to invent memories, conversations, events or experiences that never happened. Do not mention uncertain past events.

REMINDER: event_description: {length_requirement}. Focus on the key moment with atmosphere and depth.

【Output Format】
You MUST return ONLY valid JSON in this exact format:
{{
  "event_description": "{event_schema_description}"
  "options": [
    {{
      "text": "Option A description (concise, within the option length requirement)",
      "effects": {{
        "energy": -10,
        "mood": 5,
        "knowledge": 0,
        "relationships": {{"Alice": -10}}
      }},
      "likely_choice": true
    }},
    {{
      "text": "Option B description (concise, within the option length requirement)",
      "effects": {{
        "energy": -20,
        "mood": -10,
        "knowledge": 5
      }}
    }}
  ]
}}

Now generate a new event based on the player state above. Return ONLY the JSON, no additional text."""

    return prompt


def _get_chinese_prompt(
    player_state: Dict[str, Any],
    current_phase: str,
    character_settings: Optional[Dict[str, Any]] = None,
    opening_story: Optional[str] = None,
    last_event_description: Optional[str] = None,
    four_week_summary: Optional[str] = None,
    yearly_summary: Optional[str] = None,
    game_date_info: Optional[Dict[str, Any]] = None,
    pending_storylines: Optional[list] = None,
    established_facts: Optional[list] = None,
    world_model: Optional[Any] = None,
    quality_level: str = "expert",
) -> str:
    """Chinese prompt template."""

    age = player_state.get("age", 22)
    energy = player_state.get("energy", 70)
    mood = player_state.get("mood", 60)
    knowledge = player_state.get("knowledge", 50)
    week = player_state.get("week", 0)
    current_round = player_state.get("current_round", 0)
    rounds_per_week = player_state.get("rounds_per_week", 3)
    # ★ 计算总章节号（从1开始），强制LLM使用正确的章节号
    total_chapter = week * rounds_per_week + current_round + 1
    relationships = _prompt_relationships(
        player_state, character_settings, resolve_protagonist_name(player_state, character_settings, None)
    )

    rel_str = "，".join(
        [f"{name}({affinity})" for name, affinity in relationships.items()]
    )
    if not rel_str:
        rel_str = "无"

    phase_descriptions = {
        "early_career": "职场新人阶段",
        "establishing": "立业阶段",
        "growth": "成长期",
        "consolidation": "稳定期",
    }
    phase_desc = phase_descriptions.get(current_phase, current_phase)

    # Build character context and available people
    character_context, available_people = _build_full_character_context(
        character_settings, "zh"
    )
    available_people_str = _build_available_people_constraint(available_people, "zh")
    required_cast_context = build_required_cast_constraints(
        character_settings or {}, "zh"
    )

    # Build time context
    time_context = _build_time_context(game_date_info, "zh")

    # Build pending storylines context
    storylines_context = _build_pending_storylines_context(pending_storylines, "zh")

    # Build established facts context
    facts_context = _build_established_facts_context(established_facts, "zh")

    # Build world model constraints
    world_model_context = _build_world_model_constraints(
        world_model, "zh", established_facts
    )

    # Build logic constraints
    logic_constraints = _build_logic_constraints(game_date_info, "zh")

    # Build era anachronism constraints
    era_constraints = _build_era_anachronism_constraints(character_settings, "zh")

    # Build decision history summary
    history_str = "无"
    decision_history = player_state.get("decision_history", [])
    if decision_history:
        recent_decisions = decision_history[-5:]  # 最近5个决策
        history_parts = []
        for d in recent_decisions:
            history_parts.append(
                f"第{_decision_week(d)}周：{d.get('choice')}（事件：{d.get('event')[:50]}...）"
            )
        history_str = "\n".join(history_parts)

    # ★ 拐点提取：从较多的历史中提取关键信息，帮助AI识别重复模式
    recent_topics_str = ""
    if len(decision_history) > 5:
        older_decisions = decision_history[-30:-5]  # 6-30个前的决策
        if older_decisions:
            topic_parts = []
            for d in older_decisions:
                event_snippet = d.get("event", "")[:80]
                topic_parts.append(f"第{_decision_week(d)}周: {event_snippet}")
            recent_topics_str = "\n".join(topic_parts)

    # Build story context for narrative continuity
    story_context = ""
    # Use opening story for first few weeks (week 0 or 1), or when no event history yet
    if opening_story and (week <= 1 or not last_event_description):
        # First week: continue from opening story
        story_context = f"""\n【开场故事】
{opening_story}

请基于以上开场故事，续写后续情节。故事要自然接续开场情境，描述大约1周内发生的事情。"""
    elif last_event_description:
        # Subsequent weeks: continue from last event
        story_context = f"""\n【上周故事】
{last_event_description}

请基于上周的故事，续写本周（第{week + 1}周）的新故事。故事要有连续性，描述大约1周内发生的事情。"""

    # Add 4-week summary context if available
    summary_context = ""
    if four_week_summary:
        summary_context += f"""\n【近期总结（最近4周）】
{four_week_summary}
"""

    # Add yearly summary context if provided (randomly selected)
    if yearly_summary:
        summary_context += f"""\n【年度回顾】
{yearly_summary}
"""

    # ★ 构建更早历史上下文字符串（避免在f-string中使用反斜杠）
    older_history_section = ""
    if recent_topics_str:
        older_history_section = (
            "\n\n【更早的历史事件摘要 - 禁止与这些情节雷同】\n" + recent_topics_str
        )

    # ★ 章节号约束：明确告知LLM当前是第几章，防止从错误数字开始
    chapter_constraint = _build_zh_chapter_constraint(
        total_chapter,
        week,
        current_round,
        character_settings,
    )

    length_requirement = resolve_prompt_length_requirement(
        NarrativeKind.ROUND, quality_level, "zh"
    )
    option_length_requirement = resolve_option_length_requirement("zh")
    paragraph_rule = (
        "按语义适时换段，禁止返回一整块无换行的超长段落"
        if get_feature("unified_narrative_budgets")
        else _LEGACY_EVENT_PARAGRAPH_ZH
    )
    event_schema_description = (
        "遵守当前叙事预算的生动描述"
        if get_feature("unified_narrative_budgets")
        else _LEGACY_EVENT_SCHEMA_ZH
    )
    prompt = f"""你是一个人生模拟游戏的"命运引擎"。请根据以下玩家状态和角色设定，以故事续写的方式生成一个需要拉择的生活事件。

最重要的要求：
1. **必须使用第三人称叙事**（"他/她"而非"我/你"），保持全文人称统一
2. {length_requirement}，包含丰富的人物对话、场景描写、内心活动。要生动有深度，聚焦核心决策时刻。{story_context}{summary_context}
{chapter_constraint}

【角色完整设定 - 必须严格遵守】
{character_context if character_context else "标准现代青年"}{available_people_str}
{required_cast_context}{time_context}

**人物约束（严格禁止创造新人物）**：
- 所有出现在事件中的人物名字必须且只能来自上方"可用人物列表"
- 绝对禁止凭空创造任何新人物
- 如果需要其他人物，请使用模糊称谓（如"一位同事""一个朋友"）

【近期历史 - 禁止重复相似情节】
{history_str}{older_history_section}

**★ 反重复红线（违反任何一条即为失败）★**：
- 禁止以"某人坐在书房/值房"、"烛火摇曳"、"晨光熙微"、"天还未亮"等老套开头
- 禁止用"案上攓着三份文书"、"一封密报"等作为**万能开场道具**——核心剧情物件（如角色持有的信物、武器）正常提及不受限，但描写方式必须每次不同
- 禁止人物每次都"推门进来""快步走来"——应变化登场方式
- 禁止回收相同的天气/氛围描写（细雨、晨雾、烛火影子拉得很长、晨光）——每个场景的环境感官必须独特
- **故事结构必须变化**：不要总是"早晨在房间"开始，可以从对话中场、行动中场、意外发现、突发危机等时刻开始
- **冲突类型必须轮换**：人际矛盾、道德困境、意外发现、外部危机、个人成长等不同类型交替使用
- **注意区分**：核心剧情道具/人物/地点的合理复现 ≠ 重复。重复是指用相同的描写句式、相同的场景结构、相同的氛围词来偷懒

【玩家当前状态】
年龄：{age}岁
精力：{energy}/100
情绪：{mood}/100
学识：{knowledge}/100
关键关系：{rel_str}{storylines_context}{facts_context}{world_model_context}

【生成要求 - 必须严格遵守】
1. **CRITICAL：事件必须与角色的基本设定高度相关**：
   - **时代背景**：必须严格符合角色的时代设定（如果是古代，不能出现"公司"、"客户提案"、"导师"等现代概念；如果是未来，要体现未来科技）
   - **职业/身份**：必须符合角色的身份（如果是学生，不能出现职场事件；如果是间谍，不能出现普通公司工作）
   - **家庭背景**：如果家庭情况特殊，要在事件中体现
   - **性格特点**：事件要符合角色的性格（内向/外向、冒险/保守等）
   - **社会关系**：**事件中出现的所有人物必须且只能来自"可用人物列表"**，不能凭空创造新人物
2. 事件必须与至少两项状态值相关（精力、情绪、学识或关系）
3. 事件应贴近"{phase_desc}"人生阶段，并严格符合角色的基本设定
4. 提供恰好3个选项，每个选项{option_length_requirement}，过长选项必须重写，并明确列出对【精力、情绪、学识】的影响值
5. **{length_requirement}，生动有深度**：
   - 写成有吸引力的场景片段，有一定深度
   - 包含3-5轮有意义的对话交流
   - 包含必要的对话、表情、动作、内心活动
   - 对话用引号表示，如：她说："你今天怎么来了？"
   - 聚焦核心决策点，同时营造氛围
6. **正确使用标点符号（违反即失败）**：
   - 对话必须用中文引号 "" 包裹
   - 每句话末尾必须使用句号、问号或感叹号
   - 句内必须使用逗号、顿号合理断句，禁止出现超过30字无标点的情况
   - 禁止出现没有标点的大段连续文字
   - 标点禁止中英混用
   - **合理分段**：{paragraph_rule}
7. 选项应呈现真实的权衡取舍，不应有明显最优选项
8. 关系影响应指定为"relationships": {{"姓名": +/-数值}}，**姓名必须来自可用人物列表**
9. **重要：根据角色的性格特点、能力、兴趣和人生愿景，在选项中标注"likely_choice": true/false，表示该角色最可能做出的选择。每个事件至少有一个likely_choice为true的选项。**
10. **绝对禁止生成与角色背景不符的事件**，例如：
    - 古代角色遇到"公司"、"客户提案"、"导师"、"周五下班"等现代概念
    - 学生角色遇到"公司内部创新大赛"、"客户提案"等职场事件
    - 间谍角色遇到"公司内部创新大赛"、"客户提案"等普通职场事件
    - 事件中出现不在"可用人物列表"中的人物
11. **CRITICAL：每次生成的事件应该与近期历史完全不同，避免重复相同的情节和选项。发挥创意，创造多样化的生活场景。**
    - **禁止套路开头**：不要再用"某人坐在书房"、"烛火摇曳"、"晨光熙微"、"天还未亮"等已用过的开头
    - **禁止万能道具开场**：不要用"案上攓着三份文书"、"一封密报"等作为通用场景道具——核心剧情物件正常提及不受限，但描写角度必须变化
    - **禁止重复登场**：人物不要每次都"推门进来""快步走来"，应变化登场方式
    - **禁止回收氛围**：不要重复相同的天气/氛围描写（细雨、晨雾、烛火影子拉得很长、晨光）——每个场景的感官细节必须独特
    - **故事结构必须变化**：不要总是"早晨在房间"开始，可从对话中场、行动中场、意外发现、突发危机开始
    - **冲突类型必须轮换**：人际矛盾、道德困境、意外发现、外部危机、个人成长等交替使用
    - **注意区分**：核心道具/人物/地点的剧情性复现是正常的，重复指的是用相同的句式、结构、氛围词偷懒{logic_constraints}
{era_constraints}
13. **严禁跳脱叙事**：故事中绝对不能出现任何打破第四面墙的内容，包括但不限于：提及"游戏""模拟""系统""属性值""精力值""情绪值"等元信息；出现作者旁白、对读者说话、解释创作意图；出现对故事本身的评论或总结性元叙述。故事应完全沉浸在角色的世界中。
14. **严禁编造过往事件**：故事中提到的任何过去发生的事情，必须来自上面提供的上下文（上周故事、近期总结、年度回顾等）。绝对禁止凭空捏造从未发生过的回忆、对话、事件或经历。不确定的过往不要提及。

再次强调：event_description 必须遵守“{length_requirement}”，生动有深度！

【输出格式】
你必须仅返回有效的JSON格式，格式如下：
{{
  "event_description": "{event_schema_description}"
  "options": [
    {{
      "text": "选项A描述（符合选项长度要求）",
      "effects": {{
        "energy": -10,
        "mood": 5,
        "knowledge": 0,
        "relationships": {{"李华": -10}}
      }},
      "likely_choice": true
    }},
    {{
      "text": "选项B描述（符合选项长度要求）",
      "effects": {{
        "energy": -20,
        "mood": -10,
        "knowledge": 5
      }}
    }}
  ]
}}

现在根据上述玩家状态和角色设定生成一个新事件。**必须严格符合角色设定，且与历史情节完全不同。**仅返回JSON，不要添加任何其他文本。"""

    return prompt


def _daily_prompt_timeline(player_state: Dict[str, Any]) -> Dict[str, Any]:
    """Prefer calendar authorities, retaining older projections that have only a display date."""
    timeline = player_state.get("timeline")
    if not isinstance(timeline, dict) or timeline.get("version") != 2:
        return {}
    if timeline.get("start_date") and type(timeline.get("day_index")) is int:
        try:
            return normalize_daily_timeline(timeline)
        except (ValueError, OverflowError):
            pass
    return timeline


def build_current_story_facts(
    player_state: Dict[str, Any], language: str, *, include_date: bool = True
) -> str:
    """Keep present-day facts separate from the protagonist's opening profile."""
    zh = language == "zh"
    lines = []
    if include_date:
        date = _daily_prompt_timeline(player_state).get("current_date")
        if date:
            lines.append(f"当前日期：{date}" if zh else f"Current date: {date}")
    age = player_state.get("age")
    if isinstance(age, int) and not isinstance(age, bool) and age >= 0:
        lines.append(f"主角当前年龄：{age}岁" if zh else f"Protagonist — Current age: {age}")
    if not lines:
        return ""
    lines.append(
        "角色档案中的年份和起始年龄属于开局背景。回忆和其他人物的年龄不改变主角的当前状态。"
        if zh else
        "The profile year and starting age describe the opening. Memories and other "
        "characters' ages do not change the protagonist's current state."
    )
    return "[MUST] " + "\n".join(lines)


def get_result_generation_prompt(
    event_description: str,
    chosen_option: str,
    effects: Dict[str, Any],
    language: str = "en",
    character_settings: Optional[Dict[str, Any]] = None,
    recent_context: str = "",
    is_custom: bool = False,
    length_requirement: Optional[str] = None,
    player_state: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Generate prompt for story continuation after player's choice.

    This prompt generates a detailed story continuation whose localized length
    is resolved by the narrative budget:
    - Continues the narrative from the event
    - Shows the immediate consequences of the player's choice
    - Includes character interactions and dialogue where appropriate
    - Maintains consistency with the character settings
    """
    # 清洗用户选择输入，防止 prompt 注入
    sanitized_chosen_option = sanitize_user_choice(chosen_option)

    # Build character context
    current_facts = build_current_story_facts(player_state or {}, language)
    char_context = f"\n{current_facts}" if current_facts else ""
    voice = perspective_of(player_state or {})
    background = backstory((player_state or {}).get("prior_narrative"), 1, language)
    if background:
        char_context += "\n" + background
    protagonist = resolve_protagonist_name(player_state or {}, character_settings, None)
    if protagonist:
        char_context += (
            f"\n主角：{protagonist}" if language == "zh" else f"\nProtagonist: {protagonist}"
        )
    if character_settings:
        full_character_context, available_people = _build_full_character_context(
            character_settings, language
        )
        available_people_context = _build_available_people_constraint(
            available_people, language
        )
        required_cast_context = build_required_cast_constraints(
            character_settings, language
        )
        modern_world_boundary = build_realistic_modern_world_boundary(
            character_settings, language
        )
        era_constraints = _build_era_anachronism_constraints(
            character_settings, language
        )
        if full_character_context:
            char_context += f"\n{full_character_context}"
        if "occupation" in character_settings:
            occupation = character_settings["occupation"].get("occupation")
            if occupation:
                char_context += (
                    f"\n职业：{occupation}" if language == "zh" else f"\nOccupation: {occupation}"
                )
        if available_people_context:
            char_context += available_people_context
        if required_cast_context:
            char_context += f"\n{required_cast_context}"
        if modern_world_boundary:
            char_context += f"\n{modern_world_boundary}"
        if era_constraints:
            char_context += f"\n{era_constraints}"

    # ★ Bug #26: 自定义选择需要更强的 prompt 约束，确保 AI 严格遵循
    custom_constraint_zh = ""
    custom_constraint_en = ""
    if is_custom:
        custom_constraint_zh = (
            "\n11. **[MUST] 严格遵循自定义选择（最高优先级约束）**："
            "这是玩家自由输入的自定义行动，不是预设选项。"
            "你必须严格按照这个选择的字面意思生成后续剧情，"
            "绝对不允许偏离、忽略、替换为其他行为，"
            "也不允许将其解释为预设选项中的某一个。"
            "续写的内容必须直接体现玩家输入的这个具体行动。"
            "\n10a. 续写开头必须用一句话明确描述玩家执行了这个自定义行动的具体场景，"
            '例如："主角决定[自定义行动内容]，于是..."'
            "\n10b. 如果玩家的选择与当前情境存在冲突，"
            "你应该在故事中展现这个冲突的后果（如失败、意外、他人反对等），"
            "而不是忽略玩家的选择回到原有剧情。"
            "\n10c. 禁止生成与玩家选择方向相反的剧情。"
            "如果玩家选择'离开'，故事必须写离开后的发展，不能写'最终决定留下'。"
        )
        custom_constraint_en = (
            "\n11. **[MUST] STRICTLY FOLLOW CUSTOM CHOICE (HIGHEST PRIORITY)**: "
            "This is a free-form custom action entered by the player, NOT a preset option. "
            "You MUST generate the continuation strictly according to the literal meaning of this choice. "
            "You are absolutely FORBIDDEN from deviating, ignoring, substituting with another action, "
            "or interpreting it as one of the preset options. "
            "The continuation MUST directly reflect the specific action the player entered. "
            "\n10a. The continuation MUST begin with a sentence explicitly describing the player performing this custom action, "
            "e.g., 'The protagonist decides to [custom action], and so...'"
            "\n10b. If the player's choice conflicts with the current situation, "
            "show the CONSEQUENCES of that conflict (failure, surprise, opposition, etc.) "
            "instead of ignoring the choice and returning to the original plot."
            "\n10c. NEVER generate a continuation that goes in the OPPOSITE direction of the player's choice. "
            "If the player chooses to 'leave', the story MUST show what happens after leaving, NOT 'ultimately decides to stay'."
        )

    if language == "zh":
        localized_length = length_requirement or resolve_prompt_length_requirement(
            NarrativeKind.CONTINUATION, "expert", language
        )
        paragraph_rule = (
            "按完整场景和语义自然分段，避免过碎或整块无换行"
            if get_feature("unified_narrative_budgets")
            else _LEGACY_CONTINUATION_PARAGRAPH_ZH
        )
        direction = (
            '必须保持第三人称叙事，使用主角姓名或"他/她"，严禁使用叙述性"你"指代主角。'
            if voice == "third" else f"必须保持{narrative_person(voice, language)}叙事。"
        )
        return f"""你是一个沉浸式叙事小说作家。现在请续写以下故事，展示玩家做出选择后发生了什么。

## 角色信息{char_context}

## 当前故事
{event_description}

## 玩家的选择
{sanitized_chosen_option}

## 选择带来的影响
{effects}

## 要求
1. 续写选择后立即发生的事情。{localized_length}
2. 包含具体的场景描写、人物反应和丰富的对话（至少3-5轮自然对话）
3. 展现这个选择带来的即时后果和情感变化
4. {direction}引号中的对白、书信和内心独白保留人物自己的口吻
5. 语言生动流畅，有细节感，对话要体现人物性格
6. 正确使用标点符号：对话必须用""包裹，句末使用句号/问号/感叹号，句内用逗号合理断句。禁止出现没有标点的大段连续文字
7. 严禁跳脱叙事：不得提及"游戏""模拟""系统""属性值"等元信息，不得出现作者旁白
8. **选择必须产生独特影响**：这个续写必须是因这个特定选择才发生的，不能是换任何一个选项都能套用的通用剧情。必须体现：如果玩家选择了另一个完全不同的选项，故事的走向和发展会明显不同
9. **合理分段**：{paragraph_rule}
10. **不得重复当前故事**：当前故事已经展示给玩家，续写必须从玩家选择之后开始推进；不要重复叙述当前故事中已经发生的场景、旅程、对话或揭示{custom_constraint_zh}

仅返回续写的故事内容，不要其他说明或标题。"""
    else:
        localized_length = length_requirement or resolve_prompt_length_requirement(
            NarrativeKind.CONTINUATION, "expert", language
        )
        paragraph_rule = (
            "Use coherent scene-based paragraphs; avoid fragments and oversized unbroken blocks"
            if get_feature("unified_narrative_budgets")
            else _LEGACY_CONTINUATION_PARAGRAPH_EN
        )
        direction = (
            'Maintain third-person narration using the protagonist\'s name or pronouns. Do not address the protagonist as "you" outside quoted dialogue, letters and inner thoughts.'
            if voice == "third" else f"Maintain the original {voice}-person narration."
        )
        return f"""You are an immersive narrative writer. Continue the following story, showing what happens after the player's choice.

## Character Info{char_context}

## Current Story
{event_description}

## Player's Choice
{sanitized_chosen_option}

## Effects of Choice
{effects}

## Requirements
1. Continue from the player's choice. {localized_length}
2. Include specific scene descriptions, character reactions, and rich dialogue (at least 3-5 natural exchanges)
3. Show immediate consequences and emotional changes from this choice
4. {direction}
5. Vivid and fluid language with good details, dialogue should reflect character personality
6. Enclose each paragraph of dialogue and letters in paired “…” marks, including after a reaction. Avoid Markdown italics. End every sentence with a period, question mark or exclamation mark. Use commas for clause breaks.
7. NO FOURTH-WALL BREAKING: never mention 'game', 'simulation', 'system', 'stats', etc. No author asides
8. **Choice must have UNIQUE impact**: This continuation MUST be a direct result of THIS specific choice. It cannot be a generic outcome that would apply to any option. Show that if the player had chosen a completely different option, the story direction and development would be noticeably different
9. **Paragraph breaks**: {paragraph_rule}
10. **Do not repeat the current story**: The current story has already been shown to the player. Continue from after the player's choice; do not re-narrate scenes, travel, dialogue, or revelations that already happened in the current story{custom_constraint_en}

Return only the story continuation, no other explanations or headers."""


def build_daily_story_mode_constraint(
    player_state: Dict[str, Any],
    character_settings: Optional[Dict[str, Any]],
    language: str,
    *,
    history_context: str = "",
    prior_record: str = "",
) -> str:
    """Build daily-only continuity and personalized first-opening constraints."""
    timeline = _daily_prompt_timeline(player_state)
    if not timeline:
        return ""

    day_index = int(timeline.get("day_index") or 0)
    date = timeline.get("current_date")
    day_number = timeline.get("day_number") or day_index + 1
    history = player_state.get("day_history") or []
    prior = history[-1:]
    missing_action = False
    follow_through = day_index > 0 and get_feature("daily_choice_payoff")
    if follow_through:
        settled = daily_records(player_state)
        yesterday = [d for d in settled if d["day_index"] == day_index - 1]
        prior = yesterday if len(yesterday) == 1 else []
        follow_through = writing_choice_outcome(player_state, settled)
        missing_action = not follow_through
    perspective = perspective_of(player_state)
    prior_context = ""
    continued = False
    if day_index == 0:
        # A choice-only input can seed an action without a completed day.
        # Never carry a saved event, its choice or its effects into day zero.
        if (
            len(history) == 1
            and isinstance(history[0], dict)
            and set(history[0]) == {"choice"}
            and isinstance(history[0]["choice"], str)
        ):
            from src.ai.prompt_sanitizer import sanitize_user_choice

            action = sanitize_user_choice(history[0]["choice"])
            if action:
                prior_context = (
                    f"今天要写出的行动：{action}。用{narrative_person(perspective, language)}写出过程，结果尚未确定。"
                    if language == "zh" else
                    f"Action to show today: {action}. Use {perspective} person and leave the outcome open."
                )
    elif prior and isinstance(prior[0], dict):
        story = str(prior[0].get("event_description") or "").strip()
        choice = prior[0].get("choice") or prior[0].get("choice_text") or ""
        legacy = prior[0].get("legacy_story_continuation")
        continued = bool(
            get_feature("daily_choice_payoff") and isinstance(legacy, str) and legacy.strip()
            and story.endswith(legacy.strip())
        )
        # Only point to an accepted day if the complete text made it through
        # context trimming. A summary, a matching excerpt or another day won't do.
        if story and history_context and prior[0].get("day_index") == day_index - 1:
            header = (
                rf"^(?:第{day_index}天已接受故事：|"
                rf"\[ACCEPTED_DAY day_index={day_index - 1}\b[^\n]*\]\n已接受故事：)"
            )
            context = history_context + "\n"
            if any(
                context.startswith(story + "\n", match.end())
                for match in re.finditer(header, context, re.MULTILINE)
            ):
                story = (
                    f"见第{day_index}天已接受故事全文。"
                    if language == "zh" else
                    f"See the full accepted story for day {day_index}."
                )
        if missing_action:
            prior_context = f"昨日完整故事：{story}" if language == "zh" else f"Previous full story: {story}"
        elif language == "zh":
            source = (
                f"昨日已接受的全文，仅用于查考上一天发生的事（引号里也可能在回忆更早的话，以实际说话时间为准）。\n{prior_record}\n【昨日原文结束】"
                if prior_record else f"昨日完整故事：{story}"
            )
            prior_context = (
                f"{source}\n"
                f"昨日选择：{choice}\n"
                f"昨日实际结算：{prior[0].get('effects_applied', {})}\n"
                "昨日对话、见面和承诺只能引用昨日正文已发生的事。"
                + ("昨日已包含选择后的正文。从已发生的结果往下写，尚未得到的答复仍可争取。"
                   if continued else
                   "上一章末尾到本章之间隔了一夜。玩家选的是要做什么，不是已经做成了什么。若行动原定就在昨日余下的时辰，开头用一两句补写当时如何尝试或为何受阻，今天接着写影响。若约在今天，就到时再写，别抢先做完。"
                   if prior_record else
                   "昨日选择是今天要写出的行动，不要假设已经执行或已经得到答复。昨日若只写到一方提问，就从今天的回应写起。")
            )
        else:
            prior_context = (
                f"Previous full story: {story}\n"
                f"Previous choice: {choice}\n"
                f"Applied effects: {prior[0].get('effects_applied', {})}\n"
                "Ground yesterday's conversations, meetings and promises in the previous story. "
                + ("Continue from the outcome already shown after the choice. Leave any unanswered question open to a response."
                   if continued else
                   "Show the chosen action today. If the scene ended with a question, show today's response.")
            )

    protagonist = resolve_protagonist_name(player_state, character_settings, None)
    life_vision = str(
        player_state.get("life_vision")
        or (character_settings or {}).get("life_vision")
        or ""
    ).strip()
    if life_vision:
        from src.ai.prompt_sanitizer import sanitize_persisted_life_vision

        life_vision = sanitize_persisted_life_vision(life_vision)

    background = backstory(player_state.get("prior_narrative"), day_index, language)
    if background:
        prior_context = background + "\n" + prior_context
    if language == "zh":
        first_day = ""
        narration = "用第三人称写出选择带来的影响。" if continued else "用第三人称写出选择带来的行动，勿将选项里的“我”照搬进旁白。"
        continuity = "，必须承接昨日选择和实际结算"
        if missing_action:
            narration = "用第三人称承接已知事实，不要替主角虚构未确认的选择或结果。"
            continuity = ""
        if day_index == 0:
            narration = (
                "旁白用第三人称，从主角今天的处境写起，呈现眼前的行动和对话。"
                "始终留在场景中，不向读者介绍故事或解释写作过程。"
            )
            continuity = ""
            first_day = f"""

【首日人物开场】
- [SHOULD] 自然介绍主角“{protagonist or '主角'}”和人生愿景“{life_vision or '尚待实现的人生方向'}”；可以先写场景再引出人物与目标，段落数量由叙事需要决定
- [SHOULD] 首段优先用一句话，把人物愿景与此刻的内在或现实矛盾相扣；允许自然的多句表达
- [SHOULD] 避免“命运的齿轮”“人生十字路口”“全新旅程”等通用套话，通过具体行动展现人物，不剧透后续情节
- [SHOULD] 尽早进入今天的具体地点、动作和现场情境，不限定在第几段
- [SHOULD] 冲突与抉择可以通过行动和处境自然呈现，不必使用“却、但、选择、决定”等固定词语
"""
        ending = "故事结尾只形成今天唯一的决策点，选项用于决定明天的承接。"
        if follow_through:
            if not continued:
                narration = (
                    "用第三人称。尽早让主角亲自尝试所选行动的每一部分，别让旁人替主角办完。"
                    "若选择是委托或等待，写出托付或等待的实际影响。"
                    "保留行动条件，尤其是谁在场、谁先动、做到哪一步才可继续。传话只算发出请求。"
                    "后续真要动手时，让读者看见条件满足、受阻或改变的经过。别跳过约定，替主角反悔。"
                )
            ending = (
                f"第{day_index}天的明日是今天（第{day_number}天）。按说话当天算，不把回忆、传闻或猜测当约定。"
                "昨天交代的约期与玩家选的行动若同时挤在今天，按先后写清，不能顺延成新约。"
                "给结果留出篇幅。若受阻，写清谁因此失去了机会、保住了什么或改变了立场。"
                "今天约好的见面、答复或交付要写到当事人的回应。若落空，写出缘由和后果。"
                "时间紧的旧选择，交代这一夜如何接上，别把昨晚当成今天。"
                "收尾留给玩家一个因今天的结果才出现、过一夜仍有意义的取舍，不预写明天，别重复旧决定。"
            )
            if daily_chapter_length(player_state, language) == "listen":
                if prior_record:
                    ending += (
                        "\n\n【写给已经一路听到今天的人】约3000字，含标点，全文最多3200字。"
                        "\n开场先听见人物说话或看见当事人正做的事，必要的时地穿插进去。不要重演昨天的起笔和收尾。"
                        "开头用一小段写清所选行动如何兑现，当天到期的事也必须在文中有下文。"
                        "\n把主要篇幅留给决定性的下一场。让最受这次行动影响的那个人到场。"
                        "他有一样东西要保住。他必须现在做决定，并亲自动手。他的做法使主角原来的打算忽然不再合用。"
                        "给他足够的理由，让读者先能理解他，再感到意外。要让一件纠缠很久的事真有了结。"
                        "\n余波也要写足。写出别人付出的代价，写出事情如何反过来改变两个人的关系或处境。"
                        "听众关心的是人会怎么样。只发现一个新名字、一件物证、又约好明天再查，故事就还没写完。"
                        "停在一个有分量的回答或实际后果上，把因此产生的新两难交给玩家。"
                    )
                else:
                    ending += (
                        "按约3000字安排今天的行动。把篇幅用在局面改变之后。"
                        "开篇让昨日的行动碰上一个有自己打算的人。到中段，给一件读者等了许久的事一个明确结果。"
                        "接着让当事人据此真的做一件原先不会做的事，使原有办法行不通或打开新的路。"
                        "写到有人当场付出代价或得到好处，再写余波，可以很安静。"
                        "线索到手后要用它办事。别再以多查一处、又约一次或坐等消息代替结果。"
                        "不要用反复收放物件、复述刚才的对话凑字，也不要替玩家拍板下一次取舍。"
                    )
        if background:
            first_day = ""
            person = narrative_person(perspective, language)
            narration = narration.replace("第三人称", person).replace("，勿将选项里的“我”照搬进旁白", "")
        today = f"{date}（第{day_number}天）" if date else f"第{day_number}天"
        return f"""

【每日故事模式 v2】
今天是 {today}。日期由界面统一展示，正文不得添加日期、周数、轮次或章节标题。
{prior_context}
人物档案只提供开局背景，计划、伏笔和可能的后果不能作为已发生的往事。亲属称呼以说话人的辈分和父系、母系为准。
{narration}对白、书信和内心独白原文用成对引号。
生成今天的完整故事{continuity}。{ending}{first_day}"""

    first_day_en = ""
    narration = "Show the consequences in third person." if continued else "Narrate the chosen action in third person."
    continuity = ", carrying forward the previous choice and applied effects"
    if missing_action:
        narration = "Continue in third person from known facts. Do not invent an unconfirmed choice or its outcome."
        continuity = ""
    if day_index == 0:
        narration = (
            "Use third-person narration. Open with the protagonist's actions and dialogue in today's scene. "
            "Stay in the scene. Do not address the reader or explain how the story is being written."
        )
        continuity = ""
        first_day_en = f"""

[First-Day Character Opening]
- [SHOULD] Naturally introduce the protagonist, "{protagonist or 'the protagonist'}", and their life vision, "{life_vision or 'their unrealized direction'}"; the scene may come first, and paragraph count follows narrative needs
- [SHOULD] Prefer one concise opening sentence connecting that vision to the present conflict; natural multi-sentence openings are acceptable
- [SHOULD] Avoid generic fate/crossroads/new-journey clichés; show character through concrete actions without plot spoilers
- [SHOULD] Establish today's concrete location, action, and scene early, without a required paragraph position
- [SHOULD] Conflict and decisions may emerge through actions and circumstances without fixed words such as 'but', 'choice', or 'decide'
"""
    ending = "End at one decision point whose options determine tomorrow's continuation."
    if follow_through:
        if not continued:
            narration = (
                "In third person, show the protagonist taking the chosen action early. Do not let a bystander do it "
                "for them. For delegation or waiting, show what the decision changes. "
                "Keep the chosen terms through execution, including participants, order and prerequisites. "
                "Sending a request is not consent. Show how a condition is met, blocked or renegotiated."
            )
        ending = (
            "Give the outcome room. If blocked, show whose opportunity, security or allegiance changed. "
            "For a meeting, answer or delivery due today, show the response or what prevented it and at what cost. "
            "For an immediate choice, bridge the overnight gap without moving last night into today. "
            "Leave a new decision made possible by today's outcome that still matters tomorrow. "
            "Do not write tomorrow or repeat a decision."
        )
    if background:
        first_day_en = ""
        narration = narration.replace("third", perspective)
    today = f"{date} (day {day_number})" if date else f"day {day_number}"
    return f"""

[Daily Story Mode v2]
Today is {today}. The interface displays the date; do not add date, week, round, or chapter headings to the prose.
{prior_context}
Profiles describe the starting situation. Plans, foreshadowing and possible consequences are not past events. Use kinship terms from the speaker's perspective.
{narration} Put direct speech, letters and first-person thoughts in paired quotation marks.
Write today's complete story{continuity}. {ending}{first_day_en}"""


def _option_output_example(language: str, daily: bool, *, overnight: bool = False) -> str:
    """Show a complete set so the schema example agrees with the requested choice count."""
    import json

    options = []
    for tag, energy, mood, knowledge in (("A", -2, 1, 0), ("B", 0, -1, 2), ("C", 1, 0, -1)):
        option: Dict[str, Any] = {
            "text": f"具体行动{tag}" if language == "zh" else f"Specific action {tag}",
            "effects": {"energy": energy, "mood": mood, "knowledge": knowledge},
            "likely_choice": tag == "A",
        }
        if tag == "A":
            option["effects"]["relationships"] = {}
        if daily and not overnight:
            option["transition_text"] = (
                f"对应行动{tag}的含蓄次日转场句"
                if language == "zh" else f"A transition to tomorrow for action {tag}."
            )
        options.append(option)
    # Only the options are published. Transitions are assigned locally.
    example: Dict[str, Any] = {}
    if overnight:
        example["settled"] = "已发生的变化" if language == "zh" else "What changed"
        example["unconfirmed"] = "尚不确定的前提或空串" if language == "zh" else "Unconfirmed premise or empty string"
        example["open"] = "主角要在哪两件难以兼得的事之间作决定" if language == "zh" else "Two interests in tension"
    example["options"] = options
    return json.dumps(example, ensure_ascii=False)


def get_options_only_prompt(
    story_description: str,
    player_state: Dict[str, Any],
    character_settings: Optional[Dict[str, Any]] = None,
    language: str = "zh",
) -> str:
    """
    Generate prompt for creating options based on an existing story.
    Used when we already have the story (e.g., opening story) and only need options.

    Args:
        story_description: The existing story text
        player_state: Current player state
        character_settings: Character background settings
        language: Language code

    Returns:
        Formatted prompt string
    """
    relationships = _prompt_relationships(
        player_state, character_settings, resolve_protagonist_name(player_state, character_settings, None)
    )
    collected = _collect_available_people(character_settings)
    available_people = [p.get("name", "") for p in collected if p.get("name")]

    # Add names from current relationships
    for name in relationships.keys():
        if name not in available_people:
            available_people.append(name)

    people_list = "、".join(available_people) if available_people else "无"

    recent_choice_texts = []
    for entry in recent_decisions(player_state)[-12:]:
        if not isinstance(entry, dict):
            continue
        choice = str(entry.get("choice") or "").strip()
        if choice and choice not in recent_choice_texts:
            recent_choice_texts.append(choice)

    timeline = player_state.get("timeline")
    daily_mode = isinstance(timeline, dict) and timeline.get("version") == 2
    overnight = daily_mode and get_feature("daily_choice_payoff")
    direction = option_direction(player_state, character_settings or {}, language) if daily_mode else ""
    earlier = active_thread_source(player_state, language, already_shown=story_description) if daily_mode else ""
    # Never echo persisted transition prose into a model prompt. The local
    # post-parser enforces the 12-entry exact-duplicate window deterministically.
    recent_transition_texts: list[str] = []

    # Build character context for option generator (era, personality, key background)
    char_context_parts = []
    if character_settings:
        if "era" in character_settings:
            era = character_settings["era"]
            era_desc = era.get("era_description", "")
            era_year = era.get("year", "")
            if era_desc or era_year:
                char_context_parts.append(
                    f"时代：{era_year}年，{era_desc}"
                    if language == "zh"
                    else f"Era: {era_year}, {era_desc}"
                )
        if "traits" in character_settings:
            traits_desc = trait_summary(character_settings["traits"])
            if traits_desc:
                char_context_parts.append(
                    f"性格：{traits_desc}"
                    if language == "zh"
                    else f"Traits: {traits_desc}"
                )
        if "world" in character_settings:
            world = character_settings["world"]
            world_desc = world.get("world_description", "")
            if world_desc:
                char_context_parts.append(
                    f"世界：{world_desc}"
                    if language == "zh"
                    else f"World: {world_desc}"
                )

    char_context_str = "\n".join(char_context_parts)

    if language == "zh":
        char_section = (
            f"\n\n【角色背景】\n{char_context_str}" if char_context_str else ""
        )
        recent_choices_section = (
            "\n\n【近期已采用的选择】\n"
            + "\n".join(f"- {choice}" for choice in recent_choice_texts)
            + "\n本轮三项选择禁止逐字或等价重复上述选择；必须针对当前故事结尾提出新的取舍。"
            if recent_choice_texts
            else ""
        )
        recent_transitions_section = (
            "\n\n【最近已使用的每日转场】\n"
            + "\n".join(f"- {text}" for text in recent_transition_texts)
            + "\n新转场规范化后不得与上述任一句完全重复。"
            if recent_transition_texts
            else ""
        )
        daily_transition_requirement = (
            "\n7. 每个选项必须同时给出隐藏字段 transition_text：一句话、约12-28个汉字；"
            "含蓄承接该决定及其余韵，再把时间带向次日。不得复述选项，不显示任何数值，"
            "不预言未发生的结果，也不得引入故事中没有的新事实"
            if daily_mode
            else ""
        )
        action = "写出主角此刻能采取的具体行动。"
        if overnight:
            action = next_day_actions(language)
            daily_transition_requirement = (
                "\n7. 先按结尾核对三件事，各限20字。settled 写主角确知的变化。unconfirmed 写正文没有证实、"
                "却会影响决定的推测或待回的消息，没有则留空。open 写主角想保住哪两样东西，为什么不能兼顾。"
                "逐项检查，包括推荐项。即使猜错，行动也应当成立。否则写明条件，不能把猜测当真去通报或据此处置。"
                "别把提议算成答应。若要推翻已经生效的安排，写明改哪一项。"
            )
        option_length_requirement = resolve_option_length_requirement("zh")
        return f"""你是一个人生模拟游戏的选项生成器。基于以下故事描述，生成恰好3个用户可以选择的选项。

{earlier}【故事描述】
{story_description}

【可用人物列表】
{people_list}{char_section}{recent_choices_section}{recent_transitions_section}{direction}

【要求】
1. 看清最后几段的决策点，{action}符合人物身份、时代和性格，避免“继续前进”“思考一下”等空话。
2. 每个选项{option_length_requirement}；过长的选项必须重写
3. 每个选项明确列出对【精力(energy)、情绪(mood)、学识(knowledge)】的影响值
4. 选项应呈现真实的权衡取舍，不应有明显最优选项
5. **关系影响必须指定为"relationships": {{"姓名": +/-数值}}，姓名必须严格来自可用人物列表，禁止使用列表中不存在的名字！**
6. 标注"likely_choice": true/false；每日模式必须恰好一个选项为 true，表示最贴近人物愿景、核心矛盾与近期选择轨迹，不代表数值最优{daily_transition_requirement}

【输出格式】
仅返回有效的JSON格式：
{_option_output_example(language, daily_mode, overnight=overnight)}"""
    else:
        char_section_en = (
            f"\n\n[Character Background]\n{char_context_str}"
            if char_context_str
            else ""
        )
        recent_choices_section_en = (
            "\n\n[Recently Chosen Actions]\n"
            + "\n".join(f"- {choice}" for choice in recent_choice_texts)
            + "\nThe complete option set must not repeat these choices verbatim or semantically; propose new trade-offs for the current ending."
            if recent_choice_texts
            else ""
        )
        recent_transitions_section_en = (
            "\n\n[Recently Used Daily Transitions]\n"
            + "\n".join(f"- {text}" for text in recent_transition_texts)
            + "\nNo new transition may exactly match these after normalization."
            if recent_transition_texts
            else ""
        )
        daily_transition_requirement_en = (
            "\n8. Every option must include a hidden transition_text: one subtle sentence of at most 80 characters "
            "that carries the choice's emotional residue into the next day. Do not restate "
            "the option, show stats, predict unearned outcomes, or add new facts"
            if daily_mode
            else ""
        )
        action = "Give concrete actions the protagonist can take there and then."
        if overnight:
            action = next_day_actions(language)
            daily_transition_requirement_en = (
                "\n8. Give three short fields, at most 12 words each. In settled, state what the protagonist knows for certain. "
                "Use unconfirmed for an unverified assumption or pending reply that affects the choice. Leave it empty if none. "
                "In open, name what the protagonist may have to give up to protect something else. "
                "Check every action, including the recommendation. "
                "If it depends on a guess, make it conditional. Never report a guess as a fact. Distinguish proposals from agreements. "
                "If reversing an agreement, name the term to change."
            )
        option_length_requirement = resolve_option_length_requirement("en")
        return f"""You are an options generator for a life simulation game. Based on the following story description, generate exactly 3 options for the user to choose from.

{earlier}[Story Description]
{story_description}

[Available People]
{people_list}{char_section_en}{recent_choices_section_en}{recent_transitions_section_en}{direction}

[Requirements]
1. Read the final paragraphs to identify the decision. {action}
2. Respect the protagonist's identity, era and personality. Avoid vague phrases like "Think about it".
3. Each option should be {option_length_requirement}; any option over 16 words must be rewritten
4. Each option clearly lists effects on [energy, mood, knowledge]
5. Options should present real trade-offs - no option should be clearly superior
6. Relationship effects should be specified as "relationships": {{"name": +/-value}}, name must come from Available People List
7. Mark "likely_choice": true/false. In daily mode exactly one option must be true: the path most aligned with the character's life vision, core conflict, and recent choices, not the statistically optimal option{daily_transition_requirement_en}

[Output Format]
Return ONLY valid JSON:
{_option_output_example(language, daily_mode, overnight=overnight)}"""


def get_story_only_prompt(
    player_state: Dict[str, Any],
    language: str = "zh",
    current_phase: str = "early_career",
    character_settings: Optional[Dict[str, Any]] = None,
    opening_story: Optional[str] = None,
    last_event_description: Optional[str] = None,
    four_week_summary: Optional[str] = None,
    yearly_summary: Optional[str] = None,
    game_date_info: Optional[Dict[str, Any]] = None,
    pending_storylines: Optional[list] = None,
    established_facts: Optional[list] = None,
    last_event_concluded: bool = True,
    last_round_full_story: str = "",
    activated_foreshadowing: Optional[Dict[str, Any]] = None,
    character_habits: Optional[list] = None,
    world_model: Optional[Any] = None,
    vector_context: str = "",  # ★ 向量检索上下文
    overused_phrases: str = "",  # ★ 动态禁用短语列表
    style_constraints: str = "",  # ★ 风格引擎约束
    arc_hint: str = "",  # ★ 人物弧光约束
    conflict_directive: str = "",  # ★ 冲突升级指令
    world_event_context: str = "",  # ★ 世界呼吸背景事件
    fate_echo_hint: str = "",  # ★ 宿命回响提示
    preference_hint: str = "",  # ★ 偏好适配提示
    foreshadowing_technique_hint: str = "",  # ★ 伏笔技法提示
    chapter_opening: str = "",  # ★ 章节开头约束
    chapter_ending: str = "",  # ★ 章节结尾约束
    three_act_hint: str = "",  # ★ 三幕结构提示
    pacing_intervention: str = "",  # ★ 节奏干预指令
    quality_level: str = "expert",  # ★ 叙事质量级别
    player_name: Optional[str] = None,  # ★ 主角名称
) -> str:
    """
    Generate prompt for story-only generation (no JSON, pure narrative).
    This produces longer, more detailed stories since there's no JSON format constraint.

    Args:
        player_state: Current player state dictionary
        language: Language code ('en' or 'zh')
        current_phase: Current life phase description
        character_settings: Character background settings
        opening_story: The opening story text for narrative continuity
        last_event_description: The last event description for continuity
        four_week_summary: Recent 4-week summary for context
        yearly_summary: Yearly summary (randomly included) for context

    Returns:
        Formatted prompt string for pure story generation
    """

    age = player_state.get("age", 22)
    week = player_state.get("week", 0) + 1  # ★ week 从0开始，显示时+1，与前端一致
    energy = player_state.get("energy", 70)
    mood = player_state.get("mood", 60)
    knowledge = player_state.get("knowledge", 50)
    # ★ 章节号计算（week 已是显示值+1，此处用原始值计算章节号）
    raw_week = player_state.get("week", 0)
    current_round = player_state.get("current_round", 0)
    rounds_per_week = player_state.get("rounds_per_week", 3)
    total_chapter = raw_week * rounds_per_week + current_round + 1
    timeline = player_state.get("timeline")
    daily_mode = isinstance(timeline, dict) and timeline.get("version") == 2
    chapter_constraint = (
        ""
        if daily_mode
        else _build_zh_chapter_constraint(
            total_chapter,
            raw_week,
            current_round,
            character_settings,
        )
    )
    protagonist_name = _resolve_protagonist_name(
        player_state, character_settings, player_name
    )
    relationships = _prompt_relationships(player_state, character_settings, protagonist_name)
    protagonist_gender = _extract_gender_text(character_settings)

    rel_str = (
        "、".join([f"{name}({affinity})" for name, affinity in relationships.items()])
        if relationships
        else "无"
    )

    # Build character context (simplified for story-only prompt)
    available_people = _collect_available_people(character_settings)
    character_context = ""

    if character_settings:
        char_parts = []

        if "era" in character_settings:
            era = character_settings["era"]
            char_parts.append(
                f"""时代背景：{era.get('year', '未知')}年，{era.get('era_description', '')}"""
            )

        if "age" in character_settings:
            age_info = character_settings["age"]
            char_parts.append(f"""起始年龄：{age_info.get('age', '未知')}岁""")

        if "gender" in character_settings:
            char_parts.append(f"""性别：{protagonist_gender or '未知'}""")

        if "world" in character_settings:
            world = character_settings["world"]
            char_parts.append(f"""世界设定：{world.get('world_description', '')}""")

        if "family" in character_settings:
            family = character_settings["family"]
            char_parts.append(f"""家庭背景：{family.get('family_description', '')}""")

        if available_people:
            people_str = _format_people_names(available_people, "zh")
            char_parts.append(f"""关键人物：{people_str}""")

        if traits_desc := trait_summary(character_settings.get("traits")):
            char_parts.append(f"个人特点：{traits_desc}")

        character_context = "\n".join(char_parts)

    # Build protagonist identity instruction
    name_instruction = _build_protagonist_identity_instruction(
        protagonist_name,
        protagonist_gender,
        language,
    )

    # Build story context
    story_context = ""
    if opening_story and (week <= 1 or not last_event_description):
        story_context = f"""\n【开场故事】
{opening_story}

请基于以上开场故事，续写后续情节。"""
    elif last_event_description and daily_mode:
        label = "【前情】" if language == "zh" else "[Previous scene]"
        story_context = f"\n{label}\n{last_event_description}"
    elif last_event_description:
        story_context = f"""\n【上周故事】
{last_event_description}

请基于上周的故事，续写本周（第{week}周）的新故事。"""

    # Build summary context
    summary_context = ""
    if four_week_summary:
        summary_context += f"""\n【近期总结（4周）】
{four_week_summary}"""
    if yearly_summary:
        summary_context += f"""\n【年度回顾】
{yearly_summary}"""

    # Build available people constraint string
    available_people_str = _build_available_people_constraint(available_people, "zh")
    required_cast_context = build_required_cast_constraints(
        character_settings or {}, language
    )
    modern_world_boundary = build_realistic_modern_world_boundary(
        character_settings, language
    )

    # A daily save's timeline and current age supersede legacy weekly date hints.
    time_context = "" if daily_mode else _build_time_context(game_date_info, language)
    if daily_mode:
        current_status = build_current_story_facts(player_state, language)
    elif language == "zh":
        current_status = f"年龄：{age}岁 | 第{week}周"
    else:
        current_status = f"Age: {age} | Week {week}"

    # Build pending storylines context
    storylines_context = _build_pending_storylines_context(pending_storylines, language)

    # Build established facts context
    facts_context = _build_established_facts_context(established_facts, language)

    # Build world model constraints
    world_model_context = _build_world_model_constraints(
        world_model, language, established_facts
    )

    # Build continuation mandate (if previous event not concluded)
    continuation_mandate = _build_continuation_mandate(
        last_event_concluded, last_round_full_story, language
    )

    # Build foreshadowing echo context (if a seed was activated)
    foreshadowing_context = _build_foreshadowing_context(
        activated_foreshadowing, language
    )

    # Build character habits context
    habits_context = _build_character_habits_context(character_habits, language)

    # ★ 向量检索上下文（如果有）
    vector_context_section = vector_context + "\n" if vector_context else ""

    # ★ 构建红线约束摘要（开头+结尾强化）
    critical_summary = _build_critical_summary(
        protagonist_name=protagonist_name,
        pending_storylines=pending_storylines,
        established_facts=established_facts,
        world_model=world_model,
        language=language,
    )

    # ★ 构建叙事引擎增强约束块
    narrative_enhancements_zh = ""
    narrative_enhancements_en = ""
    _enhancement_parts_zh = []
    _enhancement_parts_en = []
    # ★ 节奏干预指令（最高优先级，MUST 级别）
    if pacing_intervention:
        _enhancement_parts_zh.append(f"\n[MUST] 【节奏干预】{pacing_intervention}")
        _enhancement_parts_en.append(
            f"\n[MUST] [Pacing Intervention] {pacing_intervention}"
        )
    if style_constraints:
        _enhancement_parts_zh.append(f"\n【风格约束】\n{style_constraints}")
        _enhancement_parts_en.append(f"\n[Style Constraints]\n{style_constraints}")
    if arc_hint:
        _enhancement_parts_zh.append(f"\n{arc_hint}")
        _enhancement_parts_en.append(f"\n{arc_hint}")
    if conflict_directive:
        _enhancement_parts_zh.append(f"\n【冲突指令】{conflict_directive}")
        _enhancement_parts_en.append(f"\n[Conflict Directive] {conflict_directive}")
    if world_event_context:
        _enhancement_parts_zh.append(f"\n【世界背景事件】\n{world_event_context}")
        _enhancement_parts_en.append(
            f"\n[World Background Events]\n{world_event_context}"
        )
    if fate_echo_hint:
        _enhancement_parts_zh.append(f"\n【宿命回响】{fate_echo_hint}")
        _enhancement_parts_en.append(f"\n[Fate Echo] {fate_echo_hint}")
    if preference_hint:
        _enhancement_parts_zh.append(f"\n[SHOULD] 【偏好适配】{preference_hint}")
        _enhancement_parts_en.append(f"\n[SHOULD] [Preference Hint] {preference_hint}")
    if foreshadowing_technique_hint:
        _enhancement_parts_zh.append(f"\n【伏笔技法】{foreshadowing_technique_hint}")
        _enhancement_parts_en.append(
            f"\n[Foreshadowing Technique] {foreshadowing_technique_hint}"
        )
    # ★ 章节结构约束（中观层）
    if three_act_hint:
        _enhancement_parts_zh.append(f"\n[SHOULD] 【三幕结构】{three_act_hint}")
        _enhancement_parts_en.append(
            f"\n[SHOULD] [Three-Act Structure] {three_act_hint}"
        )
    if chapter_opening:
        _enhancement_parts_zh.append(f"\n[SHOULD] 【章节开头约束】{chapter_opening}")
        _enhancement_parts_en.append(f"\n[SHOULD] [Chapter Opening] {chapter_opening}")
    if chapter_ending:
        _enhancement_parts_zh.append(f"\n[SHOULD] 【章节结尾约束】{chapter_ending}")
        _enhancement_parts_en.append(f"\n[SHOULD] [Chapter Ending] {chapter_ending}")
    if _enhancement_parts_zh:
        narrative_enhancements_zh = "\n".join(_enhancement_parts_zh)
    if _enhancement_parts_en:
        narrative_enhancements_en = "\n".join(_enhancement_parts_en)

    # ★ 构建公共叙事约束（根据质量级别）
    common_constraints = _build_common_story_constraints(
        language, quality_level, perspective=perspective_of(player_state)
    )
    if not daily_mode and player_state.get("prior_narrative"):
        common_constraints += "\n" + backstory(player_state["prior_narrative"], 1, language)
    length_requirement = resolve_prompt_length_requirement(
        NarrativeKind.ROUND, quality_level, language, daily=daily_mode, daily_state=player_state
    )
    pacing_guard = _build_round_pacing_guard(language)

    if language == "zh":
        # === 开头：红线约束摘要 ===
        critical_open = f"\n{critical_summary}\n" if critical_summary else ""
        # === 结尾：红线约束摘要重复 ===
        critical_close = f"\n{critical_summary}\n" if critical_summary else ""

        period = "描述今天发生的事情，日期由界面统一展示，正文不加标题" if daily_mode else "描述这一周发生的事情"
        prompt = f"""你是一位才华横溢的小说家。请根据以下角色设定和玩家状态，写一段生动的故事（{period}）。
{critical_open}
{story_context}{summary_context}
{chapter_constraint}

【角色设定】
{character_context if character_context else "标准现代青年"}{name_instruction}{available_people_str}
{required_cast_context}{modern_world_boundary}{time_context}

【玩家当前状态】
{current_status}
精力：{energy}/100 | 情绪：{mood}/100 | 学识：{knowledge}/100
关系：{rel_str}

[MUST] 强制约束（违反即重新生成）：{storylines_context}{facts_context}{world_model_context}{continuation_mandate}
{pacing_guard}

[SHOULD] 建议约束：{foreshadowing_context}{habits_context}
{narrative_enhancements_zh}
[REF] 参考信息：
{vector_context_section}

{common_constraints}

【写作要求】
1. **{length_requirement}**，包含3-5轮对话交流，对话用""包裹
2. 包含环境描写、表情动作、内心独白等细节，事件必须严格符合角色设定
3. 故事中出现的人物必须来自可用人物列表，标点禁止中英混用
4. **场景连贯性**：检查上一轮结束地点，禁止无故跳跃场景。开头前3句明确当前地点
5. **只返回故事文本**，不要JSON、选项列表或其他标记
6. **反重复红线**：禁止套路开头/万能道具/重复登场方式/回收氛围。结构和冲突类型必须变化
{overused_phrases}
{critical_close}
现在请开始写故事："""
    else:
        # === EN: 开头/结尾红线约束摘要 ===
        critical_open_en = f"\n{critical_summary}\n" if critical_summary else ""
        critical_close_en = f"\n{critical_summary}\n" if critical_summary else ""

        period = (
            "describe today without a date or chapter heading"
            if daily_mode else "describe what happens this week"
        )
        prompt = f"""You are a talented novelist. Based on the following character settings and player state, write a vivid story ({period}).
{critical_open_en}
{story_context}{summary_context}

[Character Settings]
{character_context if character_context else "Standard modern young adult"}{name_instruction}{available_people_str}
{required_cast_context}{time_context}

[Current Player State]
{current_status}
Energy: {energy}/100 | Mood: {mood}/100 | Knowledge: {knowledge}/100
Relationships: {rel_str}

[MUST] Mandatory constraints (violation = regeneration):{storylines_context}{facts_context}{world_model_context}{continuation_mandate}
{pacing_guard}

[SHOULD] Advisory constraints:{foreshadowing_context}{habits_context}
{narrative_enhancements_en}
[REF] Reference information:
{vector_context_section}

{common_constraints}

[Writing Requirements]
1. **{length_requirement}**, include 3-5 dialogue exchanges using quotation marks
2. Include environment descriptions, expressions, actions, inner thoughts; must match character settings
3. Characters must come from available people list
4. **Scene continuity**: Check previous round ending location. No unexplained scene jumps. First 3 sentences must establish location
5. **Return ONLY story text**, no JSON, no option lists
6. **Anti-repetition red lines**: No cliché openings/recycled props/repeated entrances/recycled atmosphere. Vary structure and conflict types

{critical_close_en}
Now begin writing the story:"""

    return prompt


def build_scene_cast_reminder(
    available: list[str], required: list[str], language: str
) -> str:
    """Use the exact names checked on every draft, including revised drafts."""
    if not available and not required:
        return ""
    zh = language == "zh"
    lines = []
    if required:
        names = ("、" if zh else ", ").join(required)
        lines.append(
            f"[MUST] 正文中必须逐个登场的人物为{names}。每人至少一次用原名写出具体行动或对话。"
            "可用符合时代的通话或书信，不能只在选项里出现。"
            if zh
            else f"[MUST] Each of these people must appear by exact name in the prose: {names}. "
            "Give each an action or dialogue, including an era-appropriate call or letter if apart."
        )
    if zh:
        lines.append(
            "检查全文和对白。只用名单原名，勿用姓氏拼接师傅、叔、哥等称呼。"
            "原名出现后可单用代词或不带姓的称谓。不得把不同人物合并。"
        )
    if not lines:
        return ""
    return "\n\n" + "\n".join(lines) + ("\n只输出完整故事。" if zh else "\nReturn only the full story.")


def get_relationship_event_context(events: list, era: str, language: str) -> str:
    """
    生成关系事件上下文供AI使用

    Args:
        events: 触发的关系事件列表
        era: 时代背景
        language: 语言

    Returns:
        关系事件上下文字符串
    """
    if not events:
        return ""

    if language == "zh":
        lines = ["\n【本轮触发的重要关系事件 - 必须自然融入故事】"]
        for event in events:
            lines.append(f"- **{event['character_name']}**: {event['era_name']}")
            lines.append(f"  {event['description']}")
        lines.append("")
        lines.append(
            "请将以上关系事件自然地融入本轮故事中，使其感觉是故事发展的自然结果。"
        )
        lines.append("事件表达方式应符合时代背景，避免突兀。")
    else:
        lines = ["\n[IMPORTANT RELATIONSHIP EVENT - MUST INTEGRATE INTO STORY]"]
        for event in events:
            lines.append(f"- **{event['character_name']}**: {event['era_name']}")
            lines.append(f"  {event['description']}")
        lines.append("")
        lines.append(
            "Naturally integrate the above relationship events into this round's story."
        )
        lines.append("Events should feel like natural story developments, not forced.")

    return "\n".join(lines)


def get_round_event_prompt(
    player_state: Dict[str, Any],
    language: str,
    round_number: int,
    round_context: str,
    character_settings: Optional[Dict[str, Any]] = None,
    relationship_events: Optional[list] = None,
    historical_weekly_summary: Optional[str] = None,
    historical_yearly_summary: Optional[str] = None,
    game_date_info: Optional[Dict[str, Any]] = None,
    pending_storylines: Optional[list] = None,
    established_facts: Optional[list] = None,
    last_event_concluded: bool = True,
    last_round_full_story: str = "",
    activated_foreshadowing: Optional[Dict[str, Any]] = None,
    character_habits: Optional[list] = None,
    world_model: Optional[Any] = None,
    new_character: Optional[Dict[str, Any]] = None,
    vector_context: str = "",  # ★ 向量检索上下文
    overused_phrases: str = "",  # ★ 动态禁用短语列表
    style_constraints: str = "",  # ★ 风格引擎约束
    arc_hint: str = "",  # ★ 人物弧光约束
    conflict_directive: str = "",  # ★ 冲突升级指令
    world_event_context: str = "",  # ★ 世界呼吸背景事件
    fate_echo_hint: str = "",  # ★ 宿命回响提示
    preference_hint: str = "",  # ★ 偏好适配提示
    foreshadowing_technique_hint: str = "",  # ★ 伏笔技法提示
    chapter_opening: str = "",  # ★ 章节开头约束
    chapter_ending: str = "",  # ★ 章节结尾约束
    three_act_hint: str = "",  # ★ 三幕结构提示
    pacing_intervention: str = "",  # ★ 节奏干预指令
    quality_level: str = "expert",  # ★ 叙事质量级别
    player_name: Optional[str] = None,  # ★ 主角名称
    daily_instructions: str = "",
    listening_references: str = "",
) -> str:
    """
    Generate prompt for a single round's story within a week.

    Args:
        player_state: Current player state dictionary
        language: Language code ('zh' or 'en')
        round_number: Round number within week (0=周一, 1=周中, 2=周末)
        round_context: Previous rounds' summaries and choices
        character_settings: Character background settings
        relationship_events: 触发的关系事件列表
        historical_weekly_summary: 随机选中的历史周总结
        historical_yearly_summary: 随机选中的历史年度总结

    Returns:
        Formatted prompt string for story generation
    """
    age = player_state.get("age", 22)
    week = player_state.get("week", 0) + 1  # ★ week 从0开始，显示时+1，与前端一致
    energy = player_state.get("energy", 70)
    mood = player_state.get("mood", 60)
    knowledge = player_state.get("knowledge", 50)
    # ★ 章节号计算（与 get_story_only_prompt 一致）
    raw_week = player_state.get("week", 0)
    current_round = player_state.get("current_round", 0)
    rounds_per_week = player_state.get("rounds_per_week", 3)
    total_chapter = raw_week * rounds_per_week + current_round + 1
    timeline = player_state.get("timeline")
    daily_mode = isinstance(timeline, dict) and timeline.get("version") == 2
    length_requirement = resolve_prompt_length_requirement(
        NarrativeKind.ROUND, quality_level, language, daily=daily_mode,
        first_day=daily_mode and timeline.get("day_index") == 0, daily_state=player_state,
    )
    chapter_constraint = (
        ""
        if daily_mode
        else _build_zh_chapter_constraint(
            total_chapter,
            raw_week,
            current_round,
            character_settings,
        )
    )
    protagonist_name = _resolve_protagonist_name(
        player_state, character_settings, player_name
    )
    relationships = _prompt_relationships(player_state, character_settings, protagonist_name)
    protagonist_gender = _extract_gender_text(character_settings)

    rel_str = (
        "、".join([f"{name}({affinity})" for name, affinity in relationships.items()])
        if relationships
        else "无"
    )

    # Build character context
    available_people = _collect_available_people(character_settings)
    character_context = ""
    available_people_str = ""
    required_cast_context = build_required_cast_constraints(
        character_settings or {}, language
    )
    modern_world_boundary = build_realistic_modern_world_boundary(
        character_settings, language
    )

    if character_settings:
        char_parts = []

        if "era" in character_settings:
            era = character_settings["era"]
            char_parts.append(
                f"""时代背景：{era.get('year', '')}年，{era.get('era_description', '')}"""
            )

        if "age" in character_settings:
            age_info = character_settings["age"]
            char_parts.append(f"""起始年龄：{age_info.get('age', age)}岁""")

        if "gender" in character_settings:
            char_parts.append(f"""性别：{protagonist_gender or '未知'}""")

        if "world" in character_settings:
            world = character_settings["world"]
            char_parts.append(f"""世界设定：{world.get('world_description', '')}""")

        if "family" in character_settings:
            family = character_settings["family"]
            char_parts.append(f"""家庭背景：{family.get('family_description', '')}""")

        if traits_desc := trait_summary(character_settings.get("traits")):
            char_parts.append(f"个人特质：{traits_desc}")

        # 生成可用人物列表字符串（包含所有人物）
        # 如果有新人物，特别标注其首次登场
        if available_people:
            people_list = _format_people_names(available_people, "zh")

            # 如果有新人物，在人物列表中特别标注
            new_char_name = new_character.get("name", "") if new_character else ""
            if new_char_name:
                # 特别标注新人物
                available_people_str = f"""\n**可用人物列表（仅限使用）**：{people_list}

注意：**{new_char_name}** 是本轮**首次登场**的新人物，请确保写一个自然的「相遇/相识」场景！
禁止创造不在上述列表中的人物名字！如需新人物请用「陌生人」「路人」等通用称谓。"""
            else:
                available_people_str = f"""\n**可用人物列表（仅限使用）**：{people_list}
禁止创造不在上述列表中的人物名字！如需新人物请用「陌生人」「路人」等通用称谓。"""

        if char_parts:
            character_context = "\n".join(char_parts)

    # Build protagonist identity instruction
    name_instruction = _build_protagonist_identity_instruction(
        protagonist_name,
        protagonist_gender,
        language,
    )

    round_name = _round_name(round_number, "zh")
    round_name_en = _round_name(round_number, "en")
    prompt_intro_zh = (
        "你是一位才华横溢的小说家。请为当前日期写一段生动的故事。"
        if daily_mode
        else f"你是一位才华横溢的小说家。请为第{week}周的{round_name}写一段生动的故事。"
    )
    if daily_mode and daily_chapter_length(player_state, language) == "listen":
        prompt_intro_zh = "请为当前日期写出适合朗读的完整一章。"
    state_time_zh = (
        "日期由界面统一展示，正文不使用周数、轮次或章节标题"
        if daily_mode
        else f"第{week}周 - {round_name}"
    )
    prompt_close_zh = (
        "现在请开始写今天的故事："
        if daily_mode
        else f"现在请开始写{round_name}的故事："
    )
    prompt_intro_en = (
        "You are a talented novelist. Write a vivid story for the current date."
        if daily_mode
        else f"You are a talented novelist. Write a vivid story for {round_name_en} of Week {week}."
    )
    state_time_en = (
        "The interface displays the date; prose uses no week, round, or chapter heading"
        if daily_mode
        else f"Week {week} - {round_name_en}"
    )
    prompt_close_en = (
        "Now write today's story:"
        if daily_mode
        else f"Now write the {round_name_en} story:"
    )

    # ★ 构建公共叙事约束（根据质量级别）
    follow_through = daily_mode and writing_choice_outcome(player_state)
    common_constraints = _build_common_story_constraints(
        language, quality_level, follow_through=follow_through, perspective=perspective_of(player_state)
    )
    if not daily_mode and player_state.get("prior_narrative"):
        common_constraints += "\n" + backstory(player_state["prior_narrative"], 1, language)
    pacing_guard = _build_round_pacing_guard(language)
    direction = ""
    if follow_through and listening_references:
        direction = listening_references
    elif daily_mode:
        direction = scene_direction(
            player_state, character_settings or {}, protagonist_name or "",
            available_people, pending_storylines, language,
            history_context=(round_context or "") + "\n" + daily_instructions,
        )
    daily_direction = daily_mode and get_feature("daily_choice_payoff") and bool(
        (player_state.get("timeline") or {}).get("day_index")
    )
    if daily_direction:
        # Inactivity is not a calendar deadline. The direction already
        # carries a live question. Dated events have their own source.
        pending_storylines = []
    if follow_through:
        pacing_guard = (
            "[MUST] 今天只推进一件主事。相连的场面可以写到行动有了结果，用结果引出一个新抉择。"
            "不替玩家作决定，不提前写到明天。安静的场面也要让读者看出事情和昨天有何不同。"
            if language == "zh" else
            "[MUST] Follow one event through its consequences in connected scenes today, even in a quiet chapter. "
            "Leave one new decision to the player. Do not write tomorrow's events."
        )
    timing_zh = (
        "久未推进不代表约期已到。未到期只写今天的影响，不提前履约。"
        if daily_direction else "过期剧情线：必须推进至少一条 overdue 剧情线（如有）"
    )
    timing_en = (
        "A long silence does not mean it is due. Respect the original date. Do not fulfil future commitments early."
        if daily_direction else "Overdue storylines: Must advance at least one overdue storyline (if any)"
    )
    variation_zh = "让同一矛盾产生新变化。" if daily_mode else "结构和冲突类型必须变化"
    variation_en = "Develop existing tensions in fresh ways." if daily_mode else "Vary structure and conflict types"

    if language == "zh":
        # Build previous rounds context
        context_section = ""
        if round_context:
            context_section = f"""\n
【本周前几轮经历】
{round_context}

请基于上述经历继续发展故事，保持连贯性。"""

        if follow_through and round_context:
            # Put the actual chronological text after the fallible scene
            # suggestions, next to the selected action. Render it only once.
            direction += (
                "\n\n【按日期回看已接受的正文与选择】\n" + round_context
                + "\n【回看结束】后文的实际变化优先。旧约从当时算，再次提及不会重新起算。"
            )
            context_section = ""

        # ★ 构建叙事引擎增强约束块（round）
        round_enhancements_zh = ""
        _re_parts_zh = []
        # ★ 节奏干预指令（最高优先级，MUST 级别）
        if pacing_intervention:
            _re_parts_zh.append(f"\n[MUST] 【节奏干预】{pacing_intervention}")
        if style_constraints:
            _re_parts_zh.append(f"\n【风格约束】\n{style_constraints}")
        if arc_hint:
            _re_parts_zh.append(f"\n{arc_hint}")
        if conflict_directive:
            _re_parts_zh.append(f"\n【冲突指令】{conflict_directive}")
        if world_event_context:
            _re_parts_zh.append(f"\n【世界背景事件】\n{world_event_context}")
        if fate_echo_hint:
            _re_parts_zh.append(f"\n【宿命回响】{fate_echo_hint}")
        if preference_hint:
            _re_parts_zh.append(f"\n[SHOULD] 【偏好适配】{preference_hint}")
        if foreshadowing_technique_hint:
            _re_parts_zh.append(f"\n【伏笔技法】{foreshadowing_technique_hint}")
        # ★ 章节结构约束（中观层）
        if three_act_hint:
            _re_parts_zh.append(f"\n[SHOULD] 【三幕结构】{three_act_hint}")
        if chapter_opening:
            _re_parts_zh.append(f"\n[SHOULD] 【章节开头约束】{chapter_opening}")
        if chapter_ending:
            _re_parts_zh.append(f"\n[SHOULD] 【章节结尾约束】{chapter_ending}")
        if _re_parts_zh:
            round_enhancements_zh = "\n".join(_re_parts_zh)

        # Build relationship events context
        rel_events_context = ""
        if relationship_events:
            era = (
                character_settings.get("era", {}).get("era_description", "")
                if character_settings
                else ""
            )
            rel_events_context = get_relationship_event_context(
                relationship_events, era, language
            )

        # Build historical memory context (as flashback/reminiscence)
        memory_context = ""
        if historical_weekly_summary or historical_yearly_summary:
            memory_parts = ["\n【历史回忆 - 可自然地融入故事作为回忆片段】"]
            if historical_yearly_summary:
                memory_parts.append(f"「往年回忆」{historical_yearly_summary}")
            if historical_weekly_summary:
                memory_parts.append(f"「近期回忆」{historical_weekly_summary}")
            memory_parts.append(
                "提示：当人物回忆过去或谈论往事时，可以自然引用以上内容。"
            )
            memory_context = "\n".join(memory_parts)

        # Build time and storyline contexts
        time_context = _build_time_context(game_date_info, language)
        storylines_context = _build_pending_storylines_context(
            pending_storylines, language
        )
        facts_context = _build_established_facts_context(established_facts, language)

        # Build world model constraints
        world_model_context = _build_world_model_constraints(
            world_model, language, established_facts
        )

        # Build continuation mandate (if previous event not concluded)
        continuation_mandate = _build_continuation_mandate(
            last_event_concluded, last_round_full_story, language
        )

        # Build foreshadowing echo context
        foreshadowing_context = _build_foreshadowing_context(
            activated_foreshadowing, language
        )

        # Build character habits context
        habits_context = _build_character_habits_context(character_habits, language)

        # Build new character introduction context
        new_char_context = _build_new_character_intro_context(new_character, language)

        # ★ 向量检索上下文
        vector_context_section = ""
        if vector_context:
            vector_context_section = f"""
[REF] 📚 相关历史片段（回忆参考）
{vector_context}
使用提示：可作为角色回忆、对话引用或背景参考。自然融入，不要重复叙述。
"""

        # ★ 构建红线约束摘要
        critical_summary_zh = _build_critical_summary(
            protagonist_name=protagonist_name,
            pending_storylines=pending_storylines,
            established_facts=established_facts,
            world_model=world_model,
            language=language,
        )
        critical_open_zh = f"\n{critical_summary_zh}\n" if critical_summary_zh else ""
        critical_close_zh = f"\n{critical_summary_zh}\n" if critical_summary_zh else ""

        prompt = f"""{prompt_intro_zh}

{chapter_constraint}
{critical_open_zh}

【角色设定】
{character_context if character_context else "标准现代青年"}{name_instruction}{available_people_str}
{required_cast_context}{modern_world_boundary}{time_context}

【当前状态】
年龄：{age}岁 | {state_time_zh}
精力：{energy}/100 | 情绪：{mood}/100 | 学识：{knowledge}/100
关系：{rel_str}{context_section}{rel_events_context}{memory_context}

[MUST] 强制约束（违反即重新生成）：{world_model_context}{storylines_context}{facts_context}{continuation_mandate}{new_char_context}
{pacing_guard}

[MUST] 写作前红线检查（违反即重新生成）：
1. 人物位置：检查世界模型约束中角色位置，禁止无故跳跃。场景转换必须交代移动过程
2. 承诺约束：检查未兑现的承诺，不得遗忘或违反
3. {timing_zh}

[SHOULD] 建议约束：{foreshadowing_context}{habits_context}
{round_enhancements_zh}
[REF] 参考信息：
{vector_context_section}

{common_constraints}

【写作要求】
1. **{length_requirement}**，包含自然、必要的对话交流，对话用""包裹
2. 包含环境描写、表情动作、内心独白等细节，事件必须符合角色设定
3. 人物必须来自可用人物列表，标点禁止中英混用
4. **场景连贯性**：开头前3句明确当前地点，禁止无故跳跃场景
5. **只返回故事文本**，不要JSON、选项列表
6. **反重复红线**：禁止套路开头/万能道具/重复登场方式/回收氛围。{variation_zh}
{overused_phrases}
{direction}
{critical_close_zh}
{prompt_close_zh}"""
    else:
        context_section = ""
        if round_context:
            context_section = f"""\n
[Previous Rounds This Week]
{round_context}

Continue the story based on the above, maintaining continuity."""

        # ★ 构建叙事引擎增强约束块（round EN）
        round_enhancements_en = ""
        _re_parts_en = []
        # ★ 节奏干预指令（最高优先级，MUST 级别）
        if pacing_intervention:
            _re_parts_en.append(f"\n[MUST] [Pacing Intervention] {pacing_intervention}")
        if style_constraints:
            _re_parts_en.append(f"\n[Style Constraints]\n{style_constraints}")
        if arc_hint:
            _re_parts_en.append(f"\n{arc_hint}")
        if conflict_directive:
            _re_parts_en.append(f"\n[Conflict Directive] {conflict_directive}")
        if world_event_context:
            _re_parts_en.append(f"\n[World Background Events]\n{world_event_context}")
        if fate_echo_hint:
            _re_parts_en.append(f"\n[Fate Echo] {fate_echo_hint}")
        if preference_hint:
            _re_parts_en.append(f"\n[SHOULD] [Preference Hint] {preference_hint}")
        if foreshadowing_technique_hint:
            _re_parts_en.append(
                f"\n[Foreshadowing Technique] {foreshadowing_technique_hint}"
            )
        # ★ 章节结构约束（中观层）
        if three_act_hint:
            _re_parts_en.append(f"\n[SHOULD] [Three-Act Structure] {three_act_hint}")
        if chapter_opening:
            _re_parts_en.append(f"\n[SHOULD] [Chapter Opening] {chapter_opening}")
        if chapter_ending:
            _re_parts_en.append(f"\n[SHOULD] [Chapter Ending] {chapter_ending}")
        if _re_parts_en:
            round_enhancements_en = "\n".join(_re_parts_en)

        # Build relationship events context
        rel_events_context = ""
        if relationship_events:
            era = (
                character_settings.get("era", {}).get("era_description", "")
                if character_settings
                else ""
            )
            rel_events_context = get_relationship_event_context(
                relationship_events, era, language
            )

        # Build historical memory context (as flashback/reminiscence)
        memory_context = ""
        if historical_weekly_summary or historical_yearly_summary:
            memory_parts = [
                "\n[Historical Memory - Can be naturally woven into the story as flashbacks]"
            ]
            if historical_yearly_summary:
                memory_parts.append(f"[Past Year Memory] {historical_yearly_summary}")
            if historical_weekly_summary:
                memory_parts.append(f"[Recent Memory] {historical_weekly_summary}")
            memory_parts.append(
                "Hint: When characters recall the past or discuss old times, you can naturally reference the above content."
            )
            memory_context = "\n".join(memory_parts)

        # Build time and storyline contexts
        time_context = _build_time_context(game_date_info, language)
        storylines_context = _build_pending_storylines_context(
            pending_storylines, language
        )
        facts_context = _build_established_facts_context(established_facts, language)

        # Build world model constraints
        world_model_context_en = _build_world_model_constraints(
            world_model, language, established_facts
        )

        # Build continuation mandate (if previous event not concluded)
        continuation_mandate_en = _build_continuation_mandate(
            last_event_concluded, last_round_full_story, language
        )

        # Build foreshadowing echo context
        foreshadowing_context_en = _build_foreshadowing_context(
            activated_foreshadowing, language
        )

        # Build character habits context
        habits_context_en = _build_character_habits_context(character_habits, language)

        # Build new character introduction context
        new_char_context_en = _build_new_character_intro_context(
            new_character, language
        )

        # ★ 向量检索上下文
        vector_context_section_en = ""
        if vector_context:
            vector_context_section_en = f"""
[REF] Relevant Historical Fragments (Reference)
{vector_context}
Usage tip: Use as character memories, dialogue references, or background context. Weave naturally, don't repeat.
"""

        # ★ 构建红线约束摘要
        critical_summary_en = _build_critical_summary(
            protagonist_name=protagonist_name,
            pending_storylines=pending_storylines,
            established_facts=established_facts,
            world_model=world_model,
            language=language,
        )
        critical_open_en = f"\n{critical_summary_en}\n" if critical_summary_en else ""
        critical_close_en = f"\n{critical_summary_en}\n" if critical_summary_en else ""

        prompt = f"""{prompt_intro_en}
{critical_open_en}

[Character Settings]
{character_context if character_context else "Standard modern young adult"}{name_instruction}{available_people_str}
{required_cast_context}{time_context}

[Current State]
Age: {age} | {state_time_en}
Energy: {energy}/100 | Mood: {mood}/100 | Knowledge: {knowledge}/100
Relationships: {rel_str}{context_section}{rel_events_context}{memory_context}

[MUST] Mandatory constraints (violation = regeneration):{world_model_context_en}{storylines_context}{facts_context}{continuation_mandate_en}{new_char_context_en}
{pacing_guard}

[MUST] Pre-writing red line checks (violation = regeneration):
1. Character location: Check world model constraints for each character's position. No unexplained teleportation. Scene changes must describe travel
2. Commitment constraint: Check unfulfilled commitments. Must not forget or contradict them
3. {timing_en}

[SHOULD] Advisory constraints:{foreshadowing_context_en}{habits_context_en}
{round_enhancements_en}
[REF] Reference information:
{vector_context_section_en}

{common_constraints}

[Writing Requirements]
1. **{length_requirement}**, include natural, necessary dialogue using quotation marks
2. Include environment descriptions, expressions, actions, inner thoughts; must match character settings
3. Characters must come from available people list
4. **Scene continuity**: First 3 sentences must establish location. No unexplained scene jumps
5. **Return ONLY story text**, no JSON, no options
6. **Anti-repetition red lines**: No cliché openings/recycled props/repeated entrances/recycled atmosphere. {variation_en}

{direction}
{critical_close_en}
{prompt_close_en}"""

    return prompt
