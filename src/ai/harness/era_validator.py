"""时代一致性验证器。

检测故事文本中是否包含与设定时代背景不符的元素，
防止古代背景出现现代物品/概念（如"星巴克"、"手机"等）。
"""

import logging
import re
from typing import Tuple

logger = logging.getLogger(__name__)

# 古代背景中不应出现的现代元素关键词
_ANCIENT_FORBIDDEN_MODERN = [
    # 现代科技/物品
    "手机",
    "电脑",
    "笔记本",
    "平板",
    "互联网",
    "计算机",
    "电视",
    "冰箱",
    "空调",
    "电暖器",
    "洗衣机",
    "微波炉",
    "电梯",
    "汽车",
    "摩托车",
    "自行车",
    "火车",
    "飞机",
    "地铁",
    "公交",
    "出租车",
    "滴滴",
    "高铁",
    "相机",
    "照片",
    "录像",
    "视频",
    "直播",
    "短视频",
    "抖音",
    "快手",
    # 现代品牌/商业
    "星巴克",
    "麦当劳",
    "肯德基",
    "必胜客",
    "汉堡王",
    "可口可乐",
    "百事",
    "耐克",
    "阿迪达斯",
    "优衣库",
    "ZARA",
    "H&M",
    # Bare 苹果/小米 are also ordinary historical foods. Devices are covered
    # by 手机/电脑 above; only unambiguous company names belong here.
    "苹果公司",
    "华为",
    "小米公司",
    "淘宝",
    "京东",
    "拼多多",
    "亚马逊",
    "外卖",
    "快递",
    "顺丰",
    "美团",
    "支付宝",
    "微信",
    "微博",
    "小红书",
    "知乎",
    "B站",
    "哔哩哔哩",
    # 现代概念
    "二维码",
    "扫码",
    "刷卡",
    "扫码支付",
    "移动支付",
    "数字货币",
    "比特币",
    "人工智能",
    "机器人",
    "无人机",
    "元宇宙",
    # 现代服饰
    "牛仔裤",
    "T恤",
    "卫衣",
    "西装",
    "领带",
    "皮鞋",
    "运动鞋",
    "帆布鞋",
    "毛呢大衣",
    "羽绒服",
    "风衣",
    "连衣裙",
    "丝袜",
    "高跟鞋",
    # 现代建筑/设施
    "摩天大楼",
    "玻璃幕墙",
    "中央空调",
    "LED",
    "霓虹灯",
    "高速公路",
    "公路",
    "立交桥",
    "停车场",
    "加油站",
    "收费站",
    # 西式现代元素（古代中国不应出现）
    "咖啡",
    "拿铁",
    "卡布奇诺",
    "摩卡",
    "espresso",
    "latte",
    "cappuccino",
    "披萨",
    "汉堡",
    "热狗",
    "三明治",
    "沙拉",
    "牛排",
    "意大利面",
    "巧克力",
    "冰淇淋",
    "小餐馆",
    "蛋糕",
    "面包",
    "吐司",
    "可颂",
    "威士忌",
    "伏特加",
    "红酒",
    "香槟",
    "鸡尾酒",
    # 其他
    "塑料",
    "塑料袋",
    "塑料瓶",
    "一次性",
    "GPS",
    "导航",
    "定位",
    "卫星",
]

_HISTORICAL_ERA = re.compile(
    r"^[唐宋元明清汉秦周晋隋]$|[唐宋元明清汉秦周晋隋](?:朝|代|王朝|时期|年间|中叶|初期|晚期)"
    r"|[唐宋元明清汉秦晋隋][初末]|大[唐宋元明清汉秦周晋隋]|[东西][周汉晋]|两[汉晋]|两周时期|[南北两]宋"
    r"|先秦|秦汉|汉魏|魏晋|隋唐|唐宋|宋元|元明|明清|盛唐|晚唐|晚清"
    r"|[唐宋元明清汉秦周晋隋][\u4e00-\u9fff]{2}(?:年间|年号|[元一二三四五六七八九十百0-9]+年)"
    r"|春秋|战国|三国|五代|十国|南北朝|上古|远古|古代|中世纪"
    r"|\b(?:medieval|ancient|historic(?:al)?|dynasty)\b",
    re.IGNORECASE,
)

_MODERN_FORBIDDEN_HISTORICAL = [
    "长安",
    "洛阳",
    "汴京",
    "临安",
    "唐朝",
    "宋朝",
    "元朝",
    "明朝",
    "清朝",
    "大唐",
    "南宋",
    "北宋",
    "郎君",
    "娘子",
    "将作监",
    "科举",
    "客栈",
    "茶楼",
    "木坊",
    "银两",
    "铜钱",
    "三百文",
    "贯钱",
    "文钱",
    "绢帛",
    "胡商",
    "西市",
    "东市",
]

