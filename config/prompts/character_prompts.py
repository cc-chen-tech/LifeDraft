"""
Character creation and profile prompts.

Contains:
- get_character_setting_prompt: Character setting generation
- get_relationship_person_prompt: Single relationship person generation
- get_relationships_summary_prompt: Relationships summary generation
- get_initial_attributes_prompt: Initial character attributes
- get_opening_story_prompt: Opening story generation
- get_character_profile_synthesis_prompt: Behavioral profile synthesis
"""

from typing import Any, Dict, List, Optional

from config.prompts._helpers import build_realistic_modern_world_boundary
from src.ai.budgets import NarrativeKind, resolve_prompt_length_requirement
from src.ai.prompt_sanitizer import sanitize_life_vision, sanitize_player_name, trait_fields
from src.game.daily_timeline import build_daily_timeline
from src.game.story_origin import canonical_story_settings


def _coerce_month(value: Any) -> int:
    try:
        month = int(value)
    except (TypeError, ValueError):
        return 1
    if 1 <= month <= 12:
        return month
    return 1


def _season_for_month(month: int) -> str:
    if 3 <= month <= 5:
        return "春"
    if 6 <= month <= 8:
        return "夏"
    if 9 <= month <= 11:
        return "秋"
    return "冬"


def _opening_time_anchor(era: Dict[str, Any], language: str, start_date: str = "") -> str:
    if start_date:
        if language == "zh":
            return f"开场发生在{start_date}，与游戏第一天同日。日期和天气应符合当地时节。"
        return (
            f"The opening takes place on {start_date}, the first day of play. "
            "Keep dates and weather consistent with the local season."
        )
    year = era.get("year")
    if not year:
        return (
            "遵循故事设定的年代和当地时节，不自行指定年份。"
            if language == "zh"
            else "Respect the stated period and local season without inventing a year."
        )
    month = _coerce_month(era.get("start_month") or era.get("month"))
    season = _season_for_month(month)
    if language == "zh":
        conflict_seasons = "、".join(f"{s}季" for s in ("春", "夏", "秋", "冬") if s != season)
        return (
            f"{year}年{month}月第1周（{season}季）。"
            f"开场故事和主游戏第1周必须从这个时间继续，天气、季节、日期不得冲突；"
            f"禁止写成{conflict_seasons}或其他月份。"
            + ("特别禁止写成夏季。" if season != "夏" else "")
        )

    season_en = {"春": "Spring", "夏": "Summer", "秋": "Autumn", "冬": "Winter"}[season]
    conflict_seasons_en = ", ".join(
        s for s in ("Spring", "Summer", "Autumn", "Winter") if s != season_en
    )
    return (
        f"Year {year}, Month {month}, Week 1 ({season_en}). "
        "The opening story and gameplay Week 1 must continue from this exact time; "
        f"weather, season, and date must not conflict. Do not write it as {conflict_seasons_en} "
        "or another month."
    )


