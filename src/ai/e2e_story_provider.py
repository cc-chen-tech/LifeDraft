"""Deterministic narrative responses used only by the browser E2E runtime."""

from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

from src.ai.budgets import NarrativeBudget, measure_narrative_length
from src.ai.system_prompts import OPTION_GENERATOR_EN, OPTION_GENERATOR_ZH
from src.ai.system_prompts import SCHEDULED_EVENT_EN, SCHEDULED_EVENT_ZH
from src.ai.system_prompts import STORY_CHAPTER_ZH, STORY_NOVELIST_EN, STORY_NOVELIST_ZH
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

_FERRY_CHOICE_ZH = (
    "我把票根按日期排开，找到父亲失踪那一天的存根。周叔伸手要替我扶住箱子，"
    "却把指尖压在最后一张票上。我请他松手，木板下面又响了一声。\n\n"
    "“底板是活的？”我问。周叔没答话，把一枚五分硬币放在我手心里。"
    "硬币的边沿卡进螺丝的槽口，我拧了半圈，底板就翘了起来。\n\n"
    "底下压着另一张船票。两张票的号码相同，日期却差了七年。我把票举到灯下，"
    "对着光慢慢挪动它们。周叔关了灯，又拉开窗帘。河心一盏小灯正朝岸边移来。"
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


# Keep the original opening for history detection. Each long scene reaches the
# same decision as its shorter edition, with no cuts midway through the action.
_LONG_DAILY_ZH = (
    _DAILY_PARAGRAPHS_ZH[0],
    "争执是从一根空出来的竹竿开始的。院里搭了两排晒架，早晨挂上去的白布还滴着水，横在门外的那根竿子已经给人抬到了墙边。守门的老人指着门槛上新添的几道青印，说外头晾的那匹蓝布把白布蹭坏了，赶在天黑以前，总得有人认下这笔损失。",
    "白布从竿头垂到地上，末端卷着，像一截没铺平的雪。主角揭开最外面一层，里面果然也有青。有两处浅得几乎看不见，最深的一道却有小指那么宽。原本蹲在墙边收线的妇人一见那颜色，便站了起来，手里的木梭掉在石板上，弹了两下。",
    "“早上是我把布搭出去的。”妇人把木梭捡起来，往袖里一塞，“可那时竿底下连个人影也没有。等我回来，竿子已经进了门。谁抱着湿布过了门槛，得问守在门口的人。”",
    "老人听了这话，腾地把门推开。两扇门开到尽头，吃住了挂白布的绳，晒架一歪，那匹带印的布眼看就要落进墙边的污水里。主角抢上一步，托住下坠的一头。粗糙的竹节从掌心一路划过去，夹在布卷里的一枚小木片落了下来。",
    "木片上有一道浅槽，两头发亮，槽里嵌着几缕蓝绒。主角刚把它放在门槛上，老人忽然不说话了。他蹲下身，从衣襟里摸出另一片，挨着摆好。两片合起来恰是一副夹布的木夹，连边上磕掉的一小块也对得上。他先前说，白布从挂上去就没动过。",
    "院里静了一会儿，远处传来一声吆喝，紧跟着是车轮磕过石缝的声响。老人这才承认，晌午有人要从门前过，他曾解开绳子，把白布往里收了一尺。那时的一副木夹少了半边，他怕赔，便捡了片差不多的顶上去。至于少的那一半，找遍脚底也没瞧见。",
    "妇人把手一摊，伸到主角跟前。虎口上纹着洗不掉的蓝，指尖却是白的。她说这匹布已经过了好几遍水，颜色没那么容易掉。说着便从自己袖口拆下一寸白边，向门口走去，要当着大伙的面在蓝布上搓一搓。",
    "“等一等。”主角把那截白边拦了下来。靠近布头的地方缀着两针红线，跟白布上收边的针脚一模一样。撒在地上的木夹有干有湿，谁也说不清哪只夹过哪匹布。拿一截先前可能已经染过色的布去试，怕是又要添一场口角。",
    "主角解下自己束头发的素带，先摊开给两人看，再撕作两截。妇人将一截浸了清水，压在蓝布里层，主角把另一截压在沾过雨水的竿头。过了片刻，两截素带一齐揭起来。贴在蓝布上的那截仍旧雪白，竿头那截却多了一枚青黑的月牙。",
    "老人忙把竿子翻过来。竹皮上绕着细密的旧绳印，雨水积在绳印里，一经翻动，便顺着竹节往下淌。妇人伸手去接，接了满掌的蓝。她抬头望了一眼院门，声音低了下来。那根竿子昨晚还搁在巷口的老树底下，谁把它挪到门前来的？",
    "这回没人抢着答话。院外又有车铃响，来取白布的人到了。车上早铺好干净的草席，车夫把绳套一扔，进门先数布，再挨匹看布角。看到青印，他抽出一匹，摊在地上量了量，摇了摇头。交去的布得整幅裁开，单把坏的地方剪去，剩下的便不够做一件了。",
    "布角各缝着一排针脚，一针记一匹。车夫数到第六匹时，隔着布把手掌举起来，透光的地方露出一抹浅青。他把那匹布放到一边，重数了一遍。最后三匹全是反着卷的，印子藏在最里头。要照先前那样只检外面，连他也差点给瞒了过去。",
    "一共八匹，三匹沾了青。车夫只肯装走余下的五匹，日落前若凑不齐数，明天还得另雇一趟车。妇人攥着那截白边，提出先把家里留着的三匹拿来顶。老人松了一口气，主角却看见她说完这话，下意识地摸了摸空下去的袖口。",
    "木梭又落在了门槛边。方才接水时，她把它搁下了。主角弯腰去捡，发现木梭下面也有一道细细的青线。循着青线往外看，门边石缝里断断续续亮着几星水光，一直通到巷口。车夫已经把一只脚搁上车辕，听说有另三匹好布，便指了指斜对面的屋檐，答应等到日头落过檐角。",
    "妇人赶回家去取布，主角和老人抬着空竿往巷口走。竿子比看上去沉，走得快了，里头便传出闷闷的水响。到了树下，老人照着平日的样子把竿尾往墙上一靠，竿头在地上打了个滑，正巧滚进树根旁一块扁石的凹处，稳稳停了下来。",
    "石面有两道弧形的浅痕，一头宽，一头窄。主角把带子绕着竿头比了一圈，宽的那道正好够放这根竿子，窄的一道却还差一截。再往下探，竿头抵着的地方竟然是空的。老人拿鞋尖碰了碰，石头底下传来一声脆响，像是有只小碗给碰裂了。",
    "从墙脚滚出一枚竹塞。它先是打了个圈，接着便给水冲得直往巷子里跑。主角追过去，一脚踩住，回头却见一股青水从竿尾的小孔里涌出来，顺着墙脚淌进浅沟。老人赶紧把竿子竖起，还是迟了一步。树下积了水，原本清楚的两道浅痕一下子模糊了。",
    "竹塞拿在手里，凑近了能闻到一股草叶发酸的味道。塞子上缠着半截细线，线头散开来，沾着墨蓝的泥。老人说巷尾有人拿空竹筒盛染布剩下的水，竹筒搁得矮，孩子跑过去容易踢翻，常用绳子拴在石头上。说着说着，他忽然停住了。",
    "“晌午那趟车，车上也有这样的竹筒。”老人把手举到肩头，比出一个高度，“车轮陷在转角，我帮着推了一把。车过去，地上剩了根竿子，我当是咱们的，就顺手带回院里了。”",
    "这句话来得太晚。等两人抬着竿子赶回去，门前的车已经走了。墙边放着三匹带印的白布，布上压了一只小小的包袱。妇人坐在空晒架底下理线，那团线早就理顺了，她仍旧一圈一圈往手腕上绕，直到手指勒得发白。",
    "车辙旁搁着一小片碎瓦，瓦上有两排新划的道道。车夫取走了几匹，妇人便用石子划上几道。头一排五道，挤得密密的。第二排的三道离得远，末尾一道直拖到瓦边，划得那样深，连瓦底也裂开了一条细缝。",
    "她拿出来垫用的三匹布，原是替人织的，明早便要交。车夫怕误了时辰，装上就走，连话都没给她留一句。老人张了张嘴，想把刚才那番话再讲一遍。妇人将包袱打开，露出里面半把洗净的皂角，轻声问：“趁着天还亮，谁肯帮我洗一匹试试？”",
    "院里很快又响起了捣衣声。主角一手扯住布边，一手拿木杵轻轻敲，隔一阵便停下来让妇人看颜色。浅的地方洗过两遍就褪了，最深的那道反倒向两头洇开。妇人喊了声停，把湿淋淋的布从水里捞出来。再洗下去，连这匹布原先的模样也留不住了。",
    "好在另外两匹还干着。老人腾出平日睡觉用的木板，把布展平，拿干净的纸垫在下面。纸刚塞到第二层，他的手便顿住了。青印从布的背面透过来，分明是一道宽，一道窄，恰好跟树下石头上的两道痕迹相仿。方才那根竿子，只能压出其中一道。",
    "主角把竹塞和断线包在素带里，又找来一根干草，折出两道青印相隔的宽度。老人说愿意把自己拾竿子的经过告诉来收布的人，话到嘴边却问，能不能先替他作个证，说三匹布都是那根竹竿弄坏的。妇人抬眼望来，这一次，她没有催着谁开口。",
    "院门外起了风，老树上的叶子一片片翻出浅白的背面。主角手心里夹着那根细草，想起树下的石头，还想起老人提过的转角。要是等一场雨下来，今日瞧见的东西怕要换了模样。可若此刻径直走开，院里这两个人又该怎么答复明早来取布的人？",
)

_LONG_FOLLOWUP_ZH = (
    *_FOLLOWUP_PARAGRAPHS_ZH,
    "主角从袖里取出昨晚折过的干草。草梗给压扁了，两个折痕还在。照着折痕往石头上一放，两端刚好落进泥里。昨日瞧去分明是一宽一窄，今天这两道印子怎么竟像一个模子刻出来的？主角把脸贴近地面，朝着亮处细看，才看见水底下还伏着一片灰白的东西。",
    "一滴水从叶尖落下去，水面晃了晃，那片灰白也跟着晃。待到涟漪散尽，石头上浮起薄薄一层皮，边沿卷着，像是竹子刮下来的。它刚巧把较宽的那道浅痕遮住了一半。方才若顺手把泥刮净，这层东西早就跟烂叶一道给扔了。",
    "主角折了片厚叶，把浮起来的薄皮接住。叶子刚抬到眼前，身后有人喊了一声，吓得手腕一颤。那片薄皮滑过指缝，贴到了衣襟上。一只满载的独轮车紧擦着树根碾过去，车夫回头说了句借过，轮子带起的泥星已经溅了半身。",
    "车轮留下的深沟恰好通到墙脚。树根下那一汪水有了去处，顺着车辙流得飞快。主角顾不上擦脸，忙蹲下去看石缝里那个小结。水一退，细线便给抽得笔直，原先藏在泥里的一截也露了出来，横过石头底下，另一头一直伸到墙根。",
    "这时院里的老人赶来了，怀里抱着个小包。他昨夜守着两匹干布没敢合眼，天一亮又把屋里所有的木夹翻了出来。足足十六只，缺了边的那只也用细绳重新捆好了。老人一股脑儿倒在手巾上，拣出最旧的两只，请主角看夹口。",
    "每只夹口都有两道齿，一道长，一道短。齿尖浸透了青色，咬合起来，正好能夹住一层布。老人昨夜拿它们夹了张湿纸，早晨一看，纸上也留下了一宽一窄两道印。他把那张纸叠得方方正正，一路揣在怀里，这会儿摊开，纸还是温的。",
    "“这么说，是夹子闯的祸？”老人带来的纸贴到草梗上，短齿落在折痕以内，长齿却差了半个指头。主角把纸转过来，又比一次。老人慢慢收起笑容，两根手指捏着纸角，像是再使一点劲，便能让那道浅青色的齿印往前走一段。",
    "一阵风揭起主角的衣襟，先前粘在上头的薄皮干了，露出背面一排细密的纹路。老人伸手一捻，忽然叫了起来。这哪里是什么竹皮，分明是布边拆下来的衬纸。旧布卷得松，怕两头散开，有人就把纸叠成窄条，糊在布头上再拿线缚紧。",
    "主角记得，昨天晾着的白布全是新织的，收边缝着红线。妇人那匹蓝布却已经过了几遍水，纸糊上去也该烂了。老人听罢，扶着树干慢慢站直，掸了掸膝上的泥，朝院里努了努嘴。妇人正打巷子那头跑来，手里举着一条雪白的东西。",
    "她忙着往前赶，到了跟前反倒说不出话。好容易喘匀了气，她把手里那条白布交给主角。昨夜洗过的那匹，晾到早晨，最深的青印旁边竟显出一排小孔。她沿着小孔抽开两根纱，纱上挂着的，正是几片又薄又脆的纸屑。",
    "三个人把两处寻来的纸屑拼在一块。纸的颜色相近，撕口却无论如何也合不上。妇人有些失望，转身要走，忽然又弯下腰来，把夹子底下那块手巾抽了出来。她把手巾铺在背阴处，抖开白布，衬着深色的底子，布上的小孔便清清楚楚露了出来。",
    "主角把干草递过去。妇人没接，把白布交到老人手里，让他把昨日捡回去的竹竿拿来。老人踌躇了一会儿，说竿子已经给劈开了。天刚亮时，他想看看里面究竟藏了多少青水，一刀下去，才发现竹节里塞着一卷湿透的旧布。怕再惹出麻烦，他把两片竹子和旧布都留在了院中。",
    "“又怕。”妇人低声说。她把白布从老人手中抽了回来。老人垂着头，从小包底下掏出一小截弯曲的竹片，放在石头旁边。竹片上穿着一排孔，孔眼四周密密地绕过线，有几股已经磨断，余下的青丝一头粗，一头细，跟那枚竹塞上缠着的倒是一般模样。",
    "巷子里突然热闹起来。几个人抬着一张长凳过来，说转角那边路窄，得先把凳子搁在树下歇歇脚。主角请他们挪开一点，领头的人看看地上那根线，又看看老人手里的竹片，问他们是不是在找昨日翻落的东西。",
    "还没来得及问清，那人已经被同伴催走了。临过转角，那人回过头来，远远地喊了一句，说推车的过一会儿还得从这边回来。妇人却不能再等了。约好来收布的人已到了院门口，她得把三匹布的去处当面说清。老人抱起木夹，赶了几步，跟她一起回去。",
    "剩下主角守在树下。石缝里的水快干了，那根细线松松垂了下来，墙脚的一端眼看又要缩回泥里。转角处隐约传来车轮的响声，听不出是朝这里来，还是往远处去。昨夜折过的干草在手心断成两截，光靠记性，恐怕很难再把两道印子原来的位置说准。",
)


def _daily_story_zh(budget: NarrativeBudget, *, followup: bool = False) -> str:
    source = _FOLLOWUP_PARAGRAPHS_ZH if followup else _DAILY_PARAGRAPHS_ZH
    ending = _FOLLOWUP_END_ZH if followup else _DAILY_END_ZH
    candidates = [source[:count] for count in range(1, len(source) + 1)]
    candidates.append(_LONG_FOLLOWUP_ZH if followup else _LONG_DAILY_ZH)
    for paragraphs in candidates:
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


def _ferry_fixture(user_prompt: str) -> Optional[str]:
    """Match only the three chapters of the original PDF used by Playwright."""
    data = json.loads(user_prompt)
    sections = data.get("sections")
    if sections:
        if ([row["title"] for row in sections] != ["第一章 最后一班", "第二章 缺角", "第三章 失物"]
                or not sections[-1]["text"].endswith("明早八点要是有人来收钥匙，")):
            return None
        return json.dumps({
            "notes": [{"id": row["id"], "summary": row["title"], "end": row["text"][-14:]} for row in sections],
            "profile": {
                "player_name": "阿禾", "life_vision": "追查父亲的下落", "perspective": "first",
                "gender": "女", "occupation": "售票员", "appearance": "灰蓝外套", "family": "父亲失踪",
                "story_origin": {"start_date": "2004-06-19", "starting_age": 26, "era_description": "小镇",
                                 "life_stage_description": "成年", "world_context": "渡口即将拆除"},
                "world": {"world_description": "回水渡的最后一夜", "technology_level": "纸票", "economy": "客运",
                          "social_system": "轮班"},
                "traits": {"traits_description": "售票仔细", "personality": "念旧", "abilities": "认票",
                           "strengths": "细致", "weaknesses": "迟疑", "interests": "旧物"},
                "people": [{"name": "周叔", "role": "交接人", "relationship": "同事", "personality": "周到",
                            "background": "提醒交接", "appearance": "黑胶鞋", "family": False}],
                "places": [{"name": "回水渡", "description": "河岸边的老渡口"}], "items": [],
                "memory": "父亲失踪七年", "threads": "船票上的名字", "scene": "周叔在闸外", "style": "细腻",
            },
        }, ensure_ascii=False)
    if data.get("profile", {}).get("player_name") != "阿禾" or "收钥匙，" not in data.get("carry", ""):
        return None
    return json.dumps({
        "text": "先看他鞋尖上的补丁。”我蹲下身，闸外的人却把脚往后缩了缩。\n\n木箱里传来一声轻响。"
                "我把手电换到左手，腾出右手去摸钉头，摸到的却是一块还带着热气的橘子皮。"
                "周叔说他装箱时，里头只有票根和一件旧雨衣。我用指甲挑开糨糊，发现封条底下还有一层。"
                "两层封条上，写的都是今晚的日期。",
        "options": [{"text": "先检查箱底的票根", "likely_choice": True, "knowledge": 1},
                    {"text": "隔着铁门让周叔再走近些", "likely_choice": False, "energy": -1}],
    }, ensure_ascii=False)


def _ferry_day_two(budget: NarrativeBudget) -> str:
    first = (
        "我把票根按日期排开。周叔拿来一盏旧台灯，照着木箱的底板。台灯的底座还压着一张船票，"
        "纸边缺了一角，正对着木板上一个浅浅的凹痕。我抬头看他，他却把灯往旁边挪了挪。"
        "第二道刻痕显出来了，正好嵌在第一道的缺口里。我把手里的半张票对上去，两个号码拼在一起，"
        "竟是父亲离家那天的日期。"
    )
    return _daily_story_zh(budget).replace(_DAILY_PARAGRAPHS_ZH[0], first, 1)


def deterministic_e2e_response(
    system_prompt: str,
    *,
    user_prompt: str = "",
    narrative_budget: Optional[NarrativeBudget] = None,
) -> Optional[str]:
    """Return a contract-valid response only in E2E narrative mode."""
    if os.getenv("E2E_DETERMINISTIC_STORY") != "1":
        return None
    if system_prompt.startswith("你在处理一部小说。"):
        return _ferry_fixture(user_prompt)
    if (system_prompt.startswith(STORY_CONTINUATION_ZH.replace("第三人称", "第一人称"))
            and "第三人称" not in user_prompt
            and all(t in user_prompt for t in ("沿用原故事的第一人称", "先检查箱底的票根", "明早八点"))):
        return _FERRY_CHOICE_ZH
    if (narrative_budget is not None and "旁白使用第一人称" in system_prompt
            and "第三人称" not in user_prompt and "第三人称" not in system_prompt
            and all(token in user_prompt for token in ("沿用原故事的第一人称", "父亲失踪七年", "先检查箱底的票根"))):
        return _ferry_day_two(narrative_budget)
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
            and (candidate.strip() == _FERRY_CHOICE_ZH or any(
                candidate.strip()
                == _daily_story_zh(narrative_budget, followup=followup)
                for followup in (False, True)
            ) or candidate.strip() == _ferry_day_two(narrative_budget))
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
    if system_prompt.startswith((STORY_NOVELIST_ZH, STORY_CHAPTER_ZH)):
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
