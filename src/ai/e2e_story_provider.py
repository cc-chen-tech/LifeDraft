"""Deterministic narrative responses used only by the browser E2E runtime."""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

from src.ai.budgets import NarrativeBudget, measure_narrative_length
from src.ai.system_prompts import OPTION_GENERATOR_EN, OPTION_GENERATOR_ZH
from src.ai.system_prompts import SCHEDULED_EVENT_EN, SCHEDULED_EVENT_ZH
from src.ai.system_prompts import STORY_NOVELIST_EN, STORY_NOVELIST_ZH
from src.ai.system_prompts import STORY_CONTINUATION_EN, STORY_CONTINUATION_ZH
from src.ai.system_prompts import CONSISTENCY_VALIDATOR_ZH

_E2E_STORY_ZH = (
    "清晨的会议室里，主角把昨夜整理的访谈记录摊在桌上。投影幕上的数据并不漂亮，"
    "但其中一条用户反馈反复提到交付节奏与真实需求脱节。窗外的雨声压低了楼层里的杂音，"
    "同事们陆续坐下，等待主角说明下一步。主角没有急着替团队下结论，而是把三处相互矛盾的"
    "记录标在白板上，说明必须先核对来源，才能决定是否调整明早的汇报。有人建议立刻删去"
    "风险最大的页面，另一个人则担心这样会掩盖真正的问题。主角看着时间表，意识到今晚前"
    "必须给出一个经得起追问的方案。会议结束时，桌上留下待核对的纪要、需要补齐的数据，"
    "以及一项仍未解决的分歧。午后，主角独自回到工位，把访谈原文与产品日志逐条对照。"
    "一处看似普通的时间差终于解释了两组数据为何相反，也让原本模糊的风险有了清晰边界。"
    "主角将发现写进新的纪要，决定在明早汇报前请团队确认这项证据是否足以支持调整。"
)

_E2E_STORY_EN = (
    "In the morning meeting room, the protagonist spread interview notes "
    "across the table. A pattern in the feedback showed that the delivery "
    "schedule no longer matched the users' real needs. Rather than forcing "
    "a conclusion, the protagonist marked three conflicting records on the "
    "whiteboard and explained that the sources had to be checked before the "
    "next briefing. The team left with a clear risk to examine, missing data, "
    "one decision that still needed evidence."
)

_E2E_CONTINUATION_ZH = (
    "主角没有立刻把风险写成结论，而是先把会议纪要中的时间点、访谈原文和产品日志并排核对。"
    "傍晚前，原本相互矛盾的记录逐渐指向同一个遗漏的交接环节。主角请同事确认关键证据，"
    "再把尚未确定的部分标注为待验证，而不是仓促承诺结果。离开办公室时，明早汇报的重点"
    "已经清晰：说明发现了什么、还缺什么，以及团队需要共同决定的下一步。回家的路上，"
    "主角重新读了一遍纪要，确认没有把推测当作事实，也为第二天可能出现的追问准备了依据。"
)

_E2E_CONTINUATION_EN = (
    "The protagonist did not turn the risk into a conclusion immediately. "
    "The meeting notes, interview transcript, and product logs were checked "
    "side by side. By evening, the conflicting records pointed to one missing "
    "handoff. The next briefing would cover the evidence, the gap, and the "
    "decision the team still shared."
)

_E2E_OPTIONS_ZH = {
    "options": [
        {
            "text": "核对会议纪要中的风险点",
            "effects": {"energy": -6, "knowledge": 8, "mood": 0, "wealth": 0},
        },
        {
            "text": "约同事复盘分歧的依据",
            "effects": {"energy": -5, "knowledge": 5, "mood": 3, "wealth": 0},
        },
        {
            "text": "先补齐明早汇报的数据",
            "effects": {"energy": -7, "knowledge": 7, "mood": -1, "wealth": 0},
        },
    ]
}

_E2E_OPTIONS_EN = {
    "options": [
        {
            "text": "Verify the risks in the meeting notes",
            "effects": {"energy": -6, "knowledge": 8, "mood": 0, "wealth": 0},
        },
        {
            "text": "Review the evidence behind the disagreement",
            "effects": {"energy": -5, "knowledge": 5, "mood": 3, "wealth": 0},
        },
        {
            "text": "Fill the missing data for tomorrow's briefing",
            "effects": {"energy": -7, "knowledge": 7, "mood": -1, "wealth": 0},
        },
    ]
}