def get_character_profile_synthesis_prompt(
    character_name: str,
    character_settings_traits: List[str],
    behavioral_evidence: List[str],
    existing_profile: Optional[Dict[str, Any]],
    language: str,
) -> str:
    """
    Build prompt for character behavioral profile synthesis.

    Called once per week per character, this prompt asks the AI to aggregate
    behavioral evidence (from stories) into a concise character profile that
    can be used as a constraint in future story generation.

    Args:
        character_name: Name of the character
        character_settings_traits: Original personality traits from character creation
        behavioral_evidence: List of behavioral observation strings from this week's stories
        existing_profile: Existing profile dict (None if first synthesis)
        language: Language code ('zh' or 'en')

    Returns:
        Synthesis prompt string
    """
    # 清洗角色名称输入，防止 prompt 注入
    sanitized_character_name = sanitize_player_name(character_name)
    traits_str = "、".join(character_settings_traits) if character_settings_traits else "未设定"

    evidence_str = (
        "\n".join(f"  - {e}" for e in behavioral_evidence)
        if behavioral_evidence
        else "（无新证据）"
    )

    existing_section = ""
    if existing_profile:
        if language == "zh":
            existing_section = f"""
【已有画像（需在此基础上更新）】
- 行为特征：{', '.join(existing_profile.get('behavioral_traits', []))}
- 说话风格：{existing_profile.get('speech_style', '未记录')}
- 决策倾向：{', '.join(existing_profile.get('decision_patterns', []))}
- 情绪特征：{', '.join(existing_profile.get('emotional_tendencies', []))}
- 行为红线：{', '.join(existing_profile.get('behavioral_boundaries', []))}
- 总结约束：{existing_profile.get('constraint_text', '')}
"""
        else:
            existing_section = f"""
[Existing Profile (update based on this)]
- Behavioral Traits: {', '.join(existing_profile.get('behavioral_traits', []))}
- Speech Style: {existing_profile.get('speech_style', 'Not recorded')}
- Decision Patterns: {', '.join(existing_profile.get('decision_patterns', []))}
- Emotional Tendencies: {', '.join(existing_profile.get('emotional_tendencies', []))}
- Behavioral Boundaries: {', '.join(existing_profile.get('behavioral_boundaries', []))}
- Summary Constraint: {existing_profile.get('constraint_text', '')}
"""

    if language == "zh":
        return f"""请为角色「{sanitized_character_name}」合成/更新行为画像。

【初始性格设定】{traits_str}

【本周行为证据】
{evidence_str}
{existing_section}
【你的任务】
综合初始设定和实际行为表现，生成这个角色的行为画像。画像应反映角色在故事中**实际展现**的行为模式，而非仅仅复述初始设定。

**关键原则**：
1. 行为画像应从具体行为中归纳，不是简单重复性格词
2. behavioral_boundaries（行为红线）是最重要的字段 — 定义这个角色"绝对不会做什么"
3. constraint_text 必须是一段完整的、可直接注入AI提示词的约束描述
4. 允许角色有适度成长和变化，但核心性格基调应保持稳定
5. 如果已有画像，在其基础上微调，不要每次重写

【输出格式 - JSON】
{{
  "behavioral_traits": ["3-5个行为特征标签，如'冲突回避型'、'善于共情'"],
  "speech_style": "说话风格描述，如'温和但坚定，偶尔用比喻'",
  "decision_patterns": ["2-4个决策倾向，如'优先考虑他人感受'、'风险厌恶型'"],
  "emotional_tendencies": ["2-3个情绪特征，如'表面平静但内心波动大'"],
  "behavioral_boundaries": ["2-4个行为红线，如'绝不在公开场合发怒'、'不会主动伤害弱者'"],
  "constraint_text": "一段50-100字的综合约束描述，告诉未来的故事生成AI这个角色应该如何表现。例如：'{sanitized_character_name}是一个表面温和但内心坚定的人，面对冲突时倾向于先退让再迂回解决。他说话柔和但逻辑清晰，绝不会在众人面前大声争吵或做出冲动决定。'"
}}

- 只返回JSON，不要其他文本"""
    else:
        return f"""Synthesize/update a behavioral profile for character "{sanitized_character_name}".

[Initial Personality Traits] {traits_str}

[This Week's Behavioral Evidence]
{evidence_str}
{existing_section}
[Your Task]
Combine initial settings and actual behavioral evidence to generate this character's behavioral profile. The profile should reflect patterns **actually demonstrated** in stories, not just restate initial traits.

**Key Principles**:
1. Profiles should be induced from concrete behaviors, not simple trait repetition
2. behavioral_boundaries is the most important field — defines what this character would "NEVER do"
3. constraint_text must be a complete, directly injectable prompt constraint
4. Allow moderate character growth, but core personality tone should be stable
5. If existing profile exists, fine-tune it, don't rewrite from scratch

[Output Format - JSON]
{{
  "behavioral_traits": ["3-5 behavioral trait labels"],
  "speech_style": "description of speaking style",
  "decision_patterns": ["2-4 decision tendencies"],
  "emotional_tendencies": ["2-3 emotional characteristics"],
  "behavioral_boundaries": ["2-4 absolute behavioral boundaries, things character would NEVER do"],
  "constraint_text": "A 50-100 word comprehensive constraint description telling future story AI how this character should behave."
}}

- Return ONLY JSON, no other text"""


# ==================== Character Setting Prompts ====================