# The vocabulary only raises advisories. Confirm a contradiction independently
# with a distinct invention, a device in use or a concrete transaction.
_DEVICE_USE = re.compile(
    r"(?:小米|苹果|智能|照|数码|胶片|单反|[一两三几这那]台|[一两这那]部|拿出|掏出|举起|放下|打开|关掉|开启|把)"
    r"(?:了)?(相机|手机|电脑|空调)"
    r"|(?:苹果|小米|智能|[一两三几这那]台)(平板)(?=[，。！？，、\s]|$)"
    r"|(?:用|通过)(手机)(?=[^，。！？\n]{0,12}(?:电话|短信|视频|拍照|消息))"
    r"|(相机)(?=拍|镜头|快门|旁|[^。！？，\n]{0,5}(?:变焦|保修|退货|托运))"
    r"|(手机|平板|电脑)(?=屏幕|铃声|响|拍照|亮起|刷|电脑|发消息)"
    r"|(?:调低|调高|开|关)(?:了)?(空调)(?=[，。！？]|$)"
)
_ONLINE = re.compile(
    r"(?:打开|登录|浏览|下载|刷)(?:了)?(京东|滴滴|快手|知乎|微信|微博|淘宝|美团|抖音)"
    r"|(京东|滴滴|快手|知乎|微信|微博|淘宝|美团|抖音)(?=上写|下单|购物|路由器|提问|打车|叫(?:了辆)?车|的包裹|支付)"
    r"|(百事)(?=可乐|的瓶盖)|(?:杯|喝了|喝完了)(拿铁)"
)
_PRODUCTS = re.compile(
    r"(互联网|计算机|洗衣机|微波炉|电暖器|摩托车|出租车|自行车|高铁列车|"
    r"星巴克|麦当劳|肯德基|必胜客|汉堡王|可口可乐|阿迪达斯|优衣库|苹果公司|小米公司|拼多多|支付宝|"
    r"二维码|扫码支付|刷卡|移动支付|数字货币|比特币|人工智能|机器人|无人机|元宇宙|"
    r"牛仔裤|羽绒服|运动鞋|摩天大楼|霓虹灯|高速公路|立交桥|加油站|咖啡|巧克力|塑料瓶|塑料袋)"
    r"|(?:乘坐|登上|开着|搭乘|坐上|坐|乘|开|进了|驶来)(?:了)?(?:一辆|一架|一列)?"
    r"(汽车|飞机|火车|地铁|公交|高铁|电梯)"
    r"|(?<![A-Za-z])(?:(?:mini|micro|AMO|O|Q)(LED)s?|(LED)s?(?=灯|屏|显示|[ -](?i:lamp|screen|light|panel)|[.,!;]|$)|(GPS)|((?i:latte|cappuccino|espresso))s?)(?![A-Za-z])"
    r"|\b((?i:smartphone|mobile phone|laptop|digital camera|credit card|smartwatch))\b"
)
_HISTORICAL_ACTION = re.compile(
    r"(?:付|给|收下|掏出|花|值|用|找回|换了|价钱是)(?:了|出|给)?(?:那|这)?"
    r"(?:[一二两三四五六七八九十百千万几\d]+[枚串文锭两贯]?)?(铜钱|银两|贯钱|文钱)"
    r"|(铜钱|银两|文钱)(?=便能买|就能买|买了|买下|结账|付账)"
    r"|(?:官拜|入职|奉旨前往)(将作监)|(?:参加|赴京应|进京赶)(科举)"
    r"|(?:策马|骑马|奉旨)(?:进了|赶往|奔赴|抵达)(长安|洛阳|汴京|临安)"
)
_IMPLANT = re.compile(r"(?:植入|接入|装上|更换)(?:了)?(?:新的)?(神经接口|义体|黑客义体)")
# A generic name or an isolated device such as 电子眼 is weak evidence.
_FRANCHISE = re.compile(
    r"(荒坂集团|Cyberpunk 2077|Arasaka|维克多·威克托|强尼·银手|Johnny Silverhand)"
    r"|(?:走进|进入|前往|抵达)(夜之城|Night City)", re.I
)