# Era-neutral, unnamed-cast prose for strict daily-mode browser tests. Unlike the
# legacy short fixture, this does not introduce technology or a modern workplace
# into historical settings. The active production budget selects whole paragraphs;
# production quick, ledger and Harness validation still run unchanged.
_DAILY_PARAGRAPHS_ZH = (
    "主角把几种不同的做法逐一想过，仍没有急着作出决定。眼前的事情看似简单，仔细推敲却各有难处。先前听到的说法并不完全一致，若只挑顺耳的部分相信，很可能错过最重要的线索。主角暂且放慢动作，把能够确认的经过和仍需查证的猜测分开，提醒自己不要因为希望尽快得到答案，就把尚未发生的结果当成事实。",
    "周围渐渐安静下来，主角再次回想事情的起点。真正需要弄清楚的不是谁说得更有把握，而是哪一种说法能与已经知道的经过相互印证。有些细节乍看无关，放回原来的顺序便显出了分量。主角沿着这些细节继续思索，既不替旁人添加未说出口的承诺，也不把一时的迟疑理解成已经确定的拒绝。",
    "一阵轻微的声响打断了思绪，主角停下来，等那点动静过去。心中的着急并没有因此消失，但仓促行动的念头稍稍退后了一步。无论最后采取哪一种办法，都应当先想清楚能够承担什么，又有哪些部分不能只凭猜测推进。主角重新审视手边的事情，把眼下能做的准备与需要进一步确认的事项分别理清。",
    "几种可能的后果逐渐明朗，各自带来的麻烦却没有自动消失。直接追问能尽快得到回应，也可能使原本平和的谈话变得紧绷；暂且观察能够保留余地，却未必能及时补上缺失的线索。主角没有把任何一条路想得过分轻松，而是仔细比较它们与当前处境是否相符，试着找出一个不必靠侥幸支撑的起点。",
    "那点尚未解开的疑问仍留在心里。主角试着换一个角度，把原本笃定的判断暂时放下，重新检视那些容易被忽略的条件。事情并非只有立即答应与彻底放弃两种走向，先把问题问清也可能成为下一步。想到这里，先前混在一起的担忧开始有了区别，哪些来自真实的困难，哪些只是对未知的想象，逐渐能够辨认。",
    "主角把想说的话在心里重新整理了一遍，去掉带着指责意味的猜测，只留下确实需要解释的部分。这样做并不能保证获得满意的回答，却至少不会先把对方推到必须辩解的位置。若回应与预想不同，还应留出继续倾听的余地。眼前的线索没有增加，处理它们的方法却比刚才清楚了一些，选择也因此有了可以衡量的依据。",
    "犹豫之中，主角注意到自己总在反复考虑最不愿发生的结果。那些担心值得认真对待，却不能代替证据，更不应让尚可补救的事情提前变成定局。与其试图一次消除所有不确定，不如先确认其中最关键的一处。主角顺着这个念头继续梳理，逐渐把庞杂的顾虑收束到一个能够提出、能够等待回应的具体问题上。",
    "接下来的行动必须与已经掌握的情况相称。主角不打算用夸大的把握换取暂时安心，也不愿因为仍有疑点便放弃所有尝试。有些准备可以现在完成，有些结论则需要等到更多信息出现。将两者分开后，事情不再是一团没有边界的压力，而成为几项可以按顺序处理的困难。主角认真想过这些区别，才再次看向眼前。",
    "先前忽略的一点细节又浮现在脑海中。它不足以证明哪一种判断正确，却说明原来的解释可能还不完整。主角把这点发现放回整体经过，避免单凭一个巧合推翻其余线索。每一种解释都需要承担同样的检验，不能因为更符合自己的希望便受到优待。思路因此慢了一些，却也少了几分盲目，留下了继续追问的空间。",
    "主角最后确认了一遍能够遵守的界限：不替旁人决定，不把猜想说成经历，也不许下自己尚无把握完成的保证。这些界限不能消除眼前的分歧，却能让下一次交谈有一个清楚的起点。比起急着证明先前的判断没有错，更重要的是让接下来的行动经得起事实检验。主角的心绪逐渐安定，仍把未解决的部分如实留在心里。",
)
_DAILY_END_ZH = "主角需要在继续核对线索、先问清关键疑点和谨慎作出回应之间选择，下一步仍由这次决定展开。"