def get_story_origin_prompt(
    player_name: str,
    life_vision: str,
    previous_settings: Dict[str, Any],
    language: str = "zh",
    feedback: Optional[str] = None,
) -> str:
    """Build one atomic prompt for the playable date, age, and time context."""
    import json as _json

    safe_name = sanitize_player_name(player_name)
    safe_vision = sanitize_life_vision(life_vision)
    previous_origin = previous_settings.get("story_origin", {})
    feedback_text = feedback.strip() if feedback else ""
    if language == "zh":
        return f"""请为角色生成一张完整的“故事起点”设定。

玩家姓名：{safe_name}
人生愿景：{safe_vision}
上一版故事起点：
{_json.dumps(previous_origin, ensure_ascii=False, indent=2)}
修改反馈：{feedback_text or "无（首次生成）"}

硬性规则：
1. start_date 必须是合法的公历 ISO 日期 YYYY-MM-DD，年份范围 1-9999。
2. starting_age 必须是 0-120 的整数。
3. 人生愿景或修改反馈中出现的明确日期、年份、年龄、国家、地区、行业和职业都是硬约束。
4. 五个字段必须互相一致；不得让描述停留在上一版年代。
5. 这是一个不可拆分的候选，不要输出 birth_year，也不要输出解释或 Markdown。
6. world_context 只描述故事起点所处的时代环境，详细世界制度稍后另行生成。

返回 JSON：
{{
  "start_date": "2026-08-13",
  "starting_age": 28,
  "era_description": "时代背景的简短描述",
  "life_stage_description": "开局年龄阶段的简短描述",
  "world_context": "与日期和人生愿景一致的时代环境"
}}
"""

    return f"""Generate one complete story-origin setting for the character.

Player name: {safe_name}
Life vision: {safe_vision}
Previous story origin:
{_json.dumps(previous_origin, ensure_ascii=False, indent=2)}
Revision feedback: {feedback_text or "None (initial generation)"}

Mandatory rules:
1. start_date is a valid proleptic Gregorian ISO date YYYY-MM-DD, year 1-9999.
2. starting_age is an integer from 0 through 120.
3. Explicit dates, years, ages, locations, industries, and professions in the
   life vision or feedback are hard constraints.
4. Every field describes the same point in time; do not retain the prior era.
5. Return one indivisible JSON candidate with no birth_year, explanation, or Markdown.

Return JSON with start_date, starting_age, era_description,
life_stage_description, and world_context.
"""