def _evidence(
    text: str, terms: list[str], *patterns: re.Pattern[str]
) -> tuple[list[str], list[tuple[int, int]], bool]:
    """Keep exact positions so an earlier ambiguous occurrence stays intact."""
    spans = {}
    for pattern in patterns:
        for match in pattern.finditer(text):
            group = match.lastindex
            if group:
                token = match[group]
                if token.lower() in {"latte", "espresso", "cappuccino"}:
                    token = token.lower()
                spans[match.span(group)] = token
    ambiguous = any(
        match.span() not in spans
        for term in terms if term.isascii() or term in text
        for match in re.finditer(re.escape(term), text, re.I)
    )
    return list(dict.fromkeys(spans.values())), sorted(spans), ambiguous


_EXTERNAL_CYBERPUNK_IP_TERMS = [
    "夜之城",
    "荒坂集团",
    "荒坂",
    "Cyberpunk 2077",
    "Night City",
    "Arasaka",
    "Viktor",
    "维克多·威克托",
    "强尼·银手",
    "Johnny Silverhand",
]

_MODERN_FORBIDDEN_UNREQUESTED_CYBERPUNK = [
    *_EXTERNAL_CYBERPUNK_IP_TERMS,
    "赛博朋克",
    "义体",
    "机械义肢",
    "电子眼",
    "神经接口",
    "黑客义体",
    "霓虹废土",
    "反乌托邦公司战争",
]


def _is_explicit_cyberpunk_context(era: str, era_type: str) -> bool:
    text = f"{era} {era_type}".lower()
    return (
        era_type == "cyberpunk"
        or "赛博朋克" in text
        or "cyberpunk" in text
    )


def validate_era_consistency(story_text: str, context: dict) -> Tuple[bool, str, dict]:
    """检查故事文本是否与设定的时代背景一致。

    Args:
        story_text: 生成的故事文本
        context: 包含 era（时代）和 era_type（类型）的上下文

    Returns:
        (是否通过, 失败证据, 详细信息)
    """
    era = context.get("era", "")
    era_type = context.get("era_type", "")

    cyberpunk = _is_explicit_cyberpunk_context(era, era_type)
    modern = era_type == "modern" or (
        era_type != "ancient" and any(word in era for word in ("现代", "当代", "未来"))
    )
    if cyberpunk or modern:
        era_type = "cyberpunk" if cyberpunk else "modern"
        terms = _EXTERNAL_CYBERPUNK_IP_TERMS if cyberpunk else _MODERN_FORBIDDEN_UNREQUESTED_CYBERPUNK
        patterns = (_FRANCHISE,) if cyberpunk else (_FRANCHISE, _IMPLANT)
        ip, spans, ambiguous = _evidence(story_text, terms, *patterns)
        details = {"era": era, "era_type": era_type, "checked_keywords": len(terms)}
        if not cyberpunk:
            historical, old_spans, mention = _evidence(
                story_text, _MODERN_FORBIDDEN_HISTORICAL, _HISTORICAL_ACTION
            )
            ambiguous |= mention
            details["checked_keywords"] += len(_MODERN_FORBIDDEN_HISTORICAL)
            if historical:
                return False, f"现代背景检测到古代/前现代漂移: {', '.join(historical[:5])}", {
                    **details, "found_historical": historical, "ambiguous": ambiguous,
                    "spans": sorted(old_spans + spans),
                }
        if ip:
            label = "检测到外部赛博朋克IP漂移" if cyberpunk else "现代现实主义背景检测到未请求的赛博朋克/外部IP漂移"
            return False, f"{label}: {', '.join(ip[:5])}", {
                **details, "found_cyberpunk_ip": ip, "ambiguous": ambiguous, "spans": spans,
            }
        return True, "", {**details, "ambiguous": ambiguous}

    # Bare dynasty characters also occur in names, prices and ordinary prose.
    # Keep standalone labels, dynasty terms and regnal dates such as 明永乐十九年.
    is_ancient = era_type == "ancient" or bool(_HISTORICAL_ERA.search(era.strip()))

    if not is_ancient:
        return (
            True,
            "",
            {"skipped": True, "reason": f"era '{era}' not recognized as ancient"},
        )

    found_modern, spans, ambiguous = _evidence(
        story_text, _ANCIENT_FORBIDDEN_MODERN, _DEVICE_USE, _ONLINE, _PRODUCTS,
    )
    if found_modern:
        evidence = f"检测到现代元素: {', '.join(found_modern[:5])}"
        return False, evidence, {
            "found_modern": found_modern, "spans": spans, "ambiguous": ambiguous,
            "era": era, "era_type": era_type,
        }
    return True, "", {
        "era": era, "checked_keywords": len(_ANCIENT_FORBIDDEN_MODERN), "ambiguous": ambiguous,
    }
