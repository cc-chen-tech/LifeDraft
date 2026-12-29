"""时代一致性验证器。

检测故事文本中是否包含与设定时代背景不符的元素，
防止古代背景出现现代物品/概念（如"星巴克"、"手机"等）。
"""

import logging
import re
from dataclasses import dataclass
from heapq import merge
from typing import Any, Iterator, List, Mapping, Tuple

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

# 现代背景中完全允许的关键词（用于避免误报）
_MODERN_ALLOWED = [
    "现代",
    "当代",
    "今天",
    "现在",
    "如今",
    "当下",
]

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

# Only remove a local match when checking that specific keyword. A simile
# about coins must not hide real payment, even in the same sentence.
_NON_ERA_USES = {
    "铜钱": re.compile(
        r"铜钱(?=草(?![草率])|大小的|大的)"
        r"|(?:(?<!好)像|犹如|宛如|如同|形如)(?:[一两几][枚把串撮])?"
        r"(?:(?:碾碎|压扁|磨平|生锈|锈蚀)的)?[旧古小]?铜钱"
        r"(?=$|[，。！？、；…”’]|般的|一样圆)"
    ),
    "长安": re.compile(r"(?<=[校班队店船厂院家组站馆])长安(?=排|慰|抚|静|心|全|顿|然)|北京长安街"),
    "东市": re.compile(r"(?<=[广山浦])东市(?=场)"),
    "西市": re.compile(r"(?<=[陕广山江])西市(?=场)"),
    "娘子": re.compile(r"新娘子"),
    "滴滴": re.compile(r"滴滴答答|(?<=[雨水汗血一])滴滴(?=落|淌|流|滑|滚|水|汗|血)"),
    "拿铁": re.compile(r"拿铁(?=锤|锹|钳|斧|铲|锥|剑)"),
    "手机": re.compile(r"身手机(?=敏|灵)"),
}


def _mask_ordinary(text: str, ordinary: re.Pattern[str]) -> str:
    """Mask only ordinary uses of this term, preserving original offsets."""
    return ordinary.sub(lambda match: " " * len(match.group()), text)


def _era_term_offset(text: str, term: str) -> int:
    ordinary = _NON_ERA_USES.get(term)
    offset = text.find(term)
    if ordinary is None or offset < 0:
        return offset
    return _mask_ordinary(text, ordinary).find(term)


def _has_era_term(text: str, term: str) -> bool:
    return _era_term_offset(text, term) >= 0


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


def _find_terms(text: str, terms: List[str]) -> List[str]:
    lowered = text.lower()
    found: List[str] = []
    for term in terms:
        if term in text or term.lower() in lowered:
            found.append(term)
    return found


def _is_explicit_cyberpunk_context(era: str, era_type: str) -> bool:
    text = f"{era} {era_type}".lower()
    return (
        era_type == "cyberpunk"
        or "赛博朋克" in text
        or "cyberpunk" in text
    )


def _era_domain(era: str, era_type: str) -> str:
    if _is_explicit_cyberpunk_context(era, era_type):
        return "cyberpunk"
    if era_type == "modern" or (
        era_type != "ancient" and any(word in era for word in ("现代", "当代", "未来"))
    ):
        return "modern"
    # Bare dynasty characters also occur in names, prices and ordinary prose.
    if era_type == "ancient" or _HISTORICAL_ERA.search(era.strip()):
        return "ancient"
    return ""


@dataclass(frozen=True)
class EraOccurrence:
    """One unmasked dictionary match at [start, end) in the original text."""

    term: str
    start: int
    end: int
    era_type: str


def _positions(text: str, term: str, rank: int) -> Iterator[Tuple[int, int]]:
    ordinary = _NON_ERA_USES.get(term)
    searchable = _mask_ordinary(text, ordinary) if ordinary is not None else text
    start = searchable.find(term)
    while start >= 0:
        yield start, rank
        start = searchable.find(term, start + 1)  # Include overlapping uses.