def get_character_setting_prompt(
    setting_type: str,
    player_name: str,
    life_vision: str,
    previous_settings: Dict[str, Any],
    language: str = "zh",
    feedback: Optional[str] = None,
) -> str:
    """Build prompt for generating a specific character setting.

    Args:
        setting_type: One of 'era', 'age', 'gender', 'world', 'family',
                      'relationships', or 'traits'.
        player_name: Player's chosen name.
        life_vision: Player's life vision text.
        previous_settings: Already-generated settings dict.
        language: 'zh' or 'en'.
        feedback: Optional user feedback for regeneration.

    Returns:
        The assembled prompt string.
    """
    import json as _json

    previous_settings = canonical_story_settings(previous_settings)

    # 清洗用户输入，防止 prompt 注入
    sanitized_player_name = sanitize_player_name(player_name)
    sanitized_life_vision = sanitize_life_vision(life_vision)

    if language == "zh":
        base_context = f"""
玩家姓名：{sanitized_player_name}
人生愿景：{sanitized_life_vision}

已生成的设定：
{_json.dumps(previous_settings, ensure_ascii=False, indent=2)}
"""
        prompts = {
            "era": f"""{base_context}
{'【用户明确要求：' + feedback + '，必须严格按照用户要求生成时代背景】' if feedback else '请生成一个时代背景设定（公元年份）。考虑玩家的人生愿景和姓名的文化背景，选择一个合适的时代。'}
{'注意：用户反馈优先于人生愿景，必须遵循用户的具体要求。' if feedback else ''}
硬性规则：
- 如果人生愿景中明确出现年份、年代、国家/地区、行业或职业（例如“2020年代中国互联网”“产品经理”“AI协作工具”），这些信息是硬约束，时代背景必须直接匹配，不得改写成古代、奇幻或无关时代。
- 如果人生愿景明确是现代/当代职业线，year 必须是现代公元年份，era_description 和 world_context 必须体现该行业与职业环境。
返回JSON格式：
{{
    "year": <具体的公元年份数字>,
    "era_description": "时代背景的简短描述（50-100字）",
    "world_context": "世界大环境的描述（50-100字）"
}}
""",
            "age": f"""{base_context}
请生成玩家的起始年龄。考虑时代背景和人生愿景，选择一个合适的年龄。

**重要**：必须根据已生成的时代年份计算出生年份！
- 例如：如果时代是1990年，年龄是25岁，那么出生年份必须是1965年
- 出生年份 = 时代年份 - 年龄

返回JSON格式：
{{
    "age": <具体年龄数字>,
    "birth_year": <根据时代年份计算出的出生年份>,
    "age_description": "这个年龄段的特征描述（30-50字）"
}}
""",
            "gender": f"""{base_context}
请生成玩家的性别设定。
返回JSON格式：
{{
    "gender": "<男/女/其他>",
    "gender_description": "性别相关的社会背景描述（30-50字）"
}}
""",
            "world": f"""{base_context}
用日常细节简短写出开局时的世界。四个字段各写不同信息，总共不超过200字。优先写人物看得见的变化，避免堆砌数字和规则。

事实边界（硬性规则）：
- 不得虚构或臆造现实中存在的法规、认证名称、官方备案/审批流程、统计数据或固定办理周期，并把它们写成已核实事实。
- 如果为了故事需要加入示例性的合规规则、认证、百分比或周期，必须在对应字段开头明确写“故事设定假设，不代表现实法规或统计：”。
- 生成内容不构成现实法律、合规或经济建议。不要复制这句说明或在字段末尾附加免责声明。
返回JSON格式：
{{
    "world_description": "身处什么地方，有什么眼前压力（50-80字）",
    "technology_level": "主角能用的工具或交通（一句，40字内）",
    "social_system": "影响日常生活的一条惯例（一句，40字内）",
    "economy": "谋生或开销的现实压力（一句，40字内）"
}}
""",
            "family": f"""{base_context}
请生成家庭情况设定。只写开局之前的家庭成员、经济状况和家庭关系，不提前编排开局后的事件。

**重要**：家庭成员必须包含具体姓名，不要用"父母"、"爸爸"这样的模糊称呼。
**姓名规则**：如果玩家姓名以"测试"、"示例"、"玩家"、"主角"、"用户"等占位词开头，不要把这些词当作姓氏生成父母姓名；例如"测试小可"的父母绝不能叫"测试卫国"或"测试秀兰"。

返回JSON格式：
{{
    "family_description": "家庭情况的详细描述（100-150字）",
    "family_members": [
        {{"name": "父亲全名", "role": "父亲", "relationship": "与主角的关系描述"}},
        {{"name": "母亲全名", "role": "母亲", "relationship": "与主角的关系描述"}}
    ],
    "family_economy": "家庭经济状况",
    "family_relationships": "家庭成员关系描述"
}}
""",
            "relationships": f"""{base_context}
注意：关系设定现在采用逐个生成人物的方式，此提示词已不再使用。
请使用 generate_single_relationship_person() 方法逐个生成人物。
""",
            "traits": f"""{base_context}
请生成开局时的个人特点，不编排未来剧情。包括性格、能力、兴趣、优缺点等。
返回JSON格式：
{{
    "traits_description": "个人特点的详细描述（100-150字）",
    "personality": "性格特点",
    "abilities": "能力特长",
    "interests": "兴趣爱好",
    "strengths": "优点",
    "weaknesses": "缺点"
}}
""",
        }
    else:
        base_context = f"""
Player Name: {sanitized_player_name}
Life Vision: {sanitized_life_vision}

Generated Settings:
{_json.dumps(previous_settings, indent=2)}
"""
        prompts = {
            "era": f"""{base_context}
Generate an era setting (year AD). Consider the player's life vision and choose an appropriate era.
Return JSON format:
{{
    "year": <specific year as a number>,
    "era_description": "Brief description of the era (50-100 words)",
    "world_context": "Description of the world context (50-100 words)"
}}
""",
            "age": f"""{base_context}
Generate the player's starting age. Consider the era and life vision.

**IMPORTANT**: You MUST calculate the birth year based on the generated era year!
- Example: If era is 1990 and age is 25, then birth_year MUST be 1965
- birth_year = era_year - age

Return JSON format:
{{
    "age": <specific age number>,
    "birth_year": <calculated birth year based on era>,
    "age_description": "Description of this age stage (30-50 words)"
}}
""",
            "gender": f"""{base_context}
Generate the player's gender setting.
Return JSON format:
{{
    "gender": "<Male/Female/Other>",
    "gender_description": "Social context related to gender (30-50 words)"
}}
""",
            "world": f"""{base_context}
Describe the world at the start. Use concrete everyday details. Keep the four fields distinct and under 120 words in total. Do not copy these instructions into the fields.

Factual boundary (mandatory):
- Do not invent real-world laws, certification names, official filing or approval procedures, statistics, or fixed processing times and present them as verified facts.
- Any illustrative compliance rule, certification, percentage, or timeline created for the story must begin with "Fictional story assumption, not real legal or statistical guidance: ".
- The generated setting is not real legal, compliance, or economic advice.
Return JSON format:
{{
    "world_description": "Setting and an immediate pressure (35-50 words)",
    "technology_level": "Technology level description",
    "social_system": "Social system description",
    "economy": "Economy description"
}}
""",
            "family": f"""{base_context}
Generate family setting. Include family members, economic status, relationships, etc.
Return JSON format:
{{
    "family_description": "Detailed family description (100-150 words)",
    "family_members": ["Member1", "Member2"],
    "family_economy": "Family economic status",
    "family_relationships": "Family relationship description"
}}
""",
            "relationships": f"""{base_context}
Note: Relationships are now generated one person at a time. This prompt is no longer used.
Please use generate_single_relationship_person() method to generate people one by one.
""",
            "traits": f"""{base_context}
Generate personal traits. Include personality, abilities, interests, strengths, weaknesses.
Return JSON format:
{{
    "traits_description": "Detailed traits description (100-150 words)",
    "personality": "Personality traits",
    "abilities": "Abilities and talents",
    "interests": "Interests and hobbies",
    "strengths": "Strengths",
    "weaknesses": "Weaknesses"
}}
""",
        }

    prompt = prompts.get(setting_type, "")

    if feedback:
        if language == "zh":
            prompt += f"\n\n用户反馈：{feedback}\n请根据反馈重新生成，确保满足用户的要求。"
        else:
            prompt += f"\n\nUser Feedback: {feedback}\nPlease regenerate based on the feedback to meet user requirements."

    return prompt


