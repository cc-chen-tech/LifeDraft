"""Summary generation prompts."""

import json
from typing import Any, Dict, Optional

from config.prompts._helpers import _build_time_context
from config.prompts.world_prompts import _LOCATION_RULES_EN, _LOCATION_RULES_ZH
from src.ai.budgets import format_information_budget_requirement
from src.utils.financial_narrative import sanitize_authoritative_fact_records


def _build_weekly_summary_time_guard(
    game_date_info: Optional[Dict[str, Any]], language: str
) -> str:
    if not game_date_info:
        return ""

    total_week = game_date_info.get("total_week")
    date_string = game_date_info.get("date_string", "")
    date_string_en = game_date_info.get("date_string_en", "")

    if language == "zh":
        next_week = total_week + 1 if isinstance(total_week, int) else "下一"
        current_label = f"第{total_week}周" if isinstance(total_week, int) else "当前周"
        return f"""
【周总结时间边界】
- 本总结只覆盖{date_string or current_label}这一周的周一、周中、周末三个回合。
- 不得把下一周写进本周总结，不得把本周周末写成“周日（第{next_week}周）”。
- 禁止写成“周日（第2周）”这类把日期推进到下一周的表达。"""

    next_week_en = total_week + 1 if isinstance(total_week, int) else "next"
    current_label_en = f"Week {total_week}" if isinstance(total_week, int) else "the current week"
    return f"""
[Weekly Summary Time Boundary]
- This summary covers only {date_string_en or current_label_en}: Monday, midweek, and weekend.
- Do not include next week in this week's summary, and do not label this week's weekend as Sunday of Week {next_week_en}."""


def get_ending_prompt(
    final_state: Dict[str, Any], decision_history: list, language: str = "en"
) -> str:
    """Generate prompt for ending narrative."""

    if language == "zh":
        return f"""根据以下游戏结果，生成一段人生总结（200-300字）：

最终状态：{final_state}
关键决策：{decision_history[-10:] if len(decision_history) > 10 else decision_history}

总结应该回顾这段人生旅程，突出关键转折点和最终成就。"""
    else:
        return f"""Generate a life summary (200-300 words) based on the following game results:

Final State: {final_state}
Key Decisions: {decision_history[-10:] if len(decision_history) > 10 else decision_history}

The summary should review this life journey, highlighting key turning points and final achievements."""


def _period_evidence_instruction(language: str) -> str:
    return (
        "首句优先交代有记录的时间、人物和实际结果。区分选择意向、引述与已发生事实，"
        "保留建议的出处和当事人的拒绝或最终决定。没有依据不要推断。"
        if language == "zh" else
        "Open with a recorded event, who was involved, when it happened and its outcome. "
        "Distinguish intentions and quotes from facts. Preserve the speaker and any refusal "
        "or final decision. Do not invent outcomes."
    )


def four_week_material(
    stories: list, decisions: list, language: str, game_date_info: Dict[str, Any],
) -> tuple[str, list[str]]:
    end_date = game_date_info.get("current_date", "")
    label = "玩家选择" if language == "zh" else "Player choice"
    days = []
    for i, story in enumerate(stories):
        decision = decisions[i] if i < len(decisions) else {}
        if decision.get("_summary_only"):
            story = ("旧摘要：" if language == "zh" else "Prior summary: ") + story
        days.append(
            f"[{decision.get('story_date') or ''}] {story}\n"
            f"{label}: {decision.get('choice', '')}"
            + (f"\n{decision['transition_text']}" if decision.get("transition_text") else "")
        )
    request = (
        f"请总结截至{end_date}的28天，交代时间、主要经历、关键选择和影响。仅返回总结。"
        if language == "zh"
        else f"Summarize the 28 days ending {end_date}. "
        "Include dates, key events, decisions and their effects. Return only the summary."
    )
    return f"{request}\n{_period_evidence_instruction(language)}", days