def era_occurrences(text: str, context: Mapping[str, Any]) -> Iterator[EraOccurrence]:
    """Yield ordinary era-rule evidence in text order, breaking ties by rule order.

    Only ancient/modern vocabulary is covered. Unknown or cyberpunk settings and
    drafts with separate IP or cyberpunk signals are excluded, even if a word
    from another rule masks that signal in the rejection message. An empty
    iterator is never permission to override a rejection.
    """
    domain = _era_domain(context.get("era", ""), context.get("era_type", ""))
    if domain not in ("ancient", "modern") or _find_terms(
        text, _MODERN_FORBIDDEN_UNREQUESTED_CYBERPUNK
    ):
        return
    terms = _ANCIENT_FORBIDDEN_MODERN if domain == "ancient" else _MODERN_FORBIDDEN_HISTORICAL
    streams = (_positions(text, term, i) for i, term in enumerate(terms) if term in text)
    for start, rank in merge(*streams):
        term = terms[rank]
        yield EraOccurrence(term, start, start + len(term), domain)


def validate_era_consistency(
    story_text: str, context: dict[str, Any]
) -> Tuple[bool, str, dict[str, Any]]:
    """检查故事文本是否与设定的时代背景一致。

    Args:
        story_text: 生成的故事文本
        context: 包含 era（时代）和 era_type（类型）的上下文

    Returns:
        (是否通过, 失败证据, 详细信息)
    """
    era = context.get("era", "")
    era_type = context.get("era_type", "")

    domain = _era_domain(era, era_type)
    if domain == "cyberpunk":
        found_ip = _find_terms(story_text, _EXTERNAL_CYBERPUNK_IP_TERMS)

        if found_ip:
            evidence = f"检测到外部赛博朋克IP漂移: {', '.join(found_ip[:5])}"
            return (
                False,
                evidence,
                {
                    "found_cyberpunk_ip": found_ip,
                    "era": era,
                    "era_type": "cyberpunk",
                },
            )

        return True, "", {"era": era, "era_type": "cyberpunk", "checked_keywords": len(_EXTERNAL_CYBERPUNK_IP_TERMS)}

    # 现代/当代背景也需要反向校验，防止故事漂移成古代朝代、古风称谓或前现代货币。
    if domain == "modern":
        found_historical: List[str] = []
        for keyword in _MODERN_FORBIDDEN_HISTORICAL:
            if _has_era_term(story_text, keyword):
                found_historical.append(keyword)

        found_cyberpunk_ip = _find_terms(story_text, _MODERN_FORBIDDEN_UNREQUESTED_CYBERPUNK)

        if found_historical:
            evidence = f"现代背景检测到古代/前现代漂移: {', '.join(found_historical[:5])}"
            return (
                False,
                evidence,
                {
                    "found_historical": found_historical,
                    "era": era,
                    "era_type": "modern",
                },
            )

        if found_cyberpunk_ip:
            evidence = f"现代现实主义背景检测到未请求的赛博朋克/外部IP漂移: {', '.join(found_cyberpunk_ip[:5])}"
            return (
                False,
                evidence,
                {
                    "found_cyberpunk_ip": found_cyberpunk_ip,
                    "era": era,
                    "era_type": "modern",
                },
            )

        return True, "", {"era": era, "era_type": "modern", "checked_keywords": len(_MODERN_FORBIDDEN_HISTORICAL) + len(_MODERN_FORBIDDEN_UNREQUESTED_CYBERPUNK)}

    if domain != "ancient":
        return (
            True,
            "",
            {"skipped": True, "reason": f"era '{era}' not recognized as ancient"},
        )

    # 检测故事中是否包含现代元素
    found_modern: List[str] = []
    for keyword in _ANCIENT_FORBIDDEN_MODERN:
        if _has_era_term(story_text, keyword):
            found_modern.append(keyword)

    if found_modern:
        evidence = f"检测到现代元素: {', '.join(found_modern[:5])}"
        return (
            False,
            evidence,
            {
                "found_modern": found_modern,
                "era": era,
                "era_type": era_type,
            },
        )

    return True, "", {"era": era, "checked_keywords": len(_ANCIENT_FORBIDDEN_MODERN)}


def locate_era_rejection(text: str, description: str) -> Tuple[str, int]:
    """Recover the first reported term only if the rule reproduces the exact finding."""
    for era_type, key in (("ancient", "found_modern"), ("modern", "found_historical")):
        passed, message, details = validate_era_consistency(text, {"era_type": era_type})
        terms = details.get(key)
        if not passed and message == description and terms:
            term = terms[0]
            return term, _era_term_offset(text, term)
    return "", -1