# ==================== Character Creation Prompts ====================


def get_relationship_person_prompt(
    player_name: str,
    life_vision: str,
    previous_settings: Dict[str, Any],
    existing_people: list,
    person_index: int,
    total_needed: int,
    language: str = "zh",
    feedback: Optional[str] = None,
) -> str:
    """Generate prompt for creating a single relationship person."""
    import json as _json

    # 清洗用户输入，防止 prompt 注入
    sanitized_player_name = sanitize_player_name(player_name)
    sanitized_life_vision = sanitize_life_vision(life_vision)

    base_context = f"""
玩家姓名：{sanitized_player_name}
人生愿景：{sanitized_life_vision}

已生成的设定：
{_json.dumps(previous_settings, ensure_ascii=False, indent=2)}

已生成的关系人物（{len(existing_people)}/{total_needed}）：
{_json.dumps(existing_people, ensure_ascii=False, indent=2) if existing_people else "暂无"}
"""

    if language == "zh":
        prompt = f"""{base_context}
请生成第{person_index + 1}个关系人物（共需要{total_needed}个）。

**CRITICAL REQUIREMENTS - 必须严格遵守：**
1. **绝对禁止**使用"有一些朋友"、"几个朋友"、"一些朋友"等泛泛描述
2. 必须根据玩家的性格特点、家庭背景、时代背景和人生愿景来生成
3. 必须与已生成的人物不同（避免重复角色和姓名）
4. 只写开局前已成立的身份、过往和当前态度。未相识的人只写身份与处境。不得安排开局后第几天相遇、约定、对话或结果，不替玩家做决定。
5. 按说话人的亲缘核对称呼。母亲的姐妹是姨妈，父亲的姐妹是姑妈。母亲姐妹的孩子称主角母亲为姨妈。

**⚠️ 人物命名规则 - 必须严格匹配时代背景：**
- 古代中国：使用古风名字，如"李青云"、"王婉儿"、"赵明轩"、"沈若兰"
- 现代中国：使用现代中文名字，如"张伟"、"李娜"、"王明"、"刘婷"
- 民国时期：使用民国风格名字，如"林徽音"、"陈独秀"、"宋美龄"
- 欧美西方：使用英文名字，如"John Smith"、"Emma Watson"、"Michael Brown"
- 日本：使用日文名字，如"田中一郎"、"佐藤美咲"、"山田太郎"
- 韩国：使用韩文名字，如"金智秀"、"朴俊浩"、"李秀贤"
- **绝对禁止**在古代背景使用现代名字，或在现代背景使用不符合地域文化的名字！

**角色类型建议**（根据已生成的人物选择不同的类型）：
- 如果还没有：大学室友/同学、导师/老师、同事/工作伙伴、青梅竹马、邻居、亲戚等
- 根据玩家的背景选择合适的角色类型

**返回JSON格式（完整角色属性）：**
{{
    "name": "具体姓名（必须严格匹配时代和地域文化，不能与已生成人物重复）",
    "role": "具体角色定位（如：大学室友、创业伙伴、青梅竹马、同事、邻居等）",
    "relationship_desc": "开局时的关系（40-70字）：已有联系、立场或分歧，保留尚未确定的可能性",
    "age": <具体年龄数字>,
    "gender": "<男/女>",
    "occupation": "<职业>",
    "personality_traits": ["<性格特点1>", "<性格特点2>", "<性格特点3>"],
    "temperament": "<sanguine/choleric/melancholic/phlegmatic/balanced>",
    "mood": <0-100之间的数值>,
    "mood_stability": <0-100之间的数值>,
    "social_status": "<student/ordinary/professional/leader/elite>",
    "influence": <0-100之间的数值>,
    "competence": <0-100之间的数值>,
    "specialty": ["<专长1>", "<专长2>"],
    "affinity": <0-100之间的数值>,
    "trust": <0-100之间的数值>,
    "respect": <0-100之间的数值>
}}

**气质类型说明：**
- sanguine(多血质)：热情活泼、善于交际、乐观开朗
- choleric(胆汁质)：直接果断、有领导力、急躁冲动
- melancholic(抑郁质)：深思熟虑、敏感细腻、完美主义
- phlegmatic(粘液质)：温和稳重、耐心包容、不急不躁
- balanced(均衡)：各方面比较平衡

现在请生成第{person_index + 1}个关系人物：
"""
    else:
        prompt = f"""{base_context}
Generate the {person_index + 1}th relationship person (need {total_needed} total).

**CRITICAL REQUIREMENTS:**
1. **ABSOLUTELY FORBIDDEN** to use vague descriptions like "some friends", "a few friends"
2. Must be based on player's personality, family background, era, and life vision
3. Must be different from already generated people (avoid duplicate roles and names)
4. Describe only pre-existing ties and attitudes at the start. Verify kinship from the speaker’s perspective. Do not schedule future meetings, choices, conversations or outcomes.

**⚠️ NAMING RULES - Names MUST match the era and cultural background:**
- Ancient China: Use classical Chinese names, e.g., "李青云", "王婉儿", "赵明轩"
- Modern China: Use modern Chinese names, e.g., "张伟", "李娜", "王明"
- Republican Era China: Use Republican-era style names, e.g., "林徽音", "陈独秀"
- Western/European: Use English names, e.g., "John Smith", "Emma Watson", "Michael Brown"
- Japan: Use Japanese names, e.g., "田中一郎", "佐藤美咲", "山田太郎"
- Korea: Use Korean names, e.g., "金智秀", "朴俊浩", "李秀贤"
- **ABSOLUTELY FORBIDDEN** to use modern names in ancient settings, or culturally mismatched names!

**Role Type Suggestions** (choose different types based on existing people):
- If not yet: college roommate/classmate, mentor/teacher, colleague/work partner, childhood friend, neighbor, relative, etc.
- Choose appropriate role type based on player's background

**Return JSON format (full character attributes):**
{{
    "name": "Specific name (MUST strictly match era and cultural background, cannot duplicate existing people)",
    "role": "Specific role (e.g., college roommate, business partner, childhood friend, colleague, neighbor, etc.)",
    "relationship_desc": "Detailed relationship description (50-100 words): how you met, relationship characteristics, impact on player, interaction style",
    "age": 25,
    "gender": "Male/Female",
    "occupation": "Occupation",
    "personality_traits": ["trait1", "trait2", "trait3"],
    "temperament": "sanguine/choleric/melancholic/phlegmatic/balanced",
    "mood": 60,
    "mood_stability": 70,
    "social_status": "student/ordinary/professional/leader/elite",
    "influence": 30,
    "competence": 50,
    "specialty": ["specialty1", "specialty2"],
    "affinity": 55,
    "trust": 50,
    "respect": 50
}}

**Temperament Types:**
- sanguine: Enthusiastic, sociable, optimistic
- choleric: Direct, decisive, leadership-oriented
- melancholic: Thoughtful, sensitive, perfectionist
- phlegmatic: Calm, patient, tolerant
- balanced: Well-rounded in all aspects

Now generate the {person_index + 1}th relationship person:
"""

    if feedback:
        if language == "zh":
            prompt += f"\n\n用户反馈：{feedback}\n请根据反馈重新生成这个人物的信息。"
        else:
            prompt += f"\n\nUser Feedback: {feedback}\nPlease regenerate this person's information based on the feedback."

    return prompt


