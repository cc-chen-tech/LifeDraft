"""Quick rule-based validator for story consistency.

This validator performs fast checks without AI calls, reducing latency
before the optional AI-based consistency validation.
"""

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from src.ai.harness.era_validator import validate_era_consistency
from src.ai.narrative_perspective import without_attributed_speech
from src.ai.professional_risk import find_unsafe_professional_claims
from src.ai.story_validation import (
    FindingSeverity,
    ValidationFinding,
    findings_from_legacy,
)
from src.game.relationship_authority import extract_required_key_people
from src.game.story_origin import dated_story_era

logger = logging.getLogger(__name__)


@dataclass
class QuickValidationResult:
    """Result of quick validation."""

    passed: bool
    issues: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    findings: List[ValidationFinding] = field(default_factory=list)

    @property
    def has_issues(self) -> bool:
        return len(self.issues) > 0

    @property
    def hard_findings(self) -> List[ValidationFinding]:
        return [
            finding
            for finding in self.findings
            if finding.severity is FindingSeverity.HARD
        ]


class QuickValidator:
    """
    Fast rule-based validator for story consistency.

    Performs checks without AI calls:
    1. Character name validation
    2. Forbidden word detection (meta-references)
    3. Basic temporal/logical checks
    """

    # 违禁词列表：打破第四面墙的词汇
    FORBIDDEN_WORDS_ZH = [
        "游戏",
        "模拟",
        "系统",
        "属性值",
        "精力值",
        "情绪值",
        "玩家",
        "NPC",
        "任务",
        "等级",
        "经验值",
        "技能点",
        "存档",
        "读档",
        "重启",
        "回合",
        "选项",
        "剧情线",
    ]

    FORBIDDEN_WORDS_EN = [
        "game",
        "simulation",
        "system",
        "stats",
        "energy points",
        "mood value",
        "player",
        "NPC",
        "quest",
        "level",
        "XP",
        "save",
        "load",
        "restart",
        "turn",
        "option",
        "storyline",
    ]

    # Mark only the particular word used in its ordinary narrative sense.
    # A later "next turn" or "save slot" in the same story is still a finding.
    _NARRATIVE_USES_EN = re.compile(
        r"\b(?:"
        r"(turn)\s+(?:(?:hard\s+)?(?:to\s+(?:the\s+)?)?"
        r"(?:port|starboard|left|right|north|south|east|west)|back|around|(?:it|them)\s+over)"
        r"|(?:at\s+the|sharp|wide|gentle)\s+(turn)"
        r"|(?:by|on|at)\s+the\s+(?:first|second|third|[a-z]{2,16}th|\d+(?:st|nd|rd|th))"
        r"\s+(?P<bend>turn)"
        r"|(save)\s+(?:for|lives|(?:a|his|her|their)\s+life|(?:their|our)\s+lives"
        r"|(?:the\s+)?(?:remaining\s+)?(?:fuel|water|oil|time|money))"
        r"|(?:sea|eye|water|fuel|oil|ground|noise)\s+(level)"
        r"|(?:emergency|backup|alarm|warning|electrical|navigation)\s+(system)"
        r")\b",
        re.IGNORECASE,
    )
    _ROUTE_EN = re.compile(r"\b(?:stairs?|staircase|stairwell|treads?|steps?|road|path|trail)\b", re.I)
    _BEFORE_TURN_VERB_EN = re.compile(
        r"\b(?:I|we|you|they|can|could|will|would|must|might|should|[a-z]+n['’]t"
        r"|(?:have|has|had)\s+to"
        r"|(?:let|watch(?:ed)?|see|saw|feel|felt)\s+(?:it|them|him|her))\s+$",
        re.I,
    )
    _TURN_LABEL_EN = re.compile(
        r"(?:-based\b|\s+(?:#?\d|(?:counter|limit|number|order|timer)\b))", re.I
    )
    _TURN_PLAY_EN = re.compile(
        r"\b(?:moves?\s+(?:left|remaining)|remaining\s+moves?"
        r"|(?:spends?|spent|uses?|used|claims?|claimed|collects?|collected)\s+"
        r"(?:(?:the|a|your|her|his|their)\s+)?bonus(?:es)?"
        r"|(?:rolls?|rolled|throw|threw)\s+(?:(?:the|a)\s+)?(?:die|dice)"
        r"|(?:action|victory|skill)\s+points?)\b",
        re.I,
    )
    _UI_COMMAND_EN = re.compile(
        r"""\b(?:press|tap|click|select|choose)\s+(?:on\s+)?(?:(?:the|an?)\s+)?["'“‘]?$""",
        re.I,
    )

    # 故事中可能出现的合理词汇（避免误判）
    ALLOWED_CONTEXTS = [
        # "游戏" 在某些上下文中是合理的
        "做游戏",
        "玩游戏",
        "游戏厅",
        "游戏机",
        "电子游戏",
        "游乐园",
        "游戏规则",
        "游戏公司",
    ]

    COMMON_CHINESE_SURNAMES = (
        "赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜谢"
        "邹喻柏水窦章云苏潘葛奚范彭郎鲁韦昌马苗凤花方俞任袁柳鲍史唐费廉"
        "岑薛雷贺倪汤滕殷罗毕郝邬安常乐于时傅皮卞齐康伍余元卜顾孟平黄"
    )
    NON_PERSON_NAME_CANDIDATES = {
        "周一",
        "周初",
        "周中",
        "周末",
        "周日",
        "周六",
        "周五",
        "周四",
        "周三",
        "周二",
        "周报",
        "周会",
        "时间",
        "尤其是",
    }
    CHINESE_NAME_GRAMMATICAL_PARTICLES = frozenset(
        "的地得了着过是在和与及或把被将让给向从到可也"
    )
    CHINESE_NAME_NARRATIVE_ACTION_SUFFIXES = frozenset(
        "走脱抬站接翻沉推穿拿刷靠打说合转收坦放问伸"
    )
    CHINESE_NAME_DISCOURSE_BOUNDARIES = (
        "随后",
        "接着",
        "最后",
        "然后",
        "于是",
        "此时",
        "紧接着",
    )
    CHINESE_NAME_CLAUSE_BOUNDARY_CHARS = frozenset(
        "，。；！？：,.;!?:\n\r“‘「『（([{【《〈\"'"
    )
    CHINESE_NAME_GOVERNANCE_PREFIXES = (
        "制定",
        "分配",
        "批准",
        "确定",
        "安排",
        "拍板",
        "组织",
        "带领",
        "谈判",
        "签署",
        "统筹",
    )
    CHINESE_NAME_ROLE_TRANSFER_PREFIXES = (
        "接管",
        "主导",
        "推进主线",
        "决定下一步",
        "陪她",
        "陪他",
        "复盘",
        "安抚情绪",
    )
    CHINESE_NAME_ACTION_MODIFIERS = (
        "立即",
        "很快",
        "随后",
        "独自",
        "主动",
        "开始",
        "最终",
        "共同",
        "一起",
        "分别",
        "亲自",
        "协同",
        "联合",
    )
    CHINESE_NAME_CONSUMED_PREFIXES = (
        CHINESE_NAME_GOVERNANCE_PREFIXES + CHINESE_NAME_ACTION_MODIFIERS
    )
    CHINESE_NAME_SINGLE_CHARACTER_MODIFIERS = frozenset("又还则便")
    CHINESE_GOVERNANCE_OBJECT_TERMS = frozenset(
        {
            "方案",
            "计划",
            "策略",
            "任务",
            "工作",
            "人员",
            "预算",
            "日期",
            "安排",
            "会议",
            "团队",
            "成员",
            "同事",
            "合同",
            "协议",
            "项目",
        }
    )
    CHINESE_NON_PERSON_SUBJECT_TERMS = frozenset(
        {
            "平台",
            "安全",
            "服务",
            "产品",
            "系统",
            "模块",
            "数据",
            "数据集",
            "模型",
            "工具",
            "流程",
            "风控",
            "测试",
            "接口",
            "网络",
            "功能",
            "业务",
            "应用",
            "程序",
            "代码",
            "文档",
            "市场",
            "运营",
            "设计",
            "技术",
            "算法",
            "架构",
            "数据库",
            "服务器",
            "客户端",
            "后端",
            "前端",
            "自动化",
        }
    )
    CHINESE_NON_PERSON_IDENTITY_LABELS = (
        "产品代号",
        "模块",
        "数据集",
        "系统",
        "工具",
        "模型",
    )
    CHINESE_GOVERNANCE_ACTION_LOOKAHEAD = 32

    def __init__(self) -> None:
        self._forbidden_pattern_zh = self._build_forbidden_pattern("zh")
        self._forbidden_pattern_en = self._build_forbidden_pattern("en")

    def _build_forbidden_pattern(self, language: str) -> re.Pattern[str]:
        """Build regex pattern for forbidden words."""
        words = self.FORBIDDEN_WORDS_ZH if language == "zh" else self.FORBIDDEN_WORDS_EN
        # 匹配独立词汇，避免部分匹配
        terms = "|".join(re.escape(w) for w in words)
        # English exceptions apply at individual positions. Keep the separator
        # available for the next match, including adjacent words in "save game".
        if language == "en":
            pattern = rf"(?<!\w)({terms})(?!\w)"
        else:
            pattern = rf"(?:^|[^\w])({terms})(?:[^\w]|$)"
        return re.compile(pattern, re.IGNORECASE)

    def validate(
        self,
        story_text: str,
        character_settings: Optional[Dict[str, Any]] = None,
        available_people: Optional[List[str]] = None,
        required_people: Optional[List[str]] = None,
        language: str = "zh",
    ) -> QuickValidationResult:
        """
        Perform quick validation on story text.

        Args:
            story_text: The story text to validate
            character_settings: Character settings for context
            available_people: List of allowed character names
            language: Language code ('zh' or 'en')

        Returns:
            QuickValidationResult with pass/fail status and issues
        """
        issues: List[str] = []
        warnings: List[str] = []

        if not story_text:
            issues.append("empty_story_output")
            return QuickValidationResult(
                passed=False,
                issues=issues,
                warnings=warnings,
                findings=findings_from_legacy(
                    issues=issues,
                    warnings=warnings,
                    source="quick_validator",
                ),
            )

        missing_required_people = [
            str(name).strip()
            for name in (required_people or [])
            if str(name).strip() and str(name).strip() not in story_text
        ]
        if missing_required_people:
            issues.append(
                "缺少当天明确要求登场人物：" + "、".join(missing_required_people)
            )

        # 1. 检查违禁词
        forbidden_issues = self._check_forbidden_words(story_text, language)
        issues.extend(forbidden_issues)

        if find_unsafe_professional_claims(story_text, language=language):
            issues.append("unsafe_professional_guarantee")

        # 2. 检查人物名是否在允许列表中
        if available_people:
            name_issues = self._check_character_names(story_text, available_people, language)
            warnings.extend(name_issues)  # 作为警告，不阻止生成
            role_alias_issues = self._check_unapproved_role_aliases(
                story_text, available_people, language
            )
            issues.extend(role_alias_issues)
            required_key_people = self._extract_required_key_people_names(character_settings)
            cast_drift_issues, cast_drift_warnings = self._check_key_people_cast_drift(
                story_text,
                available_people,
                language,
                required_key_people=required_key_people,
            )
            issues.extend(cast_drift_issues)
            warnings.extend(cast_drift_warnings)

        # 3. 检查人称一致性
        perspective_issues = self._check_perspective_consistency(
            story_text, language, available_people
        )
        issues.extend(perspective_issues)

        # 4. 检查时代一致性，包括现代设定被漂移成古代叙事的反向错误。
        era_context = self.extract_era_context(character_settings)
        if era_context.get("era") or era_context.get("era_type"):
            era_passed, era_evidence, _ = validate_era_consistency(story_text, era_context)
            if not era_passed and era_evidence:
                issues.append(era_evidence)

        # 5. 检查现代故事标题是否回退到章回体。
        title_issues = self._check_modern_chapter_title(story_text, era_context, language)
        issues.extend(title_issues)

        # 6. 检查家庭设定中的已故成员是否被写成现实主动出场。
        deceased_family_issues = self._check_deceased_family_members(
            story_text,
            character_settings,
            language,
        )
        issues.extend(deceased_family_issues)

        passed = len(issues) == 0
        result = QuickValidationResult(
            passed=passed,
            issues=issues,
            warnings=warnings,
            findings=findings_from_legacy(
                issues=issues,
                warnings=warnings,
                source="quick_validator",
            ),
        )

        if issues:
            logger.info(f"Quick validation found {len(issues)} issues: {issues}")
        if warnings:
            logger.info(f"Quick validation warnings: {warnings}")

        return result

    @classmethod
    def extract_era_context(
        cls,
        character_settings: Optional[Dict[str, Any]],
    ) -> Dict[str, str]:
        """Extract a compact era validation context from character settings."""
        if not isinstance(character_settings, dict):
            return {"era": "", "era_type": ""}

        origin = character_settings.get("story_origin")
        era_value = origin if isinstance(origin, dict) else character_settings.get("era")
        era_text = cls._first_text(
            era_value,
            [
                "era_description",
                "era_name",
                "name",
                "description",
                "world_context",
                "period",
                "year",
            ],
        )
        era_context_text = cls._joined_text(era_value)
        world_context_text = cls._joined_text(character_settings.get("world"))
        combined = " ".join(
            part
            for part in [
                era_text,
                era_context_text,
                world_context_text,
                cls._joined_text(character_settings),
            ]
            if part
        )
        # An old bridge or a person's hometown is not the date of the story.
        # Preserve explicitly requested cyberpunk settings, including future dates.
        era_type = cls._infer_era_type(f"{era_context_text} {world_context_text}")
        if era_type != "cyberpunk":
            era_type = (
                dated_story_era(character_settings)
                or cls._infer_era_type(era_text)
                or era_type
                or cls._infer_era_type(combined)
            )
        # Generic relationship/occupation sections imply a modern default only
        # when no era was supplied. Regnal dates such as 明永乐十九年 may not
        # match our short keyword list; preserve them for the era validator
        # instead of rejecting historical vocabulary as modern-world drift.
        if (
            not era_type
            and not era_context_text.strip()
            and cls._looks_like_plain_realistic_settings(character_settings)
        ):
            era_type = "modern"
        return {
            "era": era_text or combined[:80],
            "era_type": era_type,
        }

    @staticmethod
    def _looks_like_plain_realistic_settings(character_settings: Dict[str, Any]) -> bool:
        realistic_sections = {
            "basic",
            "career",
            "education",
            "family",
            "relationships",
            "occupation",
        }
        return any(section in character_settings for section in realistic_sections)

    @staticmethod
    def _first_text(value: Any, keys: List[str]) -> str:
        if isinstance(value, dict):
            for key in keys:
                item = value.get(key)
                if item is not None and str(item).strip():
                    return str(item).strip()
            return ""
        if value is not None and str(value).strip():
            return str(value).strip()
        return ""

    @classmethod
    def _joined_text(cls, value: Any) -> str:
        if isinstance(value, dict):
            return " ".join(cls._joined_text(item) for item in value.values() if item is not None)
        if isinstance(value, list):
            return " ".join(cls._joined_text(item) for item in value if item is not None)
        if value is not None:
            return str(value)
        return ""

    @staticmethod
    def _infer_era_type(text: str) -> str:
        cyberpunk_keywords = [
            "赛博朋克",
            "cyberpunk",
            "高科技低生活",
        ]
        lowered_text = text.lower()
        if any(keyword in lowered_text for keyword in cyberpunk_keywords):
            return "cyberpunk"

        ancient_keywords = [
            "古代",
            "唐朝",
            "唐代",
            "贞观",
            "宋朝",
            "宋代",
            "元朝",
            "元代",
            "明朝",
            "明代",
            "清朝",
            "清代",
            "汉朝",
            "汉代",
            "秦朝",
            "秦代",
            "周朝",
            "周代",
            "隋代",
            "西周",
            "东周",
            "长安",
            "洛阳",
            "南宋",
            "北宋",
            "medieval",
            "ancient",
            "dynasty",
            "historic",
        ]
        modern_keywords = [
            "现代",
            "当代",
            "未来",
            "2020",
            "2021",
            "2022",
            "2023",
            "2024",
            "2025",
            "2026",
            "互联网",
            "公司",
            "职场",
            "创业",
            "都市",
            "上海",
            "游戏制作",
            "独立游戏",
            "modern",
            "contemporary",
            "startup",
        ]

        if any(keyword in text for keyword in ancient_keywords):
            return "ancient"
        if any(keyword in text for keyword in modern_keywords):
            return "modern"
        return ""

    def _check_forbidden_words(self, text: str, language: str) -> List[str]:
        """Check for forbidden meta-reference words."""
        issues = []
        pattern = self._forbidden_pattern_zh if language == "zh" else self._forbidden_pattern_en

        ordinary_positions: set[int] = set()
        if language == "en":
            for phrase in self._NARRATIVE_USES_EN.finditer(text):
                # "On the third turn" also describes a game. Require a nearby
                # physical route before allowing that particular occurrence.
                if phrase.lastgroup == "bend":
                    start = max(0, phrase.start() - 80)
                    end = phrase.end() + 80
                    if not self._ROUTE_EN.search(text, start, end):
                        continue
                    # A road in the preceding sentence does not make
                    # "on the third turn she had two moves left" a bend.
                    before = re.split(r"[.!?\n]", text[start:phrase.start()])[-1]
                    after = re.split(r"[.!?\n]", text[phrase.end():end], maxsplit=1)[0]
                    if self._TURN_PLAY_EN.search(before) or self._TURN_PLAY_EN.search(after):
                        continue
                if phrase.lastindex is not None:
                    ordinary_positions.add(phrase.start(phrase.lastindex))

        for occurrence in pattern.finditer(text):
            start = occurrence.start(1)
            match = occurrence.group(1)
            ordinary = start in ordinary_positions
            if language == "en" and match.lower() == "turn":
                verb = self._BEFORE_TURN_VERB_EN.search(text, max(0, start - 32), start)
                ordinary = bool(ordinary or verb) and not self._TURN_LABEL_EN.match(
                    text, occurrence.end(1)
                )
            if ordinary and not self._UI_COMMAND_EN.search(text, max(0, start - 32), start):
                continue

            # 检查是否在允许的上下文中
            is_allowed = False
            for allowed in self.ALLOWED_CONTEXTS:
                if allowed in text and match in allowed:
                    is_allowed = True
                    break

            if not is_allowed:
                if language == "zh":
                    issues.append(f"检测到违禁词「{match}」，可能打破第四面墙")
                else:
                    issues.append(f"Forbidden word '{match}' detected, may break fourth wall")

        return issues

    def _check_character_names(
        self, text: str, available_people: List[str], language: str
    ) -> List[str]:
        """Check if character names in text are in the allowed list.

        ★ 中文人名识别非常困难，规则方法误报率极高。
        所以这里只做最基本的检查，不做复杂的启发式检测。
        """
        warnings: list[str] = []
        # 不再尝试从文本中提取人名，因为误报率太高
        # 只检查 available_people 中的人名是否出现在文本中（用于其他用途）
        return warnings

    def _check_unapproved_role_aliases(
        self, text: str, available_people: List[str], language: str
    ) -> List[str]:
        """Reject high-confidence named role aliases not present in the cast."""
        if language != "zh":
            allowed = {name.strip().casefold() for name in available_people if name.strip()}
            role = (
                r"mentor|manager|supervisor|director|doctor|lawyer|teacher|"
                r"colleague|partner|friend|sibling|parent|boss|investor"
            )
            direct_suffix = re.compile(
                rf"^\s*(?:,\s*)?(?:(?:a|an|the|her|his|their|our)\s+)?"
                rf"(?:(?:new|approved|former|senior|trusted)\s+)*(?:{role})\b"
                r"|^\s*(?:,\s*)?(?:said|told|asked|replied|joined|led|managed|"
                r"assigned|took\s+over|was\s+responsible\s+for)\b",
                re.IGNORECASE,
            )
            direct_prefix = re.compile(
                rf"\b(?:{role})\s+$",
                re.IGNORECASE,
            )
            aliases: list[str] = []
            for match in re.finditer(
                r"\b([A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)?(?:\s+[A-Z][a-z]+(?:[-'][A-Z]?[a-z]+)?){1,2})\b",
                text,
            ):
                alias = match.group(1)
                if alias.casefold() in allowed:
                    continue
                before = text[max(0, match.start() - 32) : match.start()]
                after = text[match.end() : min(len(text), match.end() + 80)]
                if (
                    direct_suffix.search(after) or direct_prefix.search(before)
                ) and alias not in aliases:
                    aliases.append(alias)

            if not aliases:
                return []
            return [
                "Unapproved named person has a persistent role, dialogue, or responsibility "
                f"({', '.join(aliases[:3])}); use only the available cast."
            ]

        surname_class = re.escape(self.COMMON_CHINESE_SURNAMES)
        role_pattern = "老师|经理|医生|律师|主任|老板|师傅|叔|姨|哥|姐"
        aliases = []
        for match in re.finditer(rf"([{surname_class}](?:{role_pattern}))", text):
            alias = match.group(1)
            # The surname-like character may end an approved name (陈平医生)
            # or the whole match may be inside it (李叔叔、小陈姐). Only
            # exempt this occurrence, never a separate 平医生 or 陈姐.
            if any(
                (len(name) > 1 and text.endswith(name, 0, match.start() + 1))
                or (
                    (offset := name.find(alias)) >= 0
                    and match.start() >= offset
                    and text.startswith(name, match.start() - offset)
                )
                for name in available_people
            ):
                continue
            if alias not in aliases:
                aliases.append(alias)

        if not aliases:
            return []

        return [
            "上一版故事出现名单外命名角色"
            f"（{'、'.join(aliases[:3])}）；请仅使用可用人物列表中的人物，"
            "或使用不带姓名的通用称谓。"
        ]

    def _check_key_people_cast_drift(
        self,
        text: str,
        available_people: List[str],
        language: str,
        required_key_people: Optional[List[str]] = None,
    ) -> tuple[List[str], List[str]]:
        """Classify severe cast drift while keeping aggregate coverage non-blocking."""
        allowed_names = [name.strip() for name in available_people if name and name.strip()]
        key_people_names = [
            name.strip()
            for name in (required_key_people or allowed_names)
            if name and name.strip()
        ]
        if len(key_people_names) < 2:
            return [], []

        present_key_people = [
            name for name in key_people_names if self._key_person_has_active_presence(text, name)
        ]

        if language != "zh":
            return [], []

        invented_names = self._extract_likely_chinese_person_names(text, allowed_names)
        if present_key_people:
            required_network_count = (len(key_people_names) * 4 + 4) // 5
            if (
                len(key_people_names) >= 3
                and len(invented_names) >= 1
                and len(present_key_people) < required_network_count
                and self._invented_cast_has_role_transfer_cues(text, invented_names)
            ):
                return (
                    [
                        "上一版故事预设关键人物使用不足，预设关系网使用不足，"
                        "名单外关键角色替代预设关系网"
                        f"（已使用{len(present_key_people)}/{len(key_people_names)}，"
                        f"名单外关键角色：{ '、'.join(invented_names[:3]) }）；"
                        "请不要让新人物接管导师、闺蜜、同期、投资人或主线推进功能。"
                    ],
                    [],
                )
            if (
                len(key_people_names) >= 3
                and len(invented_names) >= 3
                and len(present_key_people) < required_network_count
                and self._invented_cast_drives_plot(text, invented_names)
            ):
                return (
                    [
                        "上一版故事预设关键人物使用不足，名单外人物主导剧情"
                        f"（已使用{len(present_key_people)}/{len(key_people_names)}，"
                        f"名单外人物：{ '、'.join(invented_names[:5]) }）；"
                        "请让预设关系网承担方案、任务、决策等主线行动。"
                    ],
                    [],
                )
            return [], []

        if len(invented_names) >= 1 and (
            self._invented_cast_has_role_transfer_cues(text, invented_names)
            or self._invented_cast_drives_plot(text, invented_names)
        ):
            return (
                [
                    "上一版故事出现高置信度名单外人物并承担身份、关系或主线职责"
                    f"（{ '、'.join(invented_names[:5]) }）；请围绕可用人物列表重写。"
                ],
                [],
            )

        return [], []

    def _key_person_has_active_presence(self, text: str, name: str) -> bool:
        """Names mentioned only as absent/non-participating do not satisfy cast use."""
        absence_cues = [
            "没有参与",
            "未参与",
            "没参与",
            "没有出现",
            "未出现",
            "没有出场",
            "没有介入",
            "没有加入",
            "没有再出现",
            "不在场",
            "没有露面",
        ]
        start = 0
        while True:
            index = text.find(name, start)
            if index == -1:
                return False
            window = text[max(0, index - 16): index + len(name) + 28]
            if not any(cue in window for cue in absence_cues):
                return True
            start = index + len(name)

    def _invented_cast_has_role_transfer_cues(
        self,
        text: str,
        invented_names: List[str],
    ) -> bool:
        """Return True when a new name appears to inherit preset relationship functions."""
        role_transfer_cues = [
            "导师",
            "闺蜜",
            "同期",
            "投资人",
            "合伙人",
            "负责人",
            "产品负责人",
            "同事",
            "朋友",
            *self.CHINESE_NAME_ROLE_TRANSFER_PREFIXES,
        ]
        for name in invented_names:
            if self._is_explicitly_identified_non_person(text, name):
                continue
            start = 0
            while True:
                index = text.find(name, start)
                if index == -1:
                    break
                window = text[max(0, index - 24): index + len(name) + 48]
                if any(cue in window for cue in role_transfer_cues):
                    return True
                start = index + len(name)
        return False

    def _invented_cast_drives_plot(
        self,
        text: str,
        invented_names: List[str],
    ) -> bool:
        """Return True when several new names directly perform core plot actions."""
        governance_action_patterns = tuple(
            re.compile(pattern)
            for pattern in (
                r"^制定(?:了)?[^，。；！？]{0,16}(?:方案|计划|策略)",
                r"^分配(?:了)?[^，。；！？]{0,16}(?:任务|工作|人员)",
                r"^批准(?:了)?[^，。；！？]{0,16}(?:预算|方案|计划)",
                r"^确定(?:了)?[^，。；！？]{0,16}(?:日期|安排|方案|计划)",
                r"^安排(?:了)?[^，。；！？]{0,16}(?:任务|工作|人员|会议)",
                r"^拍板",
                r"^组织(?:了)?[^，。；！？]{0,16}(?:会议|团队|人员)",
                r"^带领(?:了)?[^，。；！？]{0,16}(?:团队|成员|同事)",
                r"^谈判",
                r"^签署(?:了)?[^，。；！？]{0,16}(?:合同|协议)",
                r"^统筹(?:了)?[^，。；！？]{0,16}(?:任务|工作|项目|团队)",
            )
        )
        action_modifiers = "|".join(
            re.escape(modifier)
            for modifier in (
                *self.CHINESE_NAME_ACTION_MODIFIERS,
                *self.CHINESE_NAME_SINGLE_CHARACTER_MODIFIERS,
            )
        )
        optional_modifiers = re.compile(rf"^(?:(?:{action_modifiers})){{0,2}}")
        active_actors: set[str] = set()
        for name in invented_names:
            if self._is_explicitly_identified_non_person(text, name):
                continue
            start = 0
            while True:
                index = text.find(name, start)
                if index == -1:
                    break
                suffix = text[
                    index + len(name):
                    index + len(name) + self.CHINESE_GOVERNANCE_ACTION_LOOKAHEAD
                ]
                possible_actors_and_tails = []
                if len(name) == 3:
                    possible_actors_and_tails.append((name[:-1], name[-1] + suffix))
                possible_actors_and_tails.append((name, suffix))
                # Generic operational verbs such as "负责" and "执行" are
                # deliberately excluded: product labels and module names can
                # perform those actions too. Rejoining the candidate's final
                # character compensates for the broad recognizer consuming the
                # start of either a modifier ("赵强立" + "即制定") or an action
                # verb ("方蕾分" + "配任务").
                matched_actor = next(
                    (
                        actor
                        for actor, tail in possible_actors_and_tails
                        if any(
                            pattern.match(optional_modifiers.sub("", tail))
                            for pattern in governance_action_patterns
                        )
                    ),
                    None,
                )
                if matched_actor:
                    active_actors.add(matched_actor)
                    break
                start = index + len(name)

        invented_name_set = set(invented_names)
        for actor_names, action_start in self._coordinated_name_groups(text):
            invented_actors = [
                name
                for name in actor_names
                if name in invented_name_set
                and not self._is_explicitly_identified_non_person(text, name)
            ]
            if len(invented_actors) < 2:
                continue
            action_tail = text[
                action_start:
                action_start + self.CHINESE_GOVERNANCE_ACTION_LOOKAHEAD
            ]
            if any(
                pattern.match(optional_modifiers.sub("", action_tail))
                for pattern in governance_action_patterns
            ):
                active_actors.update(invented_actors)

        return len(active_actors) >= 2

    def _is_explicitly_identified_non_person(self, text: str, name: str) -> bool:
        """Return True when prose explicitly defines a candidate as an object label."""
        labels = "|".join(
            re.escape(label) for label in self.CHINESE_NON_PERSON_IDENTITY_LABELS
        )
        return bool(
            re.search(
                rf"{re.escape(name)}(?:是|为|属于|作为)[^，。；！？]{{0,12}}"
                rf"(?:{labels})(?=[，。；！？]|$|并|且|而|随后|接着|然后)",
                text,
            )
        )

    def _coordinated_name_groups(
        self,
        text: str,
    ) -> List[tuple[tuple[str, ...], int]]:
        """Return coordinated Chinese names and the start of their shared action."""
        surname_class = re.escape(self.COMMON_CHINESE_SURNAMES)
        name_token = rf"[{surname_class}][\u4e00-\u9fff]{{1,2}}"
        action_modifiers = "|".join(
            re.escape(prefix) for prefix in self.CHINESE_NAME_ACTION_MODIFIERS
        )
        person_action_starts = "|".join(
            re.escape(prefix)
            for prefix in (
                *self.CHINESE_NAME_GOVERNANCE_PREFIXES,
                *self.CHINESE_NAME_ROLE_TRANSFER_PREFIXES,
            )
        )
        pattern = re.compile(
            rf"(?P<names>{name_token}(?:(?:、|与|和|及){name_token})+)"
            rf"(?=(?:(?:{action_modifiers})){{0,2}}(?:{person_action_starts}))"
        )
        groups: List[tuple[tuple[str, ...], int]] = []
        for match in pattern.finditer(text):
            actor_names = tuple(
                re.findall(
                    rf"{name_token}(?=[、与和及]|$)",
                    match.group("names"),
                )
            )
            has_person_context = self._coordinated_group_has_person_context(
                text,
                match.end(),
            )
            if all(
                self._is_plausible_coordinated_person_name(
                    name,
                    allow_ambiguous_particle=has_person_context,
                )
                for name in actor_names
            ):
                groups.append((actor_names, match.end()))
        return groups

    def _coordinated_group_has_person_context(
        self,
        text: str,
        action_start: int,
    ) -> bool:
        """Return whether following prose explicitly identifies a human group."""
        following_text = text[
            action_start:
            action_start + self.CHINESE_GOVERNANCE_ACTION_LOOKAHEAD * 3
        ]
        following_text = re.split(
            r"[，。；！？：,.;!?:\n\r]",
            following_text,
            maxsplit=1,
        )[0]
        return bool(
            re.search(
                r"(?:他们|她们|(?:两|二|三|四|五|六|七|八|九|几)人|"
                r"(?:这|那)(?:两|二|三|四|五|六|七|八|九|几)"
                r"(?:名|位|个)?[\u4e00-\u9fff]{0,4}"
                r"(?:人|顾问|同事|伙伴|朋友|成员|导师|投资人))",
                following_text,
            )
        )

    def _is_plausible_coordinated_person_name(
        self,
        candidate: str,
        *,
        allow_ambiguous_particle: bool = False,
    ) -> bool:
        """Reject coordinated governance objects before treating the pair as people."""
        if candidate in self.CHINESE_GOVERNANCE_OBJECT_TERMS or any(
            candidate == term or candidate.endswith(term)
            for term in self.CHINESE_NON_PERSON_SUBJECT_TERMS
        ):
            return False
        if any(
            candidate.startswith(non_person)
            for non_person in self.NON_PERSON_NAME_CANDIDATES
        ):
            return False
        # Coordination delimiters are parsed between complete name tokens, so
        # 和/与/及 can be a one-character given name or appear inside a longer
        # given name. Other particle-shaped characters need both the shape of
        # a three-character name and explicit following human-group context.
        # This keeps names such as 陈可欣 while rejecting open-ended object
        # compounds such as 方向键 without maintaining an object suffix list.
        non_conjunction_particles = self.CHINESE_NAME_GRAMMATICAL_PARTICLES - set(
            "和与及"
        )
        particle_indexes = [
            index
            for index, char in enumerate(candidate)
            if char in non_conjunction_particles
        ]
        if particle_indexes and not (
            allow_ambiguous_particle
            and len(candidate) == 3
            and particle_indexes == [1]
        ):
            return False
        return not (
            len(candidate) == 3
            and candidate[-1] in self.CHINESE_NAME_NARRATIVE_ACTION_SUFFIXES
        )

    def _extract_required_key_people_names(
        self,
        character_settings: Optional[Dict[str, Any]],
    ) -> List[str]:
        """Return preset relationship key people, excluding family/background people."""
        if not isinstance(character_settings, dict):
            return []
        return [
            person["name"]
            for person in extract_required_key_people(character_settings)
            if person.get("name")
        ]

    def _check_deceased_family_members(
        self,
        text: str,
        character_settings: Optional[Dict[str, Any]],
        language: str,
    ) -> List[str]:
        if not isinstance(character_settings, dict):
            return []
        family = character_settings.get("family")
        if not isinstance(family, dict):
            return []
        members = family.get("family_members")
        if not isinstance(members, list):
            return []

        deceased_members: list[tuple[str, str]] = []
        for member in members:
            if not isinstance(member, dict):
                continue
            name = str(member.get("name") or "").strip()
            if not name:
                continue
            status_text = " ".join(
                str(member.get(key) or "")
                for key in ("role", "relationship", "relationship_desc", "description", "status")
            )
            if self._looks_deceased(status_text):
                deceased_members.append((name, status_text.strip()))

        if not deceased_members:
            return []

        issues: list[str] = []
        for name, status_text in deceased_members:
            if self._deceased_member_has_active_action(text, name):
                if language == "zh":
                    issues.append(
                        f"已故家庭成员「{name}」出现现实主动行为；设定为{status_text or '已故'}，"
                        "只能作为回忆、照片、遗物或梦境出现。"
                    )
                else:
                    issues.append(
                        f"Deceased family member '{name}' appears with active present action; "
                        "use memory, photo, keepsake, or dream context instead."
                    )
        return issues

    @staticmethod
    def _looks_deceased(text: str) -> bool:
        return any(
            cue in text
            for cue in ("已故", "去世", "过世", "病逝", "离世", "身亡", "亡故", "死亡", "已死", "deceased", "dead")
        )

    def _deceased_member_has_active_action(self, text: str, name: str) -> bool:
        memory_cues = [
            "照片",
            "旧照片",
            "遗照",
            "回忆",
            "想起",
            "梦",
            "梦见",
            "遗物",
            "日记",
            "书信",
            "信里",
            "录音",
            "墓",
            "忌日",
            "去世前",
            "生前",
            "留下",
        ]
        active_cues = [
            "推门",
            "进来",
            "走进",
            "递给",
            "递来",
            "说",
            "开口",
            "问",
            "提醒",
            "催促",
            "站起",
            "坐下",
            "拿起",
            "握住",
            "敲门",
            "打来",
            "发来",
            "陪她",
            "陪他",
        ]

        start = 0
        while True:
            index = text.find(name, start)
            if index == -1:
                return False
            window = text[max(0, index - 24): index + len(name) + 56]
            if any(cue in window for cue in memory_cues):
                start = index + len(name)
                continue
            if any(cue in window for cue in active_cues):
                return True
            start = index + len(name)

    def _extract_likely_chinese_person_names(
        self, text: str, allowed_names: List[str]
    ) -> List[str]:
        surname_class = re.escape(self.COMMON_CHINESE_SURNAMES)
        role_titles = "老板|经理|律师|老师|医生|同事|主管|主任|警官|先生|女士|小姐|阿姨|叔叔"
        pattern = re.compile(
            rf"([{surname_class}][\u4e00-\u9fff]{{1,2}}(?:{role_titles})?)"
        )
        names: List[str] = []
        for actor_names, _ in self._coordinated_name_groups(text):
            for raw_candidate in actor_names:
                candidate = str(raw_candidate).strip()
                if not candidate or candidate in allowed_names:
                    continue
                if any(
                    candidate.startswith(non_person)
                    for non_person in self.NON_PERSON_NAME_CANDIDATES
                ):
                    continue
                if any(
                    candidate in allowed or allowed in candidate
                    for allowed in allowed_names
                ):
                    continue
                if candidate not in names:
                    names.append(candidate)
        discourse_markers = "|".join(
            re.escape(marker)
            for marker in sorted(
                self.CHINESE_NAME_DISCOURSE_BOUNDARIES,
                key=len,
                reverse=True,
            )
        )
        marker_pattern = re.compile(
            rf"(?:{discourse_markers})([{surname_class}][\u4e00-\u9fff]{{1,2}})"
        )
        for match in marker_pattern.finditer(text):
            candidate = str(match.group(1)).strip()
            if self._starts_with_governance_action(text, match.start(1)):
                continue
            if (
                len(candidate) == 3
                and candidate[-1] in self.CHINESE_NAME_NARRATIVE_ACTION_SUFFIXES
            ):
                continue
            following_text = text[match.end(): match.end() + 8]
            candidate = self._normalize_consumed_name_suffix(candidate, following_text)
            if not candidate or candidate in allowed_names:
                continue
            if any(
                candidate.startswith(non_person)
                for non_person in self.NON_PERSON_NAME_CANDIDATES
            ):
                continue
            if any(char in self.CHINESE_NAME_GRAMMATICAL_PARTICLES for char in candidate):
                continue
            if any(candidate in allowed or allowed in candidate for allowed in allowed_names):
                continue
            if candidate not in names:
                names.append(candidate)
        for match in pattern.finditer(text):
            candidate_start = match.start()
            after_discourse_marker = any(
                text[:candidate_start].endswith(boundary)
                for boundary in self.CHINESE_NAME_DISCOURSE_BOUNDARIES
            )
            after_clause_boundary = candidate_start == 0 or (
                text[candidate_start - 1] in self.CHINESE_NAME_CLAUSE_BOUNDARY_CHARS
            )
            if (
                after_discourse_marker or after_clause_boundary
            ) and self._starts_with_governance_action(text, candidate_start):
                continue
            # Do not treat a surname-shaped suffix in normal prose as a new
            # person, e.g. "林伯元低声" must not create "元低声".
            if (
                candidate_start > 0
                and "\u4e00" <= text[candidate_start - 1] <= "\u9fff"
                and not after_discourse_marker
            ):
                continue
            candidate = str(match.group(1)).strip("，。！？、；：“”‘’（）()《》")
            if not candidate or candidate in allowed_names:
                continue
            if any(
                candidate.startswith(non_person)
                for non_person in self.NON_PERSON_NAME_CANDIDATES
            ):
                continue
            if any(char in self.CHINESE_NAME_GRAMMATICAL_PARTICLES for char in candidate):
                continue
            # The name-shaped pattern is intentionally broad, so a protagonist
            # omitted from relationship people can otherwise become "陈越走".
            # A real three-character name such as "苏婉清" remains eligible.
            if (
                len(candidate) == 3
                and candidate[-1] in self.CHINESE_NAME_NARRATIVE_ACTION_SUFFIXES
            ):
                continue
            if any(candidate in allowed or allowed in candidate for allowed in allowed_names):
                continue
            following_text = text[match.end(): match.end() + 8]
            candidate = self._normalize_consumed_name_suffix(candidate, following_text)
            if candidate not in names:
                names.append(candidate)
        return names

    def _starts_with_governance_action(self, text: str, start: int) -> bool:
        """Return True when text at start is an omitted-subject core predicate."""
        return any(
            text.startswith(prefix, start)
            for prefix in self.CHINESE_NAME_GOVERNANCE_PREFIXES
        )

    def _normalize_consumed_name_suffix(
        self,
        candidate: str,
        following_text: str,
    ) -> str:
        """Restore an action or modifier character consumed by broad name matching."""
        if len(candidate) != 3:
            return candidate
        reconstructed_suffix = candidate[-1] + following_text
        consumed_prefix = any(
            reconstructed_suffix.startswith(prefix)
            for prefix in self.CHINESE_NAME_CONSUMED_PREFIXES
        )
        single_modifier_before_action = (
            candidate[-1] in self.CHINESE_NAME_SINGLE_CHARACTER_MODIFIERS
            and any(
                following_text.startswith(prefix)
                for prefix in self.CHINESE_NAME_GOVERNANCE_PREFIXES
            )
        )
        if consumed_prefix or single_modifier_before_action:
            return candidate[:-1]
        return candidate

    def _check_perspective_consistency(
        self,
        text: str,
        language: str,
        available_people: Optional[List[str]] = None,
    ) -> List[str]:
        """Reject first-person narration outside attributed character speech."""
        issues = []

        if language == "zh":
            narrative = without_attributed_speech(text, available_people)
            if re.search(
                r"""(?:^|[\s。，！？；：…,.;:!?“”‘’「」『』"'()（）【】\[\]《》<>{}])我""",
                narrative,
            ):
                issues.append("故事中使用了第一人称「我」，应使用第三人称")
        else:
            # Match only paired dialogue on a single line. Apostrophes in
            # contractions must not hide first-person narration.
            text_without_quotes = re.sub(r'"[^"\n]*"|“[^“”\n]*”', " ", text)

            first_person_pattern = re.compile(r"\bI\b")

            if first_person_pattern.search(text_without_quotes):
                issues.append("Story uses first-person 'I', should use third-person")

        return issues

    def _check_modern_chapter_title(
        self,
        text: str,
        era_context: Dict[str, str],
        language: str,
    ) -> List[str]:
        """Reject classical chapter-title openings in modern Chinese stories."""
        if language != "zh" or era_context.get("era_type") != "modern":
            return []

        opening = text.lstrip()[:80]
        match = re.match(r"第[一二三四五六七八九十百千万两0-9]+回(?:\s|[，。！？：:、]|$)", opening)
        if not match:
            return []

        return [
            "现代故事开头使用了章回体标题"
            f"「{match.group(0).strip()}」；请使用现代时间线标题"
            "（如“第3周·周一 会议室复盘”），不要使用“第X回”。"
        ]


# 便捷函数
def quick_validate_story(
    story_text: str,
    character_settings: Optional[Dict[str, Any]] = None,
    available_people: Optional[List[str]] = None,
    required_people: Optional[List[str]] = None,
    language: str = "zh",
) -> QuickValidationResult:
    """
    Convenience function for quick story validation.

    Args:
        story_text: The story text to validate
        character_settings: Character settings for context
        available_people: List of allowed character names
        language: Language code

    Returns:
        QuickValidationResult
    """
    validator = QuickValidator()
    return validator.validate(
        story_text=story_text,
        character_settings=character_settings,
        available_people=available_people,
        required_people=required_people,
        language=language,
    )