def get_four_week_summary_prompt(
    stories: list,
    decisions: list,
    character_settings: Optional[Dict[str, Any]] = None,
    language: str = "zh",
    game_date_info: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Generate prompt for 4-week summary.

    Args:
        stories: List of story descriptions from the past 4 weeks
        decisions: List of decisions made in the past 4 weeks
        character_settings: Character background settings
        language: Language code
        game_date_info: Game-internal date info for time context

    Returns:
        Formatted prompt string
    """
    if game_date_info and game_date_info.get("timeline_version") == 2:
        request, days = four_week_material(stories, decisions, language, game_date_info)
        return request + "\n\n" + "\n\n".join(days)

    stories_text = "\n\n".join([f"第{i+1}周：{s}" for i, s in enumerate(stories)])
    decisions_text = "\n".join(
        [f"- {d.get('choice', '')}（{d.get('event', '')}）" for d in decisions]
    )

    time_context = _build_time_context(game_date_info, language)

    if language == "zh":
        return f"""请基于以下4周的故事和决策，生成一个简洁的总结：{time_context}

{_period_evidence_instruction(language)}
【过去4周的故事】
{stories_text}

【做出的决策】
{decisions_text}

请总结这段时间的主要经历、重要决策和其影响。总结中需包含时间信息。仅返回总结文字，不要其他内容。"""
    else:
        return f"""Generate a concise summary based on the following 4 weeks of stories and decisions:{time_context}

{_period_evidence_instruction(language)}
[Stories from the past 4 weeks]
{stories_text}

[Decisions made]
{decisions_text}

Summarize the main experiences, important decisions, and their impacts during this period. Include time context in the summary. Return only the summary text."""


def yearly_material(
    four_week_summaries: list, language: str, game_date_info: Dict[str, Any],
) -> tuple[str, list[str]]:
    end_date = game_date_info.get("current_date", "")
    request = (
        f"请回顾截至{end_date}的365天，交代时间范围、关键转折、成就和成长。仅返回年度回顾。"
        if language == "zh"
        else f"Review the 365 days ending {end_date}. "
        "Include the time span, turning points, achievements and growth. Return only the review."
    )
    label = "天数" if language == "zh" else "Days"
    periods = [
        f"[{label} {item['start_day'] + 1}–{item['end_day'] + 1}] {item['summary']}"
        for item in four_week_summaries
    ]
    return request, periods


def get_yearly_summary_prompt(
    four_week_summaries: list,
    character_settings: Optional[Dict[str, Any]] = None,
    start_week: int = 0,
    end_week: int = 47,
    language: str = "zh",
    game_date_info: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Generate prompt for 48-week (yearly) summary.

    Args:
        four_week_summaries: List of 4-week summaries (up to 12)
        character_settings: Character background settings
        start_week: Starting week number
        end_week: Ending week number
        language: Language code
        game_date_info: Game-internal date info for time context

    Returns:
        Formatted prompt string
    """
    if game_date_info and game_date_info.get("timeline_version") == 2:
        request, periods = yearly_material(four_week_summaries, language, game_date_info)
        return request + "\n\n" + "\n\n".join(periods)

    summaries_text = "\n\n".join(
        [
            f"第{i+1}个月：{s.get('summary', s) if isinstance(s, dict) else s}"
            for i, s in enumerate(four_week_summaries)
        ]
    )

    time_context = _build_time_context(game_date_info, language)

    if language == "zh":
        return f"""请基于以下12个月（48周）的总结，生成一个年度回顾：{time_context}

【每月总结】
{summaries_text}

请总结这一年的主要成就、重要转折点、人物成长和变化。突出最具影响力的事件和决策。总结中需包含时间范围信息。仅返回总结文字，不要其他内容。"""
    else:
        return f"""Generate a yearly review based on the following 12 months (48 weeks) of summaries:{time_context}

[Monthly Summaries]
{summaries_text}

Summarize this year's main achievements, important turning points, character growth and changes. Highlight the most impactful events and decisions. Include time range info in the summary. Return only the summary text."""


def get_story_compression_prompt(
    story: str,
    choice: str,
    language: str,
    pending_storylines: Optional[list] = None,
    established_facts: Optional[list] = None,
    character_habits: Optional[list] = None,
) -> str:
    """
    Generate prompt to compress a story into a 200-character summary,
    evaluate storyline status, judge if event is concluded, extract/update world facts,
    and track character habit changes.

    Args:
        story: The full story text (1500-2000 chars)
        choice: The player's choice text
        language: Language code ('zh' or 'en')
        pending_storylines: Current list of pending storylines for evaluation
        established_facts: Current established world facts for consistency tracking
        character_habits: Current character habits for tracking changes

    Returns:
        Prompt for story compression with storyline, event conclusion, fact and habit evaluation
    """
    # Build pending storylines context for AI evaluation
    pending_context = ""
    if pending_storylines:
        if language == "zh":
            lines = ["\n【当前未完结的剧情线】"]
            for sl in pending_storylines:
                lines.append(
                    f"- [{sl.get('importance', 'medium')}] {sl.get('description', '')}"
                )
            pending_context = "\n".join(lines)
        else:
            lines = ["\n[Current Pending Storylines]"]
            for sl in pending_storylines:
                lines.append(
                    f"- [{sl.get('importance', 'medium')}] {sl.get('description', '')}"
                )
            pending_context = "\n".join(lines)

    # Build established facts context
    facts_context = ""
    safe_established_facts = sanitize_authoritative_fact_records(established_facts)
    if safe_established_facts:
        if language == "zh":
            lines = ["\n【当前已建立的世界事实】"]
            for f in safe_established_facts:
                cat = {"location": "地点", "role": "角色", "situation": "事务"}.get(
                    f.get("category", ""), "事实"
                )
                lines.append(f"- 【{cat}】{f.get('subject', '')}：{f.get('fact', '')}")
            facts_context = "\n".join(lines)
        else:
            lines = ["\n[Current Established Facts]"]
            for f in safe_established_facts:
                cat = {
                    "location": "Location",
                    "role": "Role",
                    "situation": "Situation",
                }.get(f.get("category", ""), "Fact")
                lines.append(f"- [{cat}] {f.get('subject', '')}: {f.get('fact', '')}")
            facts_context = "\n".join(lines)

    # Build character habits context
    habits_context = ""
    if character_habits:
        if language == "zh":
            lines = ["\n【当前已记录的人物习惯】"]
            for h in character_habits:
                lines.append(
                    f"- {h.get('character', '')}：{h.get('habit', '')}（{h.get('category', '')}，{h.get('strength', 'moderate')}）"
                )
            habits_context = "\n".join(lines)
        else:
            lines = ["\n[Current Character Habits]"]
            for h in character_habits:
                lines.append(
                    f"- {h.get('character', '')}: {h.get('habit', '')} ({h.get('category', '')}, {h.get('strength', 'moderate')})"
                )
            habits_context = "\n".join(lines)

    if language == "zh":
        return f"""{format_information_budget_requirement("week", language)}请压缩以下故事，判断事件是否已完结，评估剧情线状态，并提取伏笔种子。

故事原文：
{story}

玩家的选择："{choice}"{pending_context}{facts_context}{habits_context}

【输出要求 - 必须返回JSON格式】
{{
  "summary": "压缩后的摘要，第三人称视角，保留核心人物、关键事件、人物决定和重要对话内容",
  "event_concluded": true,
  "storyline_updates": [
    {{
      "action": "new",
      "description": "本轮产生的新的重要剧情线（尚未解决的事件）",
      "importance": "high或medium",
      "related_characters": ["涉及的人物名"]
    }},
    {{
      "action": "resolved",
      "description": "之前的某个剧情线已解决"
    }},
    {{
      "action": "continues",
      "description": "之前的某个剧情线继续发展中"
    }}
  ],
  "fact_updates": [
    {{
      "action": "new",
      "subject": "主体名（人物/地点/组织）",
      "fact": "关于该主体的具体事实",
      "category": "role/location/situation"
    }},
    {{
      "action": "update",
      "subject": "已有主体名",
      "fact": "更新后的事实",
      "category": "role/location/situation"
    }},
    {{
      "action": "remove",
      "subject": "不再有效的主体名"
    }}
  ],
  "foreshadowing_seeds": [
    {{
      "description": "伏笔内容描述（一句话概括，包含具体的人/物/事）",
      "original_context": "简述伏笔发生时的场景（30字内）",
      "seed_type": "mystery/relationship/warning/opportunity/consequence/character_return",
      "related_characters": ["涉及的人物名"],
      "obfuscation_level": 0.5,
      "narrative_weight": "minor/supporting/major",
      "recycle_method": "revelation/confirmation/ironic_twist/escalation/echo"
    }}
  ],
  "habit_updates": [
    {{
      "action": "new",
      "character": "角色名",
      "habit": "习惯描述（如：每天早起跑步、说话前习惯性摸下巴、遇到压力时会独自喝酒）",
      "category": "behavioral/speech/emotional/social/lifestyle",
      "strength": "strong/moderate/emerging",
      "origin": "习惯来源简述（如：从小养成、失恋后开始、工作压力所致）"
    }},
    {{
      "action": "strengthen",
      "character": "角色名",
      "habit": "已有的习惯描述"
    }},
    {{
      "action": "weaken",
      "character": "角色名",
      "habit": "已有的习惯描述",
      "reason": "习惯减弱的原因"
    }},
    {{
      "action": "remove",
      "character": "角色名",
      "habit": "已有的习惯描述",
      "reason": "习惯消失的原因"
    }},
    {{
      "action": "change",
      "character": "角色名",
      "old_habit": "原习惯描述",
      "new_habit": "新习惯描述",
      "reason": "习惯变化的原因",
      "category": "behavioral/speech/emotional/social/lifestyle",
      "strength": "strong/moderate/emerging"
    }}
  ],
  "location_updates": [
    {{
      "character": "人物名",
      "action": "move",
      "from": "原位置（城市或区域）",
      "to": "新位置（城市或区域）",
      "reason": "移动原因（出差/搬家/旅行/回老家等）",
      "mode": "visiting"
    }},
    {{
      "character": "人物名",
      "action": "confirm",
      "location": "确认的位置",
      "reason": "故事中明确提及某人在某地"
    }}
  ],
  "career_updates": [
    {{
      "character": "人物名",
      "action": "new/promote/transfer/quit/fired",
      "new_role": "新职位/角色",
      "employer": "雇主/公司名",
      "level": "intern/junior/mid/senior/lead/executive"
    }}
  ],
  "commitment_updates": [
    {{
      "action": "new",
      "description": "承诺/约定的具体内容",
      "parties": ["涉及的人物名"],
      "deadline_week": -1,
      "importance": "critical/normal/minor"
    }},
    {{
      "action": "fulfilled/broken/expired",
      "description": "已有承诺的描述（需与之前记录匹配）"
    }}
  ],
  "causal_updates": [
    {{
      "action": "new",
      "cause": "触发事件描述（如：得罪了部门主管）",
      "expected_consequence": "预期后果（如：可能影响晋升评审）",
      "characters": ["涉及的人物名"]
    }},
    {{
      "action": "resolved",
      "cause": "已有因果链的原因描述（需与之前记录匹配）",
      "resolution": "实际结果描述"
    }}
  ]
}}

【事件完结判断规则 - event_concluded】
- **true**: 本轮事件已达到自然结局，主角的选择导致了明确的结果，没有重大悬念或未解决的危机
- **false**: 本轮事件仍在发展中，存在以下情况之一：
  - 冲突尚未解决（如争吵后未和解、危机未解除）
  - 重要决定的后果尚未呈现（如刚做出重大选择，结果待定）
  - 事件被中断或推迟（如谈判被打断、计划被延迟）
  - 故事留下了明显的悬念（如检查结果还没出、等待回复）
  - 人物关系发生了重大变化但未达到新的平衡
判断核心：读完故事后，读者是否会自然地想"然后呢？"。如果会，则 event_concluded 为 false。

【剧情线评估规则】
1. 如果本轮故事中有重要事件尚未解决（如冲突未解决、重要决定待续、人物关系变化未完结），添加 action:"new"
2. 如果本轮故事解决了之前某个未完结的剧情线，添加 action:"resolved"
3. 如果本轮故事延续了之前某个剧情线，添加 action:"continues"
4. importance: "high"表示影响主角人生走向的重大事件，"medium"表示值得关注但不紧迫的事件
5. 如果本轮是普通日常事件，storyline_updates 可以为空数组

【世界事实提取规则】
1. 提取故事中明确建立的事实：人物的角色/职业/身份、地理位置、正在进行的事务
2. category 分类："role"（人物角色/职业/身份）、"location"（人物所在位置）、"situation"（正在进行的事务/状态）
3. 如果某个主体的事实发生了变化（如换了工作、搬了家、职责变化），使用 action:"update"
4. 如果某个事实不再有效（如人物离开、事务结束），使用 action:"remove"
5. 只提取重要的、会影响后续故事的事实，不要提取细枝末节

【伏笔种子提取规则 - foreshadowing_seeds】
从故事中提取"埋下了种子但没有完全展开"的元素，它们可能在未来回响。学习经典文学中的伏笔艺术：

类型说明与范例：
- **mystery** 神秘元素：意味深长的话、神秘物件、未解之谜。如《红楼梦》中"假作真时真亦假"的谶语
- **relationship** 关系暗线：暗流涌动的情感、未说出口的秘密、隐藏的动机。如某人异常的一瞬犹豫
- **warning** 警告预兆：微妙的警示、不祥的细节、无意间的忠告。如"老人说过这条路晚上不能走"
- **opportunity** 潜在机会：被忽略的线索、潜在的合作者、未探索的方向。如某人随手给的一张名片
- **consequence** 行为种子：可能产生连锁反应的决定、得罪了某人、做了承诺。如《冰与火之歌》中"凤凰磐石"的叙事种子
- **character_return** 人物线索：离开时留下的悬念、新人物的神秘背景。如《基督山伯爵》中消失的水手

字段说明：
- obfuscation_level (0.0-1.0): 隐蔽度。
  0.0-0.3=明显线索（读者容易关注），0.4-0.6=中等隐蔽（看似随意的细节），0.7-1.0=极度隐蔽（重读时才能发现）
- narrative_weight: 叙事权重。
  minor=点缀性回响，supporting=支线级别，major=影响主线走向
- recycle_method: 回收方式。
  revelation=揭露秘密，confirmation=验证前兆，ironic_twist=讽刺性反转，escalation=事态升级，echo=微妙呼应

注意：
- 伏笔与剧情线不同：剧情线是"必须跟进的主线/支线"，伏笔是"可能在未来回响的微妙线索"
- 不是每个故事都有伏笔，只提取真正有回响潜力的元素
- 每次最多提取 1-2 个伏笔种子，普通日常故事可以为空数组
- 好的伏笔应该满足："埋线时看似无意，回收时恰如其分"

【人物习惯提取规则 - habit_updates】
识别故事中角色展现出的行为习惯、言语习惯、情绪模式、社交风格或生活方式，以及已有习惯的变化。

1. category 分类：
   - behavioral：行为习惯（如每天早起、做事前先列计划、紧张时咬指甲）
   - speech：言语习惯（如说话爱用成语、口头禅、总是先否定再肯定）
   - emotional：情绪模式（如容易共情、遇到挫折先冷静、爱哭）
   - social：社交习惯（如主动帮助陌生人、不喜欢大型聚会、总是做调解者）
   - lifestyle：生活方式（如每天跑步、喜欢在深夜看书、烹饪解压）
2. strength 程度：
   - strong：根深蒂固的习惯（长期行为，很难改变）
   - moderate：明显的习惯（多次出现，已成模式）
   - emerging：初现的习惯（刚形成，可能会发展也可能消退）
3. action 类型：
   - new：故事中首次展现的新习惯
   - strengthen：已有习惯在故事中被强化（如更频繁地出现）
   - weaken：已有习惯因事件而减弱
   - remove：习惯因重大事件而消失（如戒烟成功）
   - change：习惯因事件而转变为另一个习惯（如从"独自喝闷酒"变为"和朋友倾诉"）
4. 只记录有叙事价值的习惯，不要记录过于琐碎的细节
5. 主角和NPC的习惯都可以记录
6. 如果故事中没有展现值得记录的习惯，habit_updates 可以为空数组

【位置变动提取规则 - location_updates】
识别故事中人物的地理位置变化或确认。
1. action 类型：
   - move：人物从一个地点移动到另一个地点（出差、搬家、旅行、回老家等）
   - confirm：故事中明确提到某人在某个地点（无移动，但确认了位置信息）
2. mode 类型（按实际情况填写）：
   - resident：长期居住（搬家、定居）
   - visiting：短期拜访或出差
   - traveling：旅行途中
3. {_LOCATION_RULES_ZH}
4. 如果没有位置变动，location_updates 为空数组

【职业变动提取规则 - career_updates】
识别故事中人物的职业、职位、工作状态变化。
1. action 类型：
   - new：首次提到某人的职业/工作
   - promote：升职
   - transfer：调岗/转部门
   - quit：辞职
   - fired：被解雇
2. level 职级（尽量判断）：intern（实习）、junior（初级）、mid（中级）、senior（高级）、lead（主管）、executive（高管）
3. 只记录明确提到的职业变化，不要推测
4. 如果没有职业变动，career_updates 为空数组

【承诺约定提取规则 - commitment_updates】
识别故事中人物做出的承诺、约定、债务，以及已有承诺的兑现/违背。
1. action 类型：
   - new：新的承诺或约定（如"答应请吃饭"、"承诺帮忙搬家"、"借了一笔钱"）
   - fulfilled：已有承诺被兑现（★重要：如果故事中人物完成了之前的承诺，必须标记为 fulfilled）
   - broken：已有承诺被违背（★重要：如果人物明确拒绝或无法完成承诺，标记为 broken）
   - expired：已有承诺过期未兑现（仅当承诺超时且无任何处理时才使用）
2. importance 重要性：
   - critical：影响重要人物关系或人生走向的承诺
   - normal：一般性承诺
   - minor：随口说的小事
3. deadline_week：如果承诺有明确时限，填写周数；无明确时限填 -1
4. ★关键判断准则：
   - 如果故事中人物实际完成了之前的承诺（如"参加了约定的仪式"、"按约定交付了物品"），必须提取为 fulfilled
   - 如果承诺在故事中被处理（兑现、违背、或协商变更），不要标记为 expired
   - expired 仅用于：承诺超时且故事中完全未提及处理的情况
5. 如果没有新的承诺或承诺变动，commitment_updates 为空数组

【因果链提取规则 - causal_updates】
识别故事中可能产生后续连锁反应的行为或决定，以及已有因果链的解决。
1. action 类型：
   - new：新的因果关系（某个行为可能导致后续后果，如"拒绝了经理的要求"→"可能影响绩效"）
   - resolved：之前的因果链已经产生了结果或被化解
2. 与伏笔(foreshadowing)的区别：因果链是"有明确预期后果的行为"，伏笔是"潜在但不确定的叙事线索"
3. 只记录有叙事价值的因果关系，不要记录每个小决定
4. 如果没有新的因果链或因果变动，causal_updates 为空数组

7. 只返回JSON，不要其他文本"""
    else:
        return f"""{format_information_budget_requirement("week", language)} Compress the following story, judge if the event is concluded, evaluate storyline status, and extract foreshadowing seeds.

Original story:
{story}

Player's choice: "{choice}"{pending_context}{facts_context}{habits_context}

[Output - MUST return JSON format]
{{
  "summary": "Compressed summary in third person, preserving core characters, key events, decisions and important dialogue",
  "event_concluded": true,
  "storyline_updates": [
    {{
      "action": "new",
      "description": "New important storyline from this round (unresolved event)",
      "importance": "high or medium",
      "related_characters": ["character names involved"]
    }},
    {{
      "action": "resolved",
      "description": "A previous storyline that got resolved"
    }},
    {{
      "action": "continues",
      "description": "A previous storyline that continues developing"
    }}
  ],
  "fact_updates": [
    {{
      "action": "new",
      "subject": "Subject name (character/location/org)",
      "fact": "Specific fact about this subject",
      "category": "role/location/situation"
    }},
    {{
      "action": "update",
      "subject": "Existing subject name",
      "fact": "Updated fact",
      "category": "role/location/situation"
    }},
    {{
      "action": "remove",
      "subject": "Subject name no longer valid"
    }}
  ],
  "foreshadowing_seeds": [
    {{
      "description": "One-sentence description of the foreshadowing element (include specific person/object/event)",
      "original_context": "Brief scene context when it was planted (30 chars max)",
      "seed_type": "mystery/relationship/warning/opportunity/consequence/character_return",
      "related_characters": ["character names involved"],
      "obfuscation_level": 0.5,
      "narrative_weight": "minor/supporting/major",
      "recycle_method": "revelation/confirmation/ironic_twist/escalation/echo"
    }}
  ],
  "habit_updates": [
    {{
      "action": "new",
      "character": "character name",
      "habit": "habit description (e.g., always jogs in the morning, strokes chin before speaking, drinks alone under stress)",
      "category": "behavioral/speech/emotional/social/lifestyle",
      "strength": "strong/moderate/emerging",
      "origin": "brief origin of habit (e.g., childhood habit, started after breakup, work stress)"
    }},
    {{
      "action": "strengthen",
      "character": "character name",
      "habit": "existing habit description"
    }},
    {{
      "action": "weaken",
      "character": "character name",
      "habit": "existing habit description",
      "reason": "why the habit weakened"
    }},
    {{
      "action": "remove",
      "character": "character name",
      "habit": "existing habit description",
      "reason": "why the habit disappeared"
    }},
    {{
      "action": "change",
      "character": "character name",
      "old_habit": "old habit description",
      "new_habit": "new habit description",
      "reason": "why the habit changed",
      "category": "behavioral/speech/emotional/social/lifestyle",
      "strength": "strong/moderate/emerging"
    }}
  ],
  "location_updates": [
    {{
      "character": "character name",
      "action": "move",
      "from": "previous location (city or region)",
      "to": "new location (city or region)",
      "reason": "reason for move (business trip/relocation/travel/visiting hometown etc.)",
      "mode": "visiting"
    }},
    {{
      "character": "character name",
      "action": "confirm",
      "location": "confirmed location",
      "reason": "story explicitly mentions someone being at a location"
    }}
  ],
  "career_updates": [
    {{
      "character": "character name",
      "action": "new/promote/transfer/quit/fired",
      "new_role": "new position/role",
      "employer": "employer/company name",
      "level": "intern/junior/mid/senior/lead/executive"
    }}
  ],
  "commitment_updates": [
    {{
      "action": "new",
      "description": "specific content of commitment/agreement",
      "parties": ["character names involved"],
      "deadline_week": -1,
      "importance": "critical/normal/minor"
    }},
    {{
      "action": "fulfilled/broken/expired",
      "description": "description of existing commitment (must match previous record)"
    }}
  ],
  "causal_updates": [
    {{
      "action": "new",
      "cause": "triggering event description (e.g., offended the department manager)",
      "expected_consequence": "expected consequence (e.g., may affect promotion review)",
      "characters": ["character names involved"]
    }},
    {{
      "action": "resolved",
      "cause": "cause description of existing causal chain (must match previous record)",
      "resolution": "actual outcome description"
    }}
  ]
}}

[Event Conclusion Rules - event_concluded]
- **true**: The event reached a natural resolution. The player's choice led to a clear outcome with no major suspense or unresolved crisis.
- **false**: The event is still developing, with one of these situations:
  - Conflict unresolved (e.g., argument not reconciled, crisis not averted)
  - Consequences of an important decision not yet revealed
  - Event interrupted or postponed
  - Story left with obvious suspense (e.g., awaiting results, waiting for a reply)
  - Major relationship change hasn't reached a new equilibrium
Core judgment: After reading the story, would the reader naturally think "What happens next?" If yes, event_concluded is false.

[Storyline Evaluation Rules]
1. If this round has important unresolved events (conflicts, pending decisions, relationship changes), add action:"new"
2. If this round resolved a previous pending storyline, add action:"resolved"
3. If this round continued a previous storyline, add action:"continues"
4. importance: "high" for life-changing events, "medium" for noteworthy but not urgent events
5. If this round is an ordinary daily event, storyline_updates can be an empty array

[World Fact Extraction Rules]
1. Extract clearly established facts: character roles/jobs/identities, geographic locations, ongoing affairs
2. category: "role" (character role/job/identity), "location" (where someone is), "situation" (ongoing affairs/status)
3. If a subject's fact changed (job change, relocation, role change), use action:"update"
4. If a fact is no longer valid (character left, affair ended), use action:"remove"
5. Only extract important facts that affect future stories, not trivial details

[Foreshadowing Seed Extraction Rules - foreshadowing_seeds]
Extract "seeds planted but not fully explored" that can echo back much later. Learn from the art of foreshadowing in classic literature:

Type Descriptions & Examples:
- **mystery**: Mysterious elements (cryptic remark, mysterious object, unsolved riddle). Like prophecies in "A Dream of Red Mansions"
- **relationship**: Relationship undercurrents (hidden feelings, unspoken secrets, concealed motives). Like a character's brief but telling hesitation
- **warning**: Warnings or omens (subtle warnings, ominous details, casual advice). Like "the old man said never walk this road at night"
- **opportunity**: Potential opportunities (overlooked clues, potential allies, unexplored directions). Like a business card casually given
- **consequence**: Action seeds (chain-reaction decisions, offending someone, making promises). Like narrative seeds in "A Song of Ice and Fire"
- **character_return**: Character threads (suspense when someone leaves, new character's mysterious background). Like the vanished sailor in "The Count of Monte Cristo"

Field Descriptions:
- obfuscation_level (0.0-1.0): Concealment level.
  0.0-0.3=obvious clue (reader easily notices), 0.4-0.6=moderate concealment (seemingly casual detail), 0.7-1.0=deeply hidden (only noticed on re-read)
- narrative_weight: Narrative importance.
  minor=decorative echo, supporting=subplot level, major=affects main plot direction
- recycle_method: Recovery method.
  revelation=reveal a secret, confirmation=validate a premonition, ironic_twist=ironic reversal, escalation=situation escalates, echo=subtle resonance

Note:
- Foreshadowing differs from storylines: storylines are "active plots to follow", foreshadowing is "subtle threads that might echo in the future"
- Not every story has foreshadowing, only extract elements with genuine echo potential
- Extract at most 1-2 seeds per story, ordinary daily stories can have an empty array
- Good foreshadowing satisfies: "seems casual when planted, feels perfect when recovered"

[Character Habit Extraction Rules - habit_updates]
Identify behavioral habits, speech patterns, emotional patterns, social styles, or lifestyle habits displayed by characters in the story, as well as changes to existing habits.

1. category:
   - behavioral: Action habits (e.g., always makes lists before starting, bites nails when nervous)
   - speech: Speech patterns (e.g., loves using idioms, has catchphrases, always denies before affirming)
   - emotional: Emotional patterns (e.g., easily empathetic, stays calm under pressure, tendency to cry)
   - social: Social habits (e.g., helps strangers proactively, avoids large gatherings, always mediates)
   - lifestyle: Lifestyle habits (e.g., daily jogging, late-night reading, stress-cooking)
2. strength:
   - strong: Deep-rooted habit (long-term behavior, hard to change)
   - moderate: Notable habit (appeared multiple times, established pattern)
   - emerging: Emerging habit (just forming, may develop or fade)
3. action types:
   - new: First-time display of a new habit in the story
   - strengthen: Existing habit reinforced in the story
   - weaken: Existing habit weakened due to events
   - remove: Habit disappeared due to major event (e.g., successfully quit smoking)
   - change: Habit transformed into another habit (e.g., from 'drinking alone' to 'confiding in friends')
4. Only record narratively valuable habits, not trivial details
5. Both protagonist and NPC habits can be recorded
6. If no notable habits are displayed, habit_updates can be an empty array

[Location Update Extraction Rules - location_updates]
Identify geographic location changes or confirmations of characters in the story.
1. action types:
   - move: Character moved from one place to another (business trip, relocation, travel, visiting hometown etc.)
   - confirm: Story explicitly mentions someone being at a specific location (no movement, but position confirmed)
2. mode types (when known):
   - resident: Long-term residence (relocation, settling down)
   - visiting: Short-term visit or business trip
   - traveling: In transit/traveling
3. {_LOCATION_RULES_EN}
4. If no location changes, location_updates should be an empty array

[Career Update Extraction Rules - career_updates]
Identify career, position, or employment status changes of characters.
1. action types:
   - new: First mention of someone's job/career
   - promote: Promotion
   - transfer: Department/role transfer
   - quit: Resignation
   - fired: Termination
2. level (estimate when possible): intern, junior, mid, senior, lead, executive
3. Only record explicitly mentioned career changes, do not speculate
4. If no career changes, career_updates should be an empty array

[Commitment Extraction Rules - commitment_updates]
Identify promises, agreements, or debts made by characters, and fulfillment/violation of existing commitments.
1. action types:
   - new: New commitment or agreement (e.g., "promised to treat to dinner", "agreed to help move", "borrowed money")
   - fulfilled: Existing commitment was fulfilled
   - broken: Existing commitment was broken
   - expired: Existing commitment expired without being fulfilled
2. importance levels:
   - critical: Commitments affecting key relationships or life direction
   - normal: Regular commitments
   - minor: Casually mentioned small things
3. deadline_week: If commitment has explicit deadline, fill in week number; otherwise -1
4. If no new or changed commitments, commitment_updates should be an empty array

[Causal Chain Extraction Rules - causal_updates]
Identify actions or decisions that may cause chain reactions, and resolution of existing causal chains.
1. action types:
   - new: New causal relationship (an action may lead to consequences, e.g., "refused manager's request" -> "may affect performance review")
   - resolved: Previous causal chain has produced results or been resolved
2. Difference from foreshadowing: Causal chains are "actions with clearly expected consequences"; foreshadowing is "potential but uncertain narrative threads"
3. Only record narratively valuable causal relationships, not every small decision
4. If no new or changed causal chains, causal_updates should be an empty array

7. Return ONLY JSON, no other text"""


def numbered_causes(causes: Optional[list[Any]]) -> dict[str, str]:
    """References are valid only for legacy text lists in this request."""
    return {f"C{i}": cause for i, cause in enumerate((causes or [])[:6], 1) if isinstance(cause, str)}


def _scene_results(language: str) -> str:
    """A scene can answer a question and still leave a reason to keep reading."""
    if language == "zh":
        return """【本章实际结果】
只记正文写到的这一刻。下一步行动另存。打算、条件、转述和人物的猜测都不等于已经发生，不能倒填到总结里。保留谁做了什么、谁作了怎样的回应、谁获得或失去了什么权利或机会。
event_concluded 指这件事今天有没有结果。允许、拒绝、失败、撤回或付出代价都可能是结果。留有悬念或明天另有选择，并不妨碍今天这件事结束。只在现场的关键行动仍未有答复或结果时填 false。

【剧情线】
按原来争的事判断。已得到答案就用 resolved，就算答案不如人意。仍在发展才用 continues，保留原先的利害、条件、期限和这次已有的结果。沿用对应 storyline_id，没有编号时沿用原描述。只提及而没有变化的跳过。
同一个问题的线索、手续、考验和下一道工序都不另开一条。只有出现独立的新问题才用 new，不填编号。每条最多更新一次，普通日常可为空。影响人生走向的用 high，其他值得注意的用 medium。

【叙事记忆】
每类最多四项，未发生的留空。姓名来自正文。区分人物各自知道和误信的事。intention 只记未完成的打算，完成或放弃用 closed。
只有行动推翻了先前的信念或做法，turn 才摘录原文（最多40字）并填 change（growth、setback 或 new_goal）。landmark 只记真正改变后续可能性的 promise、betrayal、sacrifice、secret、irreversible，evidence 必须逐字引用正文（最多60字）。
已发生的原因才可有后果。新可能性用 pending，编号留空。已有后果不要重建，明确兑现或排除才用 resolved，抄录对应编号和原文证据。

只返回JSON，不要其他文本"""
    return """[Outcome of this scene]
Record only what is true at the end of the prose. The next choice is stored separately. Plans, terms, reports and beliefs are not accomplished actions. Keep who acted, who answered and what became possible or was lost.
event_concluded asks if today's action got an answer. A refusal, failure, reversal or cost can be an answer. New suspense or a next decision can coexist with an outcome. Use false only if the central action itself still awaits a response or result.

[Storylines]
Use resolved when the original question got an answer, even a disappointing one. Use continues only for a live issue that changed. Keep the original stakes, conditions, deadlines and actual progress. Copy the exact storyline_id or the original description if there was no ID. Skip mere mentions.
Do not turn evidence, procedures, trials or next steps of the same question into new threads. Use new without an ID only for an independent question. Update a thread at most once. Empty is fine. Use high for life-changing events and medium for other significant ones.

[Narrative memory]
At most four entries per category. Leave missing evidence blank. Copy names from the prose. Distinguish individual knowledge and beliefs. Use intention for outstanding plans, closed if completed or abandoned.
Only if action overturns a prior belief or pattern, quote prose in turn (40 characters max) and set change to growth, setback or new_goal. For a consequential promise, betrayal, sacrifice, secret or irreversible decision use the corresponding landmark.kind with verbatim prose evidence (60 characters max).
Only established causes may have consequences. Leave IDs blank for new pending effects. Never recreate existing ones. Use resolved with the matching ID and quoted evidence only when realized or ruled out.

Return ONLY JSON, no other text"""


def get_narrative_compression_prompt(
    story: str,
    choice: str,
    language: str,
    pending_storylines: Optional[list[Any]] = None,
    pending_causes: Optional[list[Any]] = None,
) -> str:
    """
    Generate prompt for narrative compression only:
    summary + event_concluded + storyline_updates.

    This is the lightweight half of the original get_story_compression_prompt,
    designed to run in parallel with get_world_extraction_prompt.
    """
    from config.feature_flags import get_feature

    observed = get_feature("daily_story_evidence")
    # Build pending storylines context
    pending_context = ""
    if pending_storylines:
        if language == "zh":
            lines = ["\n【当前未完结的剧情线】"]
            for sl in pending_storylines:
                lines.append(
                    f"- [{sl.get('importance', 'medium')}] [storyline_id={sl.get('storyline_id', '')}] {sl.get('description', '')}"
                )
            pending_context = "\n".join(lines)
        else:
            lines = ["\n[Current Pending Storylines]"]
            for sl in pending_storylines:
                lines.append(
                    f"- [{sl.get('importance', 'medium')}] [storyline_id={sl.get('storyline_id', '')}] {sl.get('description', '')}"
                )
            pending_context = "\n".join(lines)

    if pending_causes:
        label = (
            "待核对的假设，仅供比对。明确兑现或排除才标 resolved，仅有新进展标 continues。"
            "逐项复制对应 consequence_id，evidence 必须摘录今日原文或已选行动。旧格式用 cause_id。省略无变化项。"
            if language == "zh"
            else "Prior hypotheses only. Use resolved only if realized or ruled out, continues for actual progress. "
            "Copy the exact consequence_id and quote today's prose or selected action in evidence. "
            "For legacy entries copy cause_id. Omit unchanged items."
        )
        pending_context += "\n" + label + "\n" + "\n".join(
            [f"- [cause_id={key}] {cause}" for key, cause in numbered_causes(pending_causes).items()]
            + ["- " + json.dumps(row, ensure_ascii=False) for row in pending_causes[:6] if isinstance(row, dict)]
        )

    if language == "zh":
        boundary = '记录截至本章结束的结果，旧记录仅供核对。' if observed else f'玩家的选择："{choice}"'
        request = f"""{format_information_budget_requirement("week", language)}请压缩以下故事，判断事件是否已完结，并评估剧情线状态。

故事原文：
{story}

{boundary}{pending_context}

【输出要求 - 必须返回JSON格式】
{{
  "summary": "压缩后的摘要，第三人称视角，保留核心人物、关键事件、人物决定和重要对话内容",
  "event_concluded": true,
  "narrative_memory": {{
    "characters": [{{"name":"","desire":"","fear":"","secret":"","belief":"","intention":"","turn":"","change":""}}],
    "landmark": {{"kind":"","evidence":""}},
    "consequences": [{{"consequence_id":"","cause":"","possible_effect":"","involved":[],"status":"pending","evidence":""}}]
  }},
  "storyline_updates": [
    {{
      "action": "new",
      "description": "本轮产生的新的重要剧情线（尚未解决的事件）",
      "importance": "high或medium",
      "related_characters": ["涉及的人物名"]
    }},
    {{
      "action": "resolved",
      "storyline_id": "...",
      "description": "之前的某个剧情线已解决"
    }},
    {{
      "action": "continues",
      "storyline_id": "...",
      "description": "之前的某个剧情线继续发展中"
    }}
  ]
}}

"""
        if observed:
            return request + _scene_results(language)
        return request + """【事件完结判断规则 - event_concluded】
- **true**: 本轮事件已达到自然结局，主角的选择导致了明确的结果，没有重大悬念或未解决的危机
- **false**: 本轮事件仍在发展中，存在以下情况之一：
  - 冲突尚未解决（如争吵后未和解、危机未解除）
  - 重要决定的后果尚未呈现（如刚做出重大选择，结果待定）
  - 事件被中断或推迟（如谈判被打断、计划被延迟）
  - 故事留下了明显的悬念（如检查结果还没出、等待回复）
  - 人物关系发生了重大变化但未达到新的平衡
判断核心：读完故事后，读者是否会自然地想"然后呢？"。如果会，则 event_concluded 为 false。

【叙事记忆】
有 turn 才填 change，成长用 growth，重犯旧错用 setback，改变目标用 new_goal。landmark 仅记录改变后续可能性的承诺、背叛、牺牲、秘密、不可逆决定（kind 依次为 promise、betrayal、sacrifice、secret、irreversible），evidence 摘录原文或已选行动，最多60字。普通事件留空。
同一原因的不同可能后果分开记录。新后果用 pending，编号留空。不要重建已列出的后果。
仅当人物用行动推翻了自己先前的信念或做法时，turn 摘录原文中最短的证据（最多40字），普通决定留空。intention 仅记录尚待执行的个人打算，已经完成或放弃时填写 closed。
只提取正文和已选行动有依据的变化。每类最多四项，没有则返回空数组。名字须来自原文，保留各人独有的认知和误解，未交代的动机、秘密留空。只记录已发生的原因。可能的后果属于假设，标记 pending，明确兑现或被排除时标记 resolved，不能将猜测作为事实。

【剧情线评估规则】
延续和解决时原样抄录对应的 storyline_id，description 改写为最新进展和仍未解决的问题。没有编号时沿用原描述。新剧情线不填编号。同一条只更新一次。
1. 如果本轮故事中有重要事件尚未解决（如冲突未解决、重要决定待续、人物关系变化未完结），添加 action:"new"
2. 如果本轮故事解决了之前某个未完结的剧情线，添加 action:"resolved"
3. 如果本轮故事延续了之前某个剧情线，添加 action:"continues"
4. importance: "high"表示影响主角人生走向的重大事件，"medium"表示值得关注但不紧迫的事件
5. 如果本轮是普通日常事件，storyline_updates 可以为空数组

只返回JSON，不要其他文本"""
    else:
        boundary = 'Use only the prose for new events. Prior records are for comparison.' if observed else f'Player\'s choice: "{choice}"'
        request = f"""{format_information_budget_requirement("week", language)} Compress the following story, judge if the event is concluded, and evaluate storyline status.

Original story:
{story}

{boundary}{pending_context}

[Output - MUST return JSON format]
{{
  "summary": "Compressed summary in third person, preserving core characters, key events, decisions and important dialogue",
  "event_concluded": true,
  "narrative_memory": {{
    "characters": [{{"name":"","desire":"","fear":"","secret":"","belief":"","intention":"","turn":"","change":""}}],
    "landmark": {{"kind":"","evidence":""}},
    "consequences": [{{"consequence_id":"","cause":"","possible_effect":"","involved":[],"status":"pending","evidence":""}}]
  }},
  "storyline_updates": [
    {{
      "action": "new",
      "description": "New important storyline from this round (unresolved event)",
      "importance": "high or medium",
      "related_characters": ["character names involved"]
    }},
    {{
      "action": "resolved",
      "storyline_id": "...",
      "description": "A previous storyline that got resolved"
    }},
    {{
      "action": "continues",
      "storyline_id": "...",
      "description": "A previous storyline that continues developing"
    }}
  ]
}}

"""
        if observed:
            return request + _scene_results(language)
        return request + """[Event Conclusion Rules - event_concluded]
- **true**: The event reached a natural resolution with no major suspense or unresolved crisis.
- **false**: The event is still developing (conflict unresolved, consequences not yet revealed, event interrupted, obvious suspense, or major relationship change hasn't stabilized).
Core judgment: Would the reader naturally think "What happens next?" If yes, event_concluded is false.

[Narrative memory]
Only with a turn, set change to growth, setback (return to an old pattern), or new_goal. Only for a significant promise, betrayal, sacrifice, secret or irreversible decision use that English keyword as landmark.kind and quote up to 60 characters of prose or chosen action as evidence. Otherwise leave blank.
Separate distinct effects of one cause. Leave consequence_id blank for new pending effects. Do not recreate listed risks.
Only for an action overturning a prior belief or pattern, quote the shortest verbatim evidence in turn (up to 40 characters). Otherwise leave it empty. Use intention for an outstanding personal plan, or closed when carried out or abandoned.
Extract only changes evidenced by the prose and selected action, up to four entries per category. Use empty arrays when absent. Copy names from the text. Distinguish individual beliefs and misconceptions. Leave unsupported motives and secrets blank. Use only established causes. A possible effect is hypothetical, pending until explicitly realized or ruled out (resolved). Never state speculation as fact.

[Storyline Evaluation Rules]
For continues and resolved, copy the matching storyline_id exactly and describe the latest development and remaining stakes. If no ID is available, reuse the original description. Omit IDs for new threads. Update each thread only once.
1. If this round has important unresolved events, add action:"new"
2. If this round resolved a previous pending storyline, add action:"resolved"
3. If this round continued a previous storyline, add action:"continues"
4. importance: "high" for life-changing events, "medium" for noteworthy but not urgent events
5. If ordinary daily event, storyline_updates can be an empty array

Return ONLY JSON, no other text"""


def get_weekly_summary_prompt(
    rounds: list,
    character_settings: Optional[Dict[str, Any]],
    language: str,
    game_date_info: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Generate prompt for weekly summary generation.

    Args:
        rounds: List of round records [{"summary": ..., "choice": ..., "effects": ...}]
        character_settings: Character background settings
        language: Language code ('zh' or 'en')

    Returns:
        Prompt for weekly summary generation
    """
    # Format rounds into readable text
    round_names_zh = ["周一", "周中", "周末"]
    round_names_en = ["Monday", "Midweek", "Weekend"]

    rounds_text = ""
    for r in rounds:
        round_idx = r.get("round", 0)
        # An explicitly cleared current field supersedes any older spelling.
        choice = r.get("choice", r.get("choice_text")) or ""
        event = r.get("event_description", r.get("story", r.get("story_text")))
        if not event:
            event = ("旧摘要：" if language == "zh" else "Prior summary: ") + str(r.get("summary", ""))
        continuation = r.get("story_continuation", r.get("continuation")) or ""
        if r.get("transition_text"):
            continuation = f"{continuation}\n{r['transition_text']}".strip()
        if language == "zh":
            round_name = (
                round_names_zh[round_idx] if round_idx < 3 else f"第{round_idx+1}轮"
            )
            rounds_text += f"""\n【{round_name}】
经历：{event}
选择：{choice}
效果：{_format_effects(r.get('effects', {}), language)}
"""
            if continuation:
                rounds_text += f"后续发展：{continuation}\n"
        else:
            round_name = (
                round_names_en[round_idx] if round_idx < 3 else f"Round {round_idx+1}"
            )
            rounds_text += f"""\n[{round_name}]
Experience: {event}
Choice: {choice}
Effects: {_format_effects(r.get('effects', {}), language)}
"""
            if continuation:
                rounds_text += f"Follow-up: {continuation}\n"

    # Get character name if available
    char_name = ""
    if character_settings and "name" in character_settings:
        char_name = character_settings["name"]

    time_context = _build_time_context(game_date_info, language)
    time_guard = _build_weekly_summary_time_guard(game_date_info, language)

    if language == "zh":
        prompt = f"""你是人生模拟游戏的周总结生成器。{time_context}
{time_guard}
{_period_evidence_instruction(language)}

本周经历：{rounds_text}

请生成：
1. 周总结文本（描述这一周的整体经历和成长，包含时间信息）。{format_information_budget_requirement("week", language)}
2. 根据本周的决策模式，给出额外属性加成（可选）

【输出JSON格式】
{{
    "summary": "本周总结文本...",
    "bonus_effects": {{"energy": 0, "mood": 0, "knowledge": 0}}
}}

【加成规则】
- 如果3次选择都偏向学习/工作 -> knowledge +5
- 如果3次选择都偏向休闲/享乐 -> mood +5, energy +5
- 如果选择冒险/挑战 -> 随机+10/-10
- 如果选择都关注人际关系 -> 无直接加成（关系已在每轮结算）
- 普通混合选择 -> 无额外加成（全部为0）

注意：只返回有效的JSON，不要任何其他文本。"""
    else:
        prompt = f"""You are a weekly summary generator for a life simulation game.{time_context}
{time_guard}
{_period_evidence_instruction(language)}

This Week's Experience:{rounds_text}

Please generate:
1. Weekly summary text describing overall experience and growth, including time context. {format_information_budget_requirement("week", language)}
2. Based on decision patterns, provide bonus attribute effects (optional)

[Output JSON Format]
{{
    "summary": "Weekly summary text...",
    "bonus_effects": {{"energy": 0, "mood": 0, "knowledge": 0}}
}}

[Bonus Rules]
- If all 3 choices lean toward learning/work -> knowledge +5
- If all 3 choices lean toward leisure/enjoyment -> mood +5, energy +5
- If choices involve risk/challenge -> random +10/-10
- If choices focus on relationships -> no direct bonus (relationships settled per round)
- Mixed choices -> no extra bonus (all zeros)

Note: Return ONLY valid JSON, no other text."""

    return prompt


def _format_effects(effects: Dict[str, Any], language: str) -> str:
    """
    Format effects dictionary into readable string.

    Args:
        effects: Effects dictionary
        language: Language code

    Returns:
        Formatted string
    """
    if not effects:
        return "无" if language == "zh" else "None"

    parts = []
    labels = {
        "zh": {"energy": "精力", "mood": "情绪", "knowledge": "学识"},
        "en": {
            "energy": "Energy",
            "mood": "Mood",
            "knowledge": "Knowledge",
        },
    }

    for key in ["energy", "mood", "knowledge"]:
        val = effects.get(key, 0)
        if val != 0:
            label = labels.get(language, labels["en"]).get(key, key)
            sign = "+" if val > 0 else ""
            parts.append(f"{label}{sign}{val}")

    return "、".join(parts) if parts else ("无" if language == "zh" else "None")


def get_combined_choice_postprocess_prompt(
    story: str,
    choice: str,
    language: str,
    pending_storylines: Optional[list] = None,
    established_facts: Optional[list] = None,
    character_habits: Optional[list] = None,
) -> str:
    """P1-成本优化：把"叙事压缩 + 世界状态提取"合并为一次 LLM 调用。

    故事原文只发送一次，返回单个 JSON，同时包含 narrative 与 world 两套字段。
    字段语义与 get_narrative_compression_prompt / get_world_extraction_prompt 完全一致。
    """
    # --- 剧情线上下文 ---
    pending_context = ""
    if pending_storylines:
        if language == "zh":
            lines = ["\n【当前未完结的剧情线】"]
            for sl in pending_storylines:
                lines.append(f"- [{sl.get('importance', 'medium')}] {sl.get('description', '')}")
            pending_context = "\n".join(lines)
        else:
            lines = ["\n[Current Pending Storylines]"]
            for sl in pending_storylines:
                lines.append(f"- [{sl.get('importance', 'medium')}] {sl.get('description', '')}")
            pending_context = "\n".join(lines)

    # --- 世界事实上下文 ---
    facts_context = ""
    safe_facts = sanitize_authoritative_fact_records(established_facts)
    if safe_facts:
        if language == "zh":
            lines = ["\n【当前已建立的世界事实】"]
            for f in safe_facts:
                cat = {"location": "地点", "role": "角色", "situation": "事务"}.get(
                    f.get("category", ""), "事实"
                )
                lines.append(f"- 【{cat}】{f.get('subject', '')}：{f.get('fact', '')}")
            facts_context = "\n".join(lines)
        else:
            lines = ["\n[Current Established Facts]"]
            for f in safe_facts:
                cat = {
                    "location": "Location",
                    "role": "Role",
                    "situation": "Situation",
                }.get(f.get("category", ""), "Fact")
                lines.append(f"- [{cat}] {f.get('subject', '')}: {f.get('fact', '')}")
            facts_context = "\n".join(lines)

    # --- 人物习惯上下文 ---
    habits_context = ""
    if character_habits:
        if language == "zh":
            lines = ["\n【当前已记录的人物习惯】"]
            for h in character_habits:
                lines.append(
                    f"- {h.get('character', '')}：{h.get('habit', '')}（{h.get('category', '')}，{h.get('strength', 'moderate')}）"
                )
            habits_context = "\n".join(lines)
        else:
            lines = ["\n[Current Character Habits]"]
            for h in character_habits:
                lines.append(
                    f"- {h.get('character', '')}: {h.get('habit', '')} ({h.get('category', '')}, {h.get('strength', 'moderate')})"
                )
            habits_context = "\n".join(lines)

    if language == "zh":
        return f"""请一次性完成两项任务，返回**一个**JSON对象（只返回JSON，不要其他文本）：

【任务1：叙事压缩】{format_information_budget_requirement("week", language)}压缩为摘要（第三人称，保留核心人物、关键事件、决定与重要对话），判断事件是否完结，评估剧情线状态。
【任务2：世界状态提取】提取事实更新、伏笔种子、人物习惯、位置/职业/承诺/因果链变化。

故事原文：
{story}

玩家的选择："{choice}"{pending_context}{facts_context}{habits_context}

【输出JSON结构 - 包含以下全部字段】
{{
  "summary": "任务1的摘要",
  "event_concluded": true,
  "storyline_updates": [
    {{"action": "new|resolved|continues", "description": "剧情线描述", "importance": "high|medium", "related_characters": ["人物"]}}
  ],
  "fact_updates": [
    {{"action": "new|update|remove", "subject": "主体名", "fact": "具体事实", "category": "role|location|situation"}}
  ],
  "foreshadowing_seeds": [
    {{"description": "伏笔内容（一句话，含具体人/物/事）", "original_context": "发生场景（30字内）", "seed_type": "mystery|relationship|warning|opportunity|consequence|character_return", "related_characters": ["人物"], "obfuscation_level": 0.5, "narrative_weight": "minor|supporting|major", "recycle_method": "revelation|confirmation|ironic_twist|escalation|echo"}}
  ],
  "habit_updates": [
    {{"action": "new|strengthen|weaken|remove|change", "character": "角色名", "habit": "习惯描述", "category": "behavioral|speech|emotional|social|lifestyle", "strength": "strong|moderate|emerging", "origin": "习惯来源简述"}}
  ],
  "location_updates": [
    {{"character": "人物名", "action": "move", "from": "原位置", "to": "实际所在路段", "reason": "移动原因", "mode": "traveling"}},
    {{"character": "另一人物", "action": "confirm", "location": "确认所在处", "mode": "visiting"}}
  ],
  "career_updates": [
    {{"character": "人物名", "action": "new|promote|transfer|quit|fired", "new_role": "新职位", "employer": "雇主", "level": "intern|junior|mid|senior|lead|executive"}}
  ],
  "commitment_updates": [
    {{"action": "new|fulfilled|broken|expired", "description": "承诺内容", "parties": ["人物"], "deadline_week": -1, "importance": "critical|normal|minor"}}
  ],
  "causal_updates": [
    {{"action": "new|resolved", "cause": "触发事件描述", "expected_consequence": "预期后果", "characters": ["人物"]}}
  ]
}}

【事件完结判断规则】
- true：本轮事件达到自然结局，主角选择产生了明确结果，无重大悬念
- false：冲突未解决 / 决定后果未呈现 / 事件被中断 / 留下明显悬念 / 关系重大变化未达新平衡
- 判断核心：读完故事后读者是否自然想问"然后呢？"

【提取规则】
- 剧情线：有重要未解决事件加 new；解决旧剧情线加 resolved；延续加 continues；普通日常可为空数组
- 世界事实：只提取重要的、会影响后续故事的事实，不提取细枝末节
- 伏笔种子：每次最多1-2个，只提取有回响潜力的元素，普通日常可为空
- 人物习惯：只记录有叙事价值的习惯，主角和NPC均可
- 位置/职业/承诺/因果：只记录明确提到的变化，不要推测
- {_LOCATION_RULES_ZH}
- 各字段无变化时返回空数组"""
    else:
        return f"""Complete both tasks in a single JSON object (return JSON only, no other text):

[Task 1: Narrative compression] {format_information_budget_requirement("week", language)} Summarize (third person, preserving core characters, key events, decisions and important dialogue), judge whether the event is concluded, and evaluate storyline status.
[Task 2: World state extraction] Extract fact updates, foreshadowing seeds, character habits, and location/career/commitment/causal changes.

Original story:
{story}

Player's choice: "{choice}"{pending_context}{facts_context}{habits_context}

[Output JSON - include all of the following fields]
{{
  "summary": "Task 1 summary",
  "event_concluded": true,
  "storyline_updates": [
    {{"action": "new|resolved|continues", "description": "storyline description", "importance": "high|medium", "related_characters": ["names"]}}
  ],
  "fact_updates": [
    {{"action": "new|update|remove", "subject": "subject name", "fact": "specific fact", "category": "role|location|situation"}}
  ],
  "foreshadowing_seeds": [
    {{"description": "one-sentence foreshadowing element", "original_context": "scene context (30 chars max)", "seed_type": "mystery|relationship|warning|opportunity|consequence|character_return", "related_characters": ["names"], "obfuscation_level": 0.5, "narrative_weight": "minor|supporting|major", "recycle_method": "revelation|confirmation|ironic_twist|escalation|echo"}}
  ],
  "habit_updates": [
    {{"action": "new|strengthen|weaken|remove|change", "character": "name", "habit": "habit description", "category": "behavioral|speech|emotional|social|lifestyle", "strength": "strong|moderate|emerging", "origin": "origin context"}}
  ],
  "location_updates": [
    {{"character": "name", "action": "move", "from": "previous location", "to": "actual route", "reason": "reason", "mode": "traveling"}},
    {{"character": "another name", "action": "confirm", "location": "confirmed location", "mode": "visiting"}}
  ],
  "career_updates": [
    {{"character": "name", "action": "new|promote|transfer|quit|fired", "new_role": "new position", "employer": "employer", "level": "intern|junior|mid|senior|lead|executive"}}
  ],
  "commitment_updates": [
    {{"action": "new|fulfilled|broken|expired", "description": "commitment content", "parties": ["names"], "deadline_week": -1, "importance": "critical|normal|minor"}}
  ],
  "causal_updates": [
    {{"action": "new|resolved", "cause": "triggering event", "expected_consequence": "expected consequence", "characters": ["names"]}}
  ]
}}

[Event conclusion rules]
- true: the event reached a natural conclusion with clear results and no major suspense
- false: unresolved conflict / consequences not yet shown / event interrupted / clear suspense / major relationship change not settled
- Core test: after reading, would the reader naturally ask "and then?"

[Extraction rules]
- Storylines: add "new" for unresolved important events, "resolved" for closed ones, "continues" for ongoing ones; empty array for ordinary daily events
- Facts: only important facts that affect future stories
- Foreshadowing: at most 1-2 per round, only elements with echo potential
- Habits: only narratively valuable habits, protagonist and NPCs alike
- Location/career/commitment/causal: only explicitly stated changes, no speculation
- {_LOCATION_RULES_EN}
- Empty arrays when nothing changed"""