def get_relationships_summary_prompt(
    player_name: str,
    life_vision: str,
    previous_settings: Dict[str, Any],
    key_people: list,
    language: str = "zh",
) -> str:
    """Generate prompt for creating a relationships summary."""
    import json as _json

    # 清洗用户输入，防止 prompt 注入
    sanitized_player_name = sanitize_player_name(player_name)
    sanitized_life_vision = sanitize_life_vision(life_vision)

    base_context = f"""
玩家姓名：{sanitized_player_name}
人生愿景：{sanitized_life_vision}

已生成的设定：
{_json.dumps(previous_settings, ensure_ascii=False, indent=2)}

已生成的所有关系人物：
{_json.dumps(key_people, ensure_ascii=False, indent=2)}
"""

    if language == "zh":
        return f"""{base_context}
请根据以上所有关系人物，生成一段详细的社会关系总结描述（100-150字）。

要求：
1. 写开局时的关系特点与分歧。不得预告第几天会发生什么，不能把尚未发生的相遇、帮忙或承诺写成既成事实。
2. 必须提到每个人物的姓名和角色
3. 称呼以说话人为准，核对父系与母系，不混用姑妈和姨妈
4. 绝对禁止使用"有一些朋友"、"几个朋友"等泛泛描述

返回JSON格式：
{{
    "relationships_description": "详细描述（100-150字）"
}}
"""
    else:
        return f"""{base_context}
Based on all the relationship people above, generate a detailed social relationships summary (100-150 words).

Requirements:
1. Describe only ties and tensions that already exist at the start. Do not schedule scenes or treat possible meetings, help and promises as past events.
2. Must mention each person's name and role
3. Must be vivid and story-like, absolutely cannot be vague
4. Absolutely forbidden to use vague descriptions like "some friends", "a few friends"

Return JSON format:
{{
    "relationships_description": "Detailed description (100-150 words)"
}}
"""