# The choice-and-reload scenario needs a distinct second chapter. Returning
# the opening again correctly trips the production duplicate-story guard.
_FOLLOWUP_PARAGRAPHS_ZH = (
    "天刚亮，主角循着昨日记下的线索，走到巷口那棵老树下。夜里落过一场雨，树根旁积着一小洼水，几片湿叶紧贴着石面。原先以为能一眼认出的刻痕，已经让泥水遮去了大半。主角蹲下来，用一截细枝挑开叶片，才发觉那道浅痕从石头的一边绕到了另一边，末端还压着一根褪色的细线。",
    "细线湿透了，轻轻一碰便要断开。主角收回手，先沿着石头四围看了一遍。靠墙的一面也有同样的痕迹，只是深浅不一，像是有人曾经把什么东西捆在这里，又匆忙解了下来。若只照昨日听来的说法推想，这处地方原该空无一物。多出来的这根线，让先前笃定的顺序有了松动。",
    "风从巷子尽头吹来，树上攒着的水珠接连落下，石面很快又湿了一层。主角折了片宽叶遮在刻痕上方，把眼前的情形同记忆里的细节挨个对照。两道痕迹之间隔了约莫一掌，宽窄正好相同。看起来像是同一次留下的，可一边已经生了薄苔，另一边却还露着新鲜的石色。",
    "主角起身退了两步，从来时的方向重新望过去。站在巷口只能看见较旧的一道，走到树后才能看清另外一道。昨日听到的两种说法，或许各自只说出了从一侧能见到的情形。想到这里，主角先把原本要问的话咽了回去，免得一开口就把自己的推测也带了进去。",
    "墙脚有一小片干燥的地方，散着几粒粗砂。主角捡起其中一粒，在掌心里轻轻捻开。砂粒的颜色与石面相近，里头却混着一点细碎的草屑。昨夜的雨水从墙上淌下来，在这片干地外绕出一道浅沟。那里先前大概有东西挡过雨，只是如今已经看不出完整的轮廓。",
    "巷子里渐渐有了脚步声。主角往旁边让开，给经过的人留出一条路。一双沾泥的鞋从水洼边踏过，溅起的泥点差一点落到细线上。方才还能从容察看的痕迹，随着来往的人越来越多，恐怕很快就会变样。主角得趁它们还在，先想好要留下哪一部分，才不至于顾此失彼。",
    "仔细回忆来路，主角想起转角处也有一块相似的石头。当时只顾着找树，没留神那块石头背后是什么样子。若两处都有相同的刻痕，就能知道这种痕迹在附近是否寻常。只是从这里走到转角再回来，总要耽搁些工夫，期间谁也说不准会有多少人从树下经过。",
    "主角又看了看盖住刻痕的叶片。细线的一端正从叶下露出来，另一端陷在石缝里，靠近缝口的地方绕着一个很小的结。只要稍微拨开浮泥，或许就能看出结是怎样打的。不过泥一旦挪动，细线原来埋得有多深，朝着哪个方向，便很难再让旁人看个明白。",
    "日光慢慢爬过墙顶，照亮了巷子里的一小段路。水洼里的倒影随着风动，主角终于看清树根和墙脚之间还有一条窄窄的空隙。站到另一头往回看，先前连在一起的两道印子分开了，中间隔着一道被草叶掩住的缺口。若想把事情说清，连观察时站在什么地方也得一并记住。",
    "远处传来开门的响动，主角将细枝搁回树根旁，默默把刚才看过的地方按顺序又过了一遍。真正能确定的只有石上的刻痕、新旧不同的颜色和那根打结的细线。至于是谁留下的，是否同昨日的事有关，都还没有足够的根据。主角不愿把旁人的一句猜测轻易当作答案。",
)
_FOLLOWUP_END_ZH = "主角得在离开前作出取舍，先记下刻痕的位置，去转角查看另一块石头，或留在树下等人来印证。"


def _daily_story_zh(budget: NarrativeBudget, *, followup: bool = False) -> str:
    source = _FOLLOWUP_PARAGRAPHS_ZH if followup else _DAILY_PARAGRAPHS_ZH
    ending = _FOLLOWUP_END_ZH if followup else _DAILY_END_ZH
    paragraphs: list[str] = []
    for paragraph in source:
        paragraphs.append(paragraph)
        story = "\n\n".join([*paragraphs, ending])
        if (
            budget.length.target_min
            <= measure_narrative_length(story, "zh")
            <= budget.length.target_max
        ):
            return story
    raise ValueError("No deterministic E2E prose fixture fits the requested budget")