def get_initial_attributes_prompt(
    character_settings: Dict[str, Any],
    language: str = "zh",
) -> str:
    """Generate prompt for creating initial character attributes."""
    traits = trait_fields(character_settings.get("traits"))
    personality = traits.get("personality", "")
    abilities = traits.get("abilities", "")
    strengths = traits.get("strengths", "")
    weaknesses = traits.get("weaknesses", "")
    traits_description = traits.get("traits_description", "")

    family = character_settings.get("family", {})
    family_economy = family.get("family_economy", "")
    family_description = family.get("family_description", "")

    era = character_settings.get("era", {})
    era_description = era.get("era_description", "")
    world_context = era.get("world_context", "")

    age = character_settings.get("age", {}).get("age", 22)

    if language == "zh":
        return f"""根据以下角色特点，生成初始的核心属性数值：

角色特点：
- 年龄：{age}岁
- 性格：{personality}
- 能力：{abilities}
- 优点：{strengths}
- 缺点：{weaknesses}
- 特点描述：{traits_description}

家庭背景：
- 家庭经济：{family_economy}
- 家庭描述：{family_description}

时代背景：
- 时代描述：{era_description}
- 世界背景：{world_context}

请根据角色的性格、能力、家庭背景和时代背景，合理生成初始属性值：
- 精力（energy）：反映角色的体力和活力水平（0-100）
- 情绪（mood）：反映角色的心理状态和乐观程度（0-100）
- 学识（knowledge）：反映角色的知识水平和学习能力（0-100）

返回JSON格式：
{{
  "energy": 70,
  "mood": 60,
  "knowledge": 50
}}

要求：
1. 精力、情绪、学识范围：0-100
2. 性格外向/乐观 → mood较高
3. 能力强/有天赋 → knowledge较高
4. 体力好/年轻 → energy较高
5. 性格内向/悲观 → mood较低
6. 能力弱/缺乏经验 → knowledge较低
7. 体弱/年长 → energy较低
"""
    else:
        return f"""Based on the following character traits, generate initial core attribute values:

Character Traits:
- Age: {age} years old
- Personality: {personality}
- Abilities: {abilities}
- Strengths: {strengths}
- Weaknesses: {weaknesses}
- Traits Description: {traits_description}

Family Background:
- Family Economy: {family_economy}
- Family Description: {family_description}

Era Background:
- Era Description: {era_description}
- World Context: {world_context}

Please generate initial attribute values based on the character's personality, abilities, family background, and era:
- Energy: Reflects the character's physical strength and vitality (0-100)
- Mood: Reflects the character's psychological state and optimism (0-100)
- Knowledge: Reflects the character's knowledge level and learning ability (0-100)

Return JSON format:
{{
  "energy": 70,
  "mood": 60,
  "knowledge": 50
}}

Requirements:
1. Energy, mood, knowledge range: 0-100
2. Extroverted/optimistic personality → higher mood
3. Strong abilities/talented → higher knowledge
4. Good physical condition/young → higher energy
5. Introverted/pessimistic personality → lower mood
6. Weak abilities/lack of experience → lower knowledge
7. Weak physical condition/older → lower energy
"""


def get_opening_story_prompt(
    character_settings: Dict[str, Any],
    player_name: str,
    life_vision: str,
    formatted_family_members: str,
    language: str = "zh",
    length_requirement: Optional[str] = None,
) -> str:
    """Generate prompt for creating the opening story.

    Args:
        character_settings: All character settings.
        player_name: Player's name.
        life_vision: Player's life vision.
        formatted_family_members: Pre-formatted family members string.
        language: Language code.
    """
    # 清洗用户输入，防止 prompt 注入
    sanitized_player_name = sanitize_player_name(player_name)
    sanitized_life_vision = sanitize_life_vision(life_vision)

    # A canonical origin replaces compatibility copies of both age and era.
    # Profiles with just a legacy era still use their original month and week.
    character_settings = canonical_story_settings(character_settings)
    era = character_settings.get("era", {})
    start_date = character_settings.get("start_date")
    if start_date:
        start_date = build_daily_timeline(start_date=start_date, day_index=0)["current_date"]
        era = {**era, "year": int(start_date[:4])}
        # The world-boundary helper reads the entire profile. Give it the
        # same date authority as the visible opening anchor, on our copy.
        character_settings["era"] = era
    age_info = character_settings.get("age", {})
    gender = character_settings.get("gender", {})
    world = character_settings.get("world", {})
    family = character_settings.get("family", {})
    relationships = character_settings.get("relationships", {})
    traits = trait_fields(character_settings.get("traits"))
    key_people = relationships.get("key_people", []) if isinstance(relationships, dict) else []
    key_people_lines: List[str] = []
    if isinstance(key_people, list):
        for person in key_people:
            if not isinstance(person, dict):
                continue
            name = str(person.get("name", "")).strip()
            if not name:
                continue
            role = str(person.get("role", "")).strip()
            relationship_text = str(
                person.get("relationship")
                or person.get("relationship_desc")
                or person.get("relationship_description")
                or ""
            ).strip()
            detail = ("，" if language == "zh" else ", ").join(
                part for part in (role, relationship_text) if part
            )
            if detail:
                detail = f"（{detail}）" if language == "zh" else f" ({detail})"
            key_people_lines.append(f"- {name}{detail}")

    key_people_text = "\n".join(key_people_lines) if key_people_lines else ("无" if language == "zh" else "None")
    opening_time_anchor = _opening_time_anchor(era, language, start_date or "")
    era_heading = str(era.get("era_description") or "")
    if era.get("year"):
        year = str(era["year"])
        era_heading = (era_heading + " " + (year + "年" if language == "zh" else "Year " + year)).strip()
    modern_world_boundary = build_realistic_modern_world_boundary(character_settings, language)

    if language == "zh":
        localized_length = length_requirement or resolve_prompt_length_requirement(
            NarrativeKind.OPENING, "expert", language
        )
        return f"""写一个开场场景。{localized_length}

【主角身份硬约束 - 违反即失败】
主角姓名必须是：{sanitized_player_name}
主角性别必须是：{gender.get('gender', '')}
禁止给主角改名，或用名人、模板人物、新角色替换主角。

【人生愿景硬约束】
人生愿景：{sanitized_life_vision}
保留愿景指定的职业、时代和核心矛盾，让主角的行动直接回应这个愿望。不得改写为无关主线。
{modern_world_boundary}

【时代背景】
{era_heading}
{era.get('world_context', '')}

【开场时间硬约束】
{opening_time_anchor}

【基本信息】
年龄：{age_info.get('age', '')}岁

【世界设定】
{world.get('world_description', '')}
社会制度：{world.get('social_system', '')}
科技水平：{world.get('technology_level', '')}

【家庭背景】
{family.get('family_description', '')}
家庭成员：{formatted_family_members}
经济状况：{family.get('family_economy', '')}

【社会关系】
{relationships.get('relationships_description', '')}
关键人物：
{key_people_text}

【人物使用硬约束】
需要配角时，必须优先使用上述家庭成员和关键人物。新增人物必须服务于愿景并符合时代。

【个人特点】
{traits.get('traits_description', '')}
性格：{traits.get('personality', '')}
优点：{traits.get('strengths', '')}
缺点：{traits.get('weaknesses', '')}

从眼前的一个关键动作写起，用环境细节和主角的反应表现其性格。设定只作背景，无需逐项介绍。
旁白用第三人称，愿景中的“我”指主角。对白、书信和独白保留说话人的口吻，用成对引号标明。
在这个场景内写完当前动作，用完整的句子收束。只返回故事文本，不要JSON或其他标记。
"""
    else:
        localized_length = length_requirement or resolve_prompt_length_requirement(
            NarrativeKind.OPENING, "expert", language
        )
        return f"""Write one opening scene. {localized_length}

[Protagonist Identity - Hard Constraint]
The protagonist's exact name must be: {sanitized_player_name}
The protagonist's gender must be: {gender.get('gender', '')}
Never rename the protagonist or replace them with a famous figure, template or invented character.

[Life Vision]
{sanitized_life_vision}
Keep the stated occupation, era and central conflict. Make the protagonist act on this goal without substituting an unrelated plot.
{modern_world_boundary}

【Era】
{era_heading}
{era.get('world_context', '')}

[Opening Time Hard Constraint]
{opening_time_anchor}

【Basic Info】
Age: {age_info.get('age', '')}

【World Setting】
{world.get('world_description', '')}
Social System: {world.get('social_system', '')}
Tech Level: {world.get('technology_level', '')}

【Family】
{family.get('family_description', '')}
Members: {formatted_family_members}
Economy: {family.get('family_economy', '')}

【Relationships】
{relationships.get('relationships_description', '')}
Key People:
{key_people_text}

[Character Usage Hard Constraint]
For supporting roles, prioritize the listed family and key people. New characters must serve the stated goal and fit the era.

【Traits】
{traits.get('traits_description', '')}
Personality: {traits.get('personality', '')}
Strengths: {traits.get('strengths', '')}
Weaknesses: {traits.get('weaknesses', '')}

Start with a pivotal action. Show personality through a reaction and a detail of the setting. Use the profile as background without listing it.
Use third-person narration even when the vision says “I”. Preserve the speaker's voice in dialogue, letters and thoughts inside paired quotation marks.
Stay in one scene. Finish the action and the last sentence. Return only the story text, no JSON or markup.
"""