def deterministic_e2e_story_origin(
    *, life_vision: str, feedback: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Return a coherent origin only for the empty-input deterministic E2E flow.

    Feedback and life vision remain model-owned so this fixture can never bypass
    their semantic or explicit date/age constraints.
    """
    if os.getenv("E2E_DETERMINISTIC_STORY") != "1":
        return None
    if life_vision.strip() or (feedback or "").strip():
        return None
    return {
        "start_date": "2026-01-01",
        "starting_age": 25,
        "era_description": "2020年代中期的现代都市",
        "life_stage_description": "正在探索职业方向与稳定生活的青年阶段",
        "world_context": "数字工具、城市工作与日常关系持续变化",
    }


def deterministic_e2e_response(
    system_prompt: str,
    *,
    user_prompt: str = "",
    narrative_budget: Optional[NarrativeBudget] = None,
) -> Optional[str]:
    """Return a contract-valid response only in E2E narrative mode."""
    if os.getenv("E2E_DETERMINISTIC_STORY") != "1":
        return None
    if system_prompt == CONSISTENCY_VALIDATOR_ZH and narrative_budget is not None:
        # Fixture for the optional model judge only, never a validator bypass.
        # Unknown/modified prose must not receive a blanket successful verdict;
        # the actual quick validator, continuity ledger and Harness still run.
        _, story_separator, story_and_constraints = user_prompt.partition(
            "【待检查的故事】\n"
        )
        candidate, constraints_separator, _ = story_and_constraints.partition(
            "\n\n【世界模型约束】"
        )
        if (
            story_separator
            and constraints_separator
            and any(
                candidate.strip()
                == _daily_story_zh(narrative_budget, followup=followup)
                for followup in (False, True)
            )
        ):
            return json.dumps({"issues": [], "should_retry": False})
        return None
    if system_prompt.startswith((SCHEDULED_EVENT_ZH, SCHEDULED_EVENT_EN)):
        zh = system_prompt.startswith(SCHEDULED_EVENT_ZH)
        story = _E2E_STORY_ZH if zh else _E2E_STORY_EN
        if zh and narrative_budget is not None and narrative_budget.length.unit == "characters":
            story = _daily_story_zh(narrative_budget)
        options = _E2E_OPTIONS_ZH if zh else _E2E_OPTIONS_EN
        return json.dumps({"event_description": story, **options}, ensure_ascii=False)
    if system_prompt.startswith(STORY_NOVELIST_ZH):
        if (
            narrative_budget is not None
            and narrative_budget.length.unit == "characters"
        ):
            return _daily_story_zh(
                narrative_budget,
                followup=(
                    f"昨日完整故事：{_DAILY_PARAGRAPHS_ZH[0]}" in user_prompt
                    or (
                        "昨日完整故事：见第1天已接受故事全文。" in user_prompt
                        and _DAILY_PARAGRAPHS_ZH[0] in user_prompt
                    )
                ),
            )
        return _E2E_STORY_ZH
    if system_prompt.startswith(STORY_NOVELIST_EN):
        return _E2E_STORY_EN
    if system_prompt.startswith(OPTION_GENERATOR_ZH):
        if _FOLLOWUP_END_ZH in user_prompt:
            choices = (
                "先记下两处刻痕的位置",
                "到转角查看另一块石头",
                "留在树下等人印证",
            )
        elif _DAILY_END_ZH in user_prompt:
            choices = (
                "继续核对尚未确认的线索",
                "先问清事情中的关键疑点",
                "谨慎回应并保留查证余地",
            )
        else:
            return json.dumps(_E2E_OPTIONS_ZH, ensure_ascii=False)
        return json.dumps(
            {
                "options": [
                    {
                        "text": text,
                        "likely_choice": index == 0,
                        "effects": {"energy": -3, "knowledge": 2},
                    }
                    for index, text in enumerate(choices)
                ]
            },
            ensure_ascii=False,
        )
    if system_prompt.startswith(OPTION_GENERATOR_EN):
        return json.dumps(_E2E_OPTIONS_EN)
    if system_prompt.startswith(STORY_CONTINUATION_ZH):
        return _E2E_CONTINUATION_ZH
    if system_prompt.startswith(STORY_CONTINUATION_EN):
        return _E2E_CONTINUATION_EN
    return None
