"""Character creation and world setup system."""

import json
import logging
import random
import re
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Union

import openai

from config.prompts import (get_character_setting_prompt,
                            get_initial_attributes_prompt,
                            get_opening_story_prompt,
                            get_relationship_person_prompt,
                            get_relationships_summary_prompt,
                            get_story_origin_prompt)
from src.ai.budgets import (
    RELATIONSHIP_PERSON_ATTEMPTS,
    GenerationBudgetError,
    GenerationCallTracker,
    NarrativeKind,
    format_length_guard,
    format_length_requirement,
    measure_narrative_length,
    resolve_scene_budget,
)
from src.ai.professional_risk import hold_for_professional_context
from src.ai.prose_length import generate_bounded_prose
from src.ai.provider_attempts import PROVIDER_STOP_ERRORS
from src.ai.generator import EventGenerator
from src.ai.narrative_body import MissingNarrativeBody, hold_preview, opening_stream, require_narrative
from src.ai.story_cache import contains_interface_instruction
from src.ai.system_prompts import get_system_prompt
from src.ai.utils import extract_json
from src.game.opening_profile import opening_person, opening_profile_text
from src.game.story_origin import validate_story_origin
from src.game.world_fact_safety import concise_generated_world
from src.observability.story_policy_shadow import observe_story

logger = logging.getLogger(__name__)
_STORY_ORIGIN_DEADLINE_SECONDS = 45.0

PLACEHOLDER_NAME_PREFIXES = ("测试", "示例", "玩家", "主角", "用户")
ANCIENT_ERA_CUES = (
    "唐",
    "宋",
    "元",
    "明",
    "清",
    "汉",
    "秦",
    "魏晋",
    "春秋",
    "战国",
    "长安",
    "科举",
    "王朝",
    "宫廷",
    "江湖",
)
MODERN_LIFE_VISION_CUES = (
    "2020",
    "2021",
    "2022",
    "2023",
    "2024",
    "2025",
    "2026",
    "2020年代",
    "现代",
    "当代",
    "互联网",
    "产品经理",
    "AI",
    "人工智能",
    "创业",
    "公司",
    "远程协作",
    "5G",
    "上海",
    "游戏",
    "开发者",
    "叙事设计",
    "音乐创作",
    "不要古代",
    "不要穿越",
)
ANTI_MODERN_LIFE_VISION_CUES = (
    "古典",
    "传统",
    "古风",
    "中医",
    "医者",
    "师承",
    "乡土",
    "乡里",
    "村落",
    "不想现代",
    "不要现代",
    "避免现代",
    "避开现代",
)
TITLE_ONLY_RELATIONSHIP_RE = re.compile(
    r"(?P<role>房东|老师|导师|师父|医生|老板|同事|邻居|亲戚)?"
    r"(?:仅称|只称|仅被称为|只被称为|只叫)"
    r"(?P<name>[\u4e00-\u9fff]{1,4}(?:师傅|老师|先生|女士|姐|哥|叔|姨))"
)


def assign_sexual_orientation() -> str:
    """
    根据概率分配性倾向（基于统计数据）

    Returns:
        性倾向字符串
    """
    weights = {
        "heterosexual": 0.90,
        "homosexual": 0.04,
        "bisexual": 0.05,
        "asexual": 0.01,
    }
    return random.choices(list(weights.keys()), weights=list(weights.values()))[0]


def _strip_placeholder_surname_from_family_members(
    family_setting: Dict[str, Any], player_name: str
) -> Dict[str, Any]:
    """Remove fake placeholder prefixes such as '测试' from generated family names."""
    if not player_name:
        return family_setting

    placeholder_prefix = next(
        (prefix for prefix in PLACEHOLDER_NAME_PREFIXES if player_name.startswith(prefix)),
        "",
    )
    if not placeholder_prefix:
        return family_setting

    members = family_setting.get("family_members")
    if not isinstance(members, list):
        return family_setting

    normalized_members = []
    for member in members:
        if not isinstance(member, dict):
            normalized_members.append(member)
            continue

        normalized_member = dict(member)
        name = normalized_member.get("name")
        if isinstance(name, str) and name.startswith(placeholder_prefix):
            stripped_name = name[len(placeholder_prefix) :].strip()
            if stripped_name:
                normalized_member["name"] = stripped_name
        normalized_members.append(normalized_member)

    normalized_setting = dict(family_setting)
    normalized_setting["family_members"] = normalized_members
    return normalized_setting


def _title_only_relationships(life_vision: str) -> List[Dict[str, str]]:
    """Return people the player explicitly chose to identify only by a title."""
    return [
        {
            "name": match.group("name"),
            "role": match.group("role") or "",
        }
        for match in TITLE_ONLY_RELATIONSHIP_RE.finditer(life_vision)
    ]


def _preserve_title_only_relationship_names(
    relationship: Dict[str, Any], life_vision: str
) -> Dict[str, Any]:
    """Prevent generated relationship data from assigning a legal name to a title-only person."""
    normalized = dict(relationship)
    generated_name = str(normalized.get("name") or "").strip()
    if not generated_name:
        return normalized

    context = " ".join(
        str(normalized.get(field) or "")
        for field in ("role", "relationship", "relationship_desc", "occupation")
    )
    for protected_person in _title_only_relationships(life_vision):
        canonical_name = protected_person["name"]
        protected_role = protected_person["role"]
        shares_surname = generated_name[0] == canonical_name[0]
        has_matching_role = not protected_role or protected_role in context
        if generated_name == canonical_name or not (shares_surname and has_matching_role):
            continue

        normalized["name"] = canonical_name
        for field in ("relationship", "relationship_desc", "description"):
            value = normalized.get(field)
            if isinstance(value, str):
                normalized[field] = value.replace(generated_name, canonical_name)
        break

    return normalized


def _family_role_label(member: Dict[str, Any]) -> str:
    """Return a stable family-role label without inferring a legal name."""
    role = " ".join(
        str(member.get(field) or "") for field in ("role", "relationship", "relationship_desc")
    )
    if "父" in role:
        return "父亲"
    if "母" in role:
        return "母亲"
    if "哥哥" in role:
        return "哥哥"
    if "姐姐" in role:
        return "姐姐"
    if "弟" in role:
        return "弟弟"
    if "妹" in role:
        return "妹妹"
    return ""


def _life_vision_mentions_family_role(life_vision: str, role_label: str) -> bool:
    if role_label in life_vision:
        return True
    return role_label in {"父亲", "母亲"} and "父母" in life_vision


def _preserve_explicit_family_member_names(
    family_setting: Dict[str, Any], life_vision: str
) -> Dict[str, Any]:
    """Do not turn unnamed family roles in the premise into invented legal names."""
    if not isinstance(life_vision, str) or not life_vision.strip():
        return family_setting

    members = family_setting.get("family_members")
    if not isinstance(members, list):
        return family_setting

    normalized_setting = dict(family_setting)
    normalized_members: list[Any] = []
    replacements: list[tuple[str, str]] = []
    for raw_member in members:
        if not isinstance(raw_member, dict):
            normalized_members.append(raw_member)
            continue

        member = dict(raw_member)
        generated_name = str(member.get("name") or "").strip()
        role_label = _family_role_label(member)
        if (
            generated_name
            and role_label
            and generated_name not in life_vision
            and _life_vision_mentions_family_role(life_vision, role_label)
        ):
            member["name"] = role_label
            replacements.append((generated_name, role_label))
        normalized_members.append(member)

    if not replacements:
        return family_setting

    for member in normalized_members:
        if not isinstance(member, dict):
            continue
        for field in ("relationship", "relationship_desc", "description"):
            value = member.get(field)
            if isinstance(value, str):
                for generated_name, role_label in replacements:
                    value = value.replace(generated_name, role_label)
                member[field] = value

    for field in ("family_description", "family_relationships"):
        value = normalized_setting.get(field)
        if isinstance(value, str):
            for generated_name, role_label in replacements:
                value = value.replace(generated_name, role_label)
            normalized_setting[field] = value
    normalized_setting["family_members"] = normalized_members
    return normalized_setting


def _extract_explicit_modern_year(life_vision: str) -> int:
    years = [
        int(match)
        for match in re.findall(r"(20[0-3][0-9])", life_vision)
        if 2000 <= int(match) <= 2039
    ]
    if years:
        return years[0]
    if "2020年代" in life_vision or "二零二" in life_vision:
        return 2024
    return 2024


def _life_vision_requires_modern_context(life_vision: str) -> bool:
    return any(cue in life_vision for cue in MODERN_LIFE_VISION_CUES)


def _life_vision_prefers_classical_context(life_vision: str) -> bool:
    return any(cue in life_vision for cue in ANTI_MODERN_LIFE_VISION_CUES)


def _era_setting_is_historical_conflict(era_setting: Dict[str, Any]) -> bool:
    year = era_setting.get("year")
    if isinstance(year, int) and year < 1900:
        return True

    text = " ".join(
        str(era_setting.get(key) or "") for key in ["era_name", "era_description", "world_context"]
    )
    return any(cue in text for cue in ANCIENT_ERA_CUES)


def _era_setting_has_modern_markers(era_setting: Dict[str, Any]) -> bool:
    year = era_setting.get("year")
    if isinstance(year, int) and year >= 1900:
        return True

    text = " ".join(
        str(era_setting.get(key) or "") for key in ["era_name", "era_description", "world_context"]
    )
    return any(
        cue in text for cue in ("现代", "当代", "互联网", "AI", "产品经理", "公司", "创业", "科技")
    )


def _era_setting_conflicts_with_modern_life_vision(
    era_setting: Dict[str, Any],
    life_vision: str,
) -> bool:
    if _life_vision_prefers_classical_context(life_vision):
        return _era_setting_has_modern_markers(era_setting)

    if not _life_vision_requires_modern_context(life_vision):
        return False

    return _era_setting_is_historical_conflict(era_setting)


def _classical_alignment_profile(year: int) -> Dict[str, str]:
    return {
        "era_name": f"{max(year, 800)}年前后的古代中国",
        "era_description": (
            "古代中国，围绕家族、师承与乡土关系展开，" "人物在秩序、道德与责任中成长。"
        ),
        "world_context": (
            "乡里结构、行会网络与家族责任主导的社会环境。"
            "日常生活依赖人工劳动与口耳相传的经验体系。"
        ),
    }


def _modern_alignment_profile(life_vision: str, year: int) -> Dict[str, str]:
    if any(cue in life_vision for cue in ("游戏", "开发者", "叙事设计", "音乐创作")):
        city = "上海" if "上海" in life_vision else "中国现代都市"
        return {
            "era_name": f"{year}年前后的{city}数字内容与独立游戏行业",
            "era_description": (
                f"{year}年前后的{city}现代都市生活，独立游戏、叙事设计、"
                "数字发行、AI创作工具和音乐制作生态快速发展。"
            ),
            "world_context": (
                "独立游戏团队、创作者社群、玩家社区和平台渠道共同塑造职业机会，"
                "主角需要在创意表达、项目管理、商业化压力和音乐叙事融合之间做取舍。"
            ),
        }

    return {
        "era_name": f"{year}年前后的中国互联网行业",
        "era_description": (
            f"{year}年前后的中国现代都市与互联网行业，移动互联网、AI工具、"
            "远程协作和平台型产品快速发展，适合产品经理成长线。"
        ),
        "world_context": (
            "中国互联网公司和创业团队竞争激烈，产品经理需要在用户研究、"
            "数据分析、AI协作和跨部门沟通之间做出取舍。"
        ),
    }


def _align_era_setting_with_life_vision(
    era_setting: Dict[str, Any],
    life_vision: str,
    feedback: Optional[str] = None,
) -> Dict[str, Any]:
    """Keep explicit modern career visions from drifting into historical eras."""
    _ = feedback
    if not _era_setting_conflicts_with_modern_life_vision(era_setting, life_vision):
        return era_setting

    if _life_vision_prefers_classical_context(life_vision):
        year = era_setting.get("year", 900)
        if isinstance(year, int):
            year = min(max(year, 800), 1899)
        else:
            year = 900

        profile = _classical_alignment_profile(year)
        aligned = dict(era_setting)
        aligned["year"] = year
        aligned.update(profile)
        aligned["_aligned_to_life_vision"] = True
        return aligned

    year = _extract_explicit_modern_year(life_vision)
    profile = _modern_alignment_profile(life_vision, year)
    aligned = dict(era_setting)
    aligned["year"] = year
    aligned.update(profile)
    aligned["_aligned_to_life_vision"] = True
    return aligned


class CharacterCreator:
    """Handles character and world creation using AI."""

    def __init__(self, ai_generator: Optional[EventGenerator] = None, language: str = "zh"):
        """
        Initialize character creator.

        Args:
            ai_generator: AI event generator
            language: Language code
        """
        self.ai_generator = ai_generator or EventGenerator()
        self.language = language

    def generate_story_origin(
        self,
        player_name: str,
        life_vision: str,
        previous_settings: Dict[str, Any],
        feedback: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Generate and validate one complete story-origin candidate."""
        prompt = get_story_origin_prompt(
            player_name=player_name,
            life_vision=life_vision,
            previous_settings=previous_settings,
            language=self.language,
            feedback=feedback,
        )
        previous = previous_settings.get("story_origin")
        previous_revision = (
            previous.get("revision", 0) if isinstance(previous, dict) else 0
        )
        if isinstance(previous_revision, bool) or not isinstance(previous_revision, int):
            previous_revision = 0
        next_revision = max(0, previous_revision) + 1
        explicit_constraints = "\n".join(
            part for part in (life_vision, feedback or "") if part
        )
        from src.ai.e2e_story_provider import deterministic_e2e_story_origin

        deterministic_candidate = deterministic_e2e_story_origin(
            life_vision=life_vision,
            feedback=feedback,
        )
        if deterministic_candidate is not None:
            deterministic_candidate["revision"] = next_revision
            return validate_story_origin(deterministic_candidate)

        last_error: Optional[Exception] = None
        deadline = time.monotonic() + _STORY_ORIGIN_DEADLINE_SECONDS

        for attempt in range(3):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("story_origin_generation_timeout") from last_error
            try:
                candidate = self.ai_generator.generate_completion_json(
                    prompt=prompt,
                    system_prompt=get_system_prompt("world_building", "en"),
                    temperature=0.9,
                    max_tokens=2048,
                    thinking=False,
                    allow_truncation_recovery=False,
                    request_timeout=remaining,
                    request_deadline=deadline,
                )
                if not isinstance(candidate, dict):
                    raise ValueError("invalid_story_origin")
                candidate = dict(candidate)
                candidate["revision"] = next_revision
                return validate_story_origin(
                    candidate, explicit_constraints=explicit_constraints
                )
            except (TypeError, ValueError, KeyError) as exc:
                last_error = exc
                logger.warning(
                    "Story origin candidate rejected on attempt %s/3: %s",
                    attempt + 1,
                    exc,
                )

        if time.monotonic() >= deadline:
            raise TimeoutError("story_origin_generation_timeout") from last_error
        raise ValueError("story_origin_generation_failed") from last_error

    def generate_setting(
        self,
        setting_type: str,
        player_name: str,
        life_vision: str,
        previous_settings: Dict[str, Any],
        feedback: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Generate a specific setting using AI.

        Args:
            setting_type: Type of setting to generate (era, age, gender, world, family, relationships, traits)
            player_name: Player's name
            life_vision: Player's life vision/desire
            previous_settings: Previously generated settings
            feedback: Optional feedback if regenerating

        Returns:
            Generated setting dictionary
        """
        prompt = get_character_setting_prompt(
            setting_type,
            player_name,
            life_vision,
            previous_settings,
            language=self.language,
            feedback=feedback,
        )

        # Allow more retries for all setting types
        max_retries = 3

        for attempt in range(max_retries):
            try:
                content = self.ai_generator.generate_completion(
                    prompt=prompt,
                    system_prompt=get_system_prompt("world_building", "en"),
                    temperature=1.0,  # Use 1.0 for better JSON stability with DeepSeek
                    max_tokens=4096,
                )

                # Unified JSON extraction (handles code blocks, regex fallback, etc.)
                result = extract_json(content)
                if result is None:
                    raise ValueError(f"Failed to extract JSON from response: {content[:200]}")

                if setting_type == "era":
                    result = _align_era_setting_with_life_vision(
                        result,
                        life_vision,
                        feedback=feedback,
                    )

                if setting_type == "world":
                    result = concise_generated_world(result, language=self.language)

                # Validate and calculate birth_year for age setting
                if setting_type == "age":
                    age = result.get("age", 22)
                    # Get era year from previous_settings
                    era_year = previous_settings.get("era", {}).get("year", 2024)
                    # Calculate correct birth_year
                    correct_birth_year = era_year - age
                    generated_birth_year = result.get("birth_year")

                    # If birth_year is missing or incorrect, fix it
                    if generated_birth_year is None or generated_birth_year != correct_birth_year:
                        if generated_birth_year is not None:
                            logger.warning(
                                f"Birth year mismatch: AI generated {generated_birth_year}, should be {correct_birth_year}. Correcting..."
                            )
                        result["birth_year"] = correct_birth_year
                        logger.debug(
                            f"Set birth_year to {correct_birth_year} (era: {era_year}, age: {age})"
                        )

                if setting_type == "family":
                    result = _strip_placeholder_surname_from_family_members(result, player_name)
                    result = _preserve_explicit_family_member_names(result, life_vision)

                if setting_type in ("family", "traits"):
                    for key, value in result.items():
                        if isinstance(value, str):
                            result[key] = opening_profile_text(value)
                    if isinstance(result.get("family_members"), list):
                        result["family_members"] = [
                            opening_person(member) if isinstance(member, dict) else member
                            for member in result["family_members"]
                        ]

                return result

            except (json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
                if attempt < max_retries - 1:
                    logger.warning(
                        f"Failed to generate {setting_type} (attempt {attempt + 1}/{max_retries}): {e}, retrying..."
                    )
                    continue
                else:
                    logger.error(
                        f"Failed to generate {setting_type} after {max_retries} attempts: {e}"
                    )
                    logger.error(f"Error type: {type(e).__name__}, Error details: {str(e)}")
                    fallback = self._get_fallback_setting(setting_type)
                    # Mark as fallback for debugging
                    fallback["_is_fallback"] = True
                    fallback["_error"] = f"{type(e).__name__}: {str(e)}"
                    logger.warning(f"Using fallback for {setting_type}: {fallback}")
                    return fallback
            except Exception as e:
                # The client already decided whether the transport could retry.
                if attempt < max_retries - 1 and not isinstance(e, PROVIDER_STOP_ERRORS):
                    logger.warning(
                        f"Failed to generate {setting_type} (attempt {attempt + 1}/{max_retries}): {e}, retrying..."
                    )
                    continue
                else:
                    logger.exception(
                        f"Unexpected error generating {setting_type} on attempt {attempt + 1}: {e}"
                    )
                    logger.error(f"Error type: {type(e).__name__}, Error details: {str(e)}")
                    fallback = self._get_fallback_setting(setting_type)
                    # Mark as fallback for debugging
                    fallback["_is_fallback"] = True
                    fallback["_error"] = f"{type(e).__name__}: {str(e)}"
                    logger.warning(f"Using fallback for {setting_type}: {fallback}")
                    return fallback

        # Should not reach here, but just in case
        fallback = self._get_fallback_setting(setting_type)
        return fallback

    def generate_single_relationship_person(
        self,
        player_name: str,
        life_vision: str,
        previous_settings: Dict[str, Any],
        existing_people: List[Dict[str, Any]],
        person_index: int,
        total_needed: int,
        feedback: Optional[str] = None,
        *,
        allow_fallback: bool = True,
    ) -> Dict[str, Any]:
        """
        Generate a single relationship person with rich attributes.

        Args:
            player_name: Player's name
            life_vision: Player's life vision
            previous_settings: Previously generated settings
            existing_people: List of already generated people
            person_index: Current person index (0-based)
            total_needed: Total number of people needed
            feedback: Optional feedback for regeneration
            allow_fallback: Only manual creation may substitute a placeholder.

        Returns:
            Rich character dictionary with full CharacterState attributes
        """
        max_retries = RELATIONSHIP_PERSON_ATTEMPTS
        last_error = ""
        is_zh = self.language == "zh"

        for attempt in range(max_retries):
            try:
                # 构建 prompt，如果有上次失败信息则注入
                prompt = get_relationship_person_prompt(
                    player_name=player_name,
                    life_vision=life_vision,
                    previous_settings=previous_settings,
                    existing_people=existing_people,
                    person_index=person_index,
                    total_needed=total_needed,
                    language=self.language,
                    feedback=feedback,
                )
                title_only_people = _title_only_relationships(life_vision)
                if title_only_people:
                    protected_names = "、".join(person["name"] for person in title_only_people)
                    if is_zh:
                        prompt += (
                            "\n\n【玩家明确的称谓约束】"
                            f"以下人物只能使用其已给出的称谓，禁止擅自补充姓名：{protected_names}。"
                        )
                    else:
                        prompt += (
                            "\n\n[Player-specified title-only identities] "
                            f"Use these names exactly and do not invent legal names: {protected_names}."
                        )

                # ★ 错误反馈注入：重试时追加上次失败原因
                if attempt > 0 and last_error:
                    if is_zh:
                        error_feedback = f"\n\n【上次生成失败，原因：{last_error}。请避免同样的问题，确保输出格式正确。】"
                    else:
                        error_feedback = f"\n\n[Previous generation failed. Reason: {last_error}. Please avoid the same issue and ensure correct output format.]"
                    prompt += error_feedback

                result = self.ai_generator.generate_completion_json(
                    prompt=prompt,
                    system_prompt=get_system_prompt("relationship_designer", "en"),
                    language=self.language,
                    temperature=0.9,
                    max_tokens=4096,  # Increased for richer attributes
                )

                if not result:
                    raise ValueError("AI returned no valid JSON")

                # Validate required fields
                if not result.get("name") or not result.get("role"):
                    raise ValueError("Missing required fields: name or role")

                # Ensure backward compatibility - add 'relationship' field
                if "relationship_desc" in result and "relationship" not in result:
                    result["relationship"] = result["relationship_desc"]
                elif "relationship" in result and "relationship_desc" not in result:
                    result["relationship_desc"] = result["relationship"]

                result = opening_person(_preserve_title_only_relationship_names(result, life_vision))

                # Set defaults for missing optional fields
                result.setdefault("age", 25)
                result.setdefault("gender", "")
                result.setdefault("occupation", "")
                result.setdefault("personality_traits", [])
                result.setdefault("temperament", "balanced")
                result.setdefault("mood", 60)
                result.setdefault("mood_stability", 70)
                result.setdefault("social_status", "ordinary")
                result.setdefault("influence", 30)
                result.setdefault("competence", 50)
                result.setdefault("specialty", [])
                result.setdefault("affinity", 55)
                result.setdefault("trust", 50)
                result.setdefault("respect", 50)

                # 自动分配隐藏属性（不暴露给用户）
                result.setdefault("sexual_orientation", assign_sexual_orientation())
                result.setdefault("relationship_status", "single")
                result.setdefault("romantic_interest", "")
                result.setdefault("has_external_obstacle", False)
                result.setdefault("peak_affinity", result.get("affinity", 55))
                result.setdefault("triggered_events", [])

                # Check for forbidden phrases
                forbidden_phrases = [
                    "有一些朋友",
                    "几个朋友",
                    "一些朋友",
                    "some friends",
                    "a few friends",
                ]
                relationship_text = result.get("relationship_desc", "").lower()
                if any(phrase in relationship_text for phrase in forbidden_phrases):
                    raise ValueError("Contains forbidden vague phrases")

                # ★ 成功生成，返回结果
                logger.debug(
                    f"Successfully generated relationship person {person_index + 1} on attempt {attempt + 1}"
                )
                return result

            except (json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
                last_error = str(e)
                if attempt < max_retries - 1:
                    logger.warning(
                        f"Failed to generate relationship person {person_index + 1} (attempt {attempt + 1}/{max_retries}): {e}, retrying..."
                    )
                    continue
                elif not allow_fallback:
                    raise
                else:
                    logger.error(
                        f"Failed to generate relationship person {person_index + 1} after {max_retries} attempts: {e}"
                    )
                    # Return a fallback with rich attributes
                    return {
                        "name": (
                            f"人物{person_index + 1}" if is_zh else f"Person{person_index + 1}"
                        ),
                        "role": "朋友" if is_zh else "Friend",
                        "relationship": (
                            "与玩家关系密切，经常交流互动。"
                            if is_zh
                            else "Close relationship with the player, frequent interaction."
                        ),
                        "relationship_desc": (
                            "与玩家关系密切，经常交流互动。"
                            if is_zh
                            else "Close relationship with the player, frequent interaction."
                        ),
                        "age": 25,
                        "gender": "",
                        "occupation": "",
                        "personality_traits": (
                            ["友善", "热心"] if is_zh else ["friendly", "helpful"]
                        ),
                        "temperament": "balanced",
                        "mood": 60,
                        "mood_stability": 70,
                        "social_status": "ordinary",
                        "influence": 30,
                        "competence": 50,
                        "specialty": [],
                        "affinity": 55,
                        "trust": 50,
                        "respect": 50,
                        "sexual_orientation": assign_sexual_orientation(),
                        "relationship_status": "single",
                        "romantic_interest": "",
                        "has_external_obstacle": False,
                        "peak_affinity": 55,
                        "triggered_events": [],
                    }
            except GenerationBudgetError:
                # The optional round helper can skip this person. Retrying here
                # would turn a capped request into a persisted placeholder NPC.
                raise
            except Exception as e:
                # Unexpected error - log with stack trace
                last_error = str(e)
                if attempt < max_retries - 1 and not isinstance(e, PROVIDER_STOP_ERRORS):
                    logger.warning(
                        f"Failed to generate relationship person {person_index + 1} (attempt {attempt + 1}/{max_retries}): {e}, retrying..."
                    )
                    continue
                elif not allow_fallback:
                    raise
                else:
                    logger.exception(
                        f"Unexpected error generating relationship person {person_index + 1} on attempt {attempt + 1}: {e}"
                    )
                    # Return a fallback with rich attributes
                    return {
                        "name": (
                            f"人物{person_index + 1}" if is_zh else f"Person{person_index + 1}"
                        ),
                        "role": "朋友" if is_zh else "Friend",
                        "relationship": (
                            "与玩家关系密切，经常交流互动。"
                            if is_zh
                            else "Close relationship with the player, frequent interaction."
                        ),
                        "relationship_desc": (
                            "与玩家关系密切，经常交流互动。"
                            if is_zh
                            else "Close relationship with the player, frequent interaction."
                        ),
                        "age": 25,
                        "gender": "",
                        "occupation": "",
                        "personality_traits": (
                            ["友善", "热心"] if is_zh else ["friendly", "helpful"]
                        ),
                        "temperament": "balanced",
                        "mood": 60,
                        "mood_stability": 70,
                        "social_status": "ordinary",
                        "influence": 30,
                        "competence": 50,
                        "specialty": [],
                        "affinity": 55,
                        "trust": 50,
                        "respect": 50,
                        "sexual_orientation": assign_sexual_orientation(),
                        "relationship_status": "single",
                        "romantic_interest": "",
                        "has_external_obstacle": False,
                        "peak_affinity": 55,
                        "triggered_events": [],
                    }
        # This should never be reached, but mypy requires it
        return {}  # type: ignore[return-value]

    def generate_relationships_summary(
        self,
        player_name: str,
        life_vision: str,
        previous_settings: Dict[str, Any],
        key_people: List[Dict[str, Any]],
    ) -> str:
        """
        Generate relationships_description summary after all people are generated.

        Args:
            player_name: Player's name
            life_vision: Player's life vision
            previous_settings: Previously generated settings
            key_people: List of all generated people

        Returns:
            Detailed relationships description (100-150 words)
        """
        prompt = get_relationships_summary_prompt(
            player_name=player_name,
            life_vision=life_vision,
            previous_settings=previous_settings,
            key_people=key_people,
            language=self.language,
        )

        try:
            result = self.ai_generator.generate_completion_json(
                prompt=prompt,
                system_prompt=get_system_prompt("narrative_writer", "en"),
                language=self.language,
                temperature=0.8,
                max_tokens=4096,
            )

            if result:
                summary = str(result.get("relationships_description") or "")
                profile = opening_profile_text(summary)
                if profile and (
                    profile == summary
                    or all(person.get("name", "") in profile for person in key_people)
                ):
                    return profile
                # Fall back to the cast without narrating unplayed scenes.
            else:
                raise ValueError("AI returned no valid JSON for relationships summary")
        except (json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
            logger.warning(f"Failed to generate relationships summary: {e}")
            # Fall through to generate fallback summary
        except Exception as e:
            logger.exception(f"Unexpected error generating relationships summary: {e}")

        # Generate fallback summary from key_people
        if self.language == "zh":
            if key_people:
                cast = "、".join(
                    f"{p['name']}（{p.get('role') or '关键人物'}）"
                    for p in key_people if p.get("name")
                )
                return f"{len(key_people)}位关键人物：{cast}。"
            else:
                return "玩家在社会中建立了多种关系，这些关系对玩家的发展有重要影响。"
        else:
            if key_people:
                cast = ", ".join(
                    f"{p['name']} ({p.get('role') or 'key person'})"
                    for p in key_people if p.get("name")
                )
                return f"{len(key_people)} key people: {cast}."
            else:
                return "The player has established various relationships in society, which have important impacts on development."

    def generate_initial_attributes(
        self, character_settings: Dict[str, Any], language: str = "zh"
    ) -> Dict[str, int]:
        """
        Generate initial core attributes (energy, mood, knowledge) based on character traits.

        Args:
            character_settings: Complete character settings dictionary
            language: Language code

        Returns:
            Dictionary with energy, mood, and knowledge values
        """
        prompt = get_initial_attributes_prompt(character_settings, language)

        try:
            age = character_settings.get("age", {}).get("age", 22)
            family_economy = character_settings.get("family", {}).get("family_economy", "")
            logger.debug(f"开始生成初始属性: age={age}, family_economy={family_economy}")
            result = self.ai_generator.generate_completion_json(
                prompt=prompt,
                system_prompt=get_system_prompt("attribute_generator", "en"),
                language=language,
                temperature=0.7,
                max_tokens=4096,
            )

            if not result:
                raise ValueError("AI returned no valid JSON for attributes")

            logger.debug(f"AI属性生成响应: {result}")

            # Validate and clamp values
            energy = max(0, min(100, result.get("energy", 70)))
            mood = max(0, min(100, result.get("mood", 60)))
            knowledge = max(0, min(100, result.get("knowledge", 50)))

            return {
                "energy": energy,
                "mood": mood,
                "knowledge": knowledge,
            }
        except (json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
            logger.warning(f"AI生成初始属性失败: {e}")
            # Fall through to rule-based generation
        except Exception as e:
            logger.exception(f"AI生成初始属性失败 (unexpected): {e}")

        # Fallback: use rule-based generation
        traits = character_settings.get("traits", {})
        logger.debug(
            f"Fallback到规则生成, traits类型: {type(traits)}, keys: {list(traits.keys()) if isinstance(traits, dict) else 'N/A'}"
        )
        return self._generate_attributes_from_traits_rules(traits, character_settings)

    def _generate_attributes_from_traits_rules(
        self,
        traits: Dict[str, Any],
        character_settings: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, int]:
        """
        Generate attributes using rule-based approach as fallback.

        Args:
            traits: Character traits dictionary
            character_settings: Complete character settings (optional)

        Returns:
            Dictionary with energy, mood, and knowledge values
        """
        logger.debug(f"规则生成属性开始: traits_type={type(traits)}")
        # Default values
        energy = 70
        mood = 60
        knowledge = 50

        # 辅助函数：将 traits 值转换为小写字符串
        def to_lower_str(value) -> str:
            if isinstance(value, list):
                return " ".join(str(v).lower() for v in value)
            elif isinstance(value, str):
                return value.lower()
            else:
                return str(value).lower() if value else ""

        personality = to_lower_str(traits.get("personality", ""))
        abilities = to_lower_str(traits.get("abilities", ""))
        strengths = to_lower_str(traits.get("strengths", ""))
        weaknesses = to_lower_str(traits.get("weaknesses", ""))
        logger.debug(
            f"规则生成参数: personality={personality[:50]}..., abilities={abilities[:50]}..."
        )

        # Rule-based adjustments
        # Energy: based on age and physical traits
        if any(word in personality for word in ["活力", "精力充沛", "active", "energetic"]):
            energy += 10
        if any(word in personality for word in ["体弱", "虚弱", "weak", "frail"]):
            energy -= 15

        # Mood: based on personality
        if any(
            word in personality
            for word in ["乐观", "开朗", "积极", "optimistic", "cheerful", "positive"]
        ):
            mood += 15
        if any(
            word in personality
            for word in [
                "悲观",
                "内向",
                "消极",
                "pessimistic",
                "introverted",
                "negative",
            ]
        ):
            mood -= 15
        if any(word in strengths for word in ["自信", "自信", "confident"]):
            mood += 10

        # Knowledge: based on abilities and traits
        if any(
            word in abilities
            for word in ["聪明", "智慧", "博学", "smart", "intelligent", "learned"]
        ):
            knowledge += 20
        if any(word in abilities for word in ["天才", "天赋", "genius", "talented"]):
            knowledge += 15
        if any(
            word in weaknesses for word in ["缺乏经验", "无知", "lack of experience", "ignorant"]
        ):
            knowledge -= 20

        # Clamp values
        energy = max(30, min(100, energy))
        mood = max(30, min(100, mood))
        knowledge = max(20, min(100, knowledge))

        result = {
            "energy": energy,
            "mood": mood,
            "knowledge": knowledge,
        }
        logger.debug(f"规则生成属性完成: {result}")
        return result

    @staticmethod
    def _format_family_members(members: list, language: str = "zh") -> str:
        """Format family_members list, handling both str and dict formats."""
        if not members:
            return "无" if language == "zh" else "None"
        sep = "、" if language == "zh" else ", "
        if isinstance(members[0], dict):
            parts = [
                (
                    f"{m.get('name', '')}（{m.get('role', '')}）"
                    if language == "zh"
                    else f"{m.get('name', '')} ({m.get('role', '')})"
                )
                for m in members
                if m.get("name")
            ]
            return sep.join(parts) if parts else ("无" if language == "zh" else "None")
        return sep.join(str(m) for m in members)

    def _get_fallback_setting(self, setting_type: str) -> Dict[str, Any]:
        """Get fallback setting if AI generation fails."""
        if self.language == "zh":
            fallbacks = {
                "era": {
                    "year": 2024,
                    "era_description": "现代",
                    "world_context": "现代社会",
                },
                "age": {"age": 22, "birth_year": 2002, "age_description": "青年"},
                "gender": {"gender": "男", "gender_description": "男性"},
                "world": {
                    "world_description": "现代社会",
                    "technology_level": "现代科技",
                    "social_system": "现代社会制度",
                    "economy": "市场经济",
                },
                "family": {
                    "family_description": "普通家庭",
                    "family_members": ["父母"],
                    "family_economy": "中等",
                    "family_relationships": "和睦",
                },
                "relationships": {
                    "relationships_description": "玩家在社会中建立了多种关系，包括大学室友、导师、同事等关键人物，这些关系对玩家的发展有重要影响。",
                    "key_people": [
                        {
                            "name": "张明",
                            "role": "大学室友",
                            "relationship": "大学四年同住一室，性格互补，经常一起讨论人生规划",
                        },
                        {
                            "name": "李华",
                            "role": "高中同学",
                            "relationship": "高中时期的好友，现在在同一城市工作，周末常聚",
                        },
                        {
                            "name": "王教授",
                            "role": "大学导师",
                            "relationship": "在专业领域给予指导，对玩家的职业发展有重要影响",
                        },
                    ],
                },
                "traits": {
                    "traits_description": "普通青年",
                    "personality": "开朗",
                    "abilities": "学习能力强",
                    "interests": "广泛",
                    "strengths": "适应力强",
                    "weaknesses": "经验不足",
                },
            }
        else:
            fallbacks = {
                "era": {
                    "year": 2024,
                    "era_description": "Modern era",
                    "world_context": "Modern world",
                },
                "age": {
                    "age": 22,
                    "birth_year": 2002,
                    "age_description": "Young adult",
                },
                "gender": {"gender": "Male", "gender_description": "Male"},
                "world": {
                    "world_description": "Modern society",
                    "technology_level": "Modern technology",
                    "social_system": "Modern social system",
                    "economy": "Market economy",
                },
                "family": {
                    "family_description": "Average family",
                    "family_members": ["Parents"],
                    "family_economy": "Middle class",
                    "family_relationships": "Harmonious",
                },
                "relationships": {
                    "relationships_description": "The player has established various relationships in society, including college roommates, mentors, colleagues and other key people, which have important impacts on development.",
                    "key_people": [
                        {
                            "name": "Zhang Ming",
                            "role": "College Roommate",
                            "relationship": "Lived together for four years in college, complementary personalities, often discuss life plans",
                        },
                        {
                            "name": "Li Hua",
                            "role": "High School Classmate",
                            "relationship": "Friend from high school, now working in the same city, meet on weekends",
                        },
                        {
                            "name": "Professor Wang",
                            "role": "College Mentor",
                            "relationship": "Provides guidance in professional field, has important impact on career development",
                        },
                    ],
                },
                "traits": {
                    "traits_description": "Average young adult",
                    "personality": "Cheerful",
                    "abilities": "Strong learning ability",
                    "interests": "Wide range",
                    "strengths": "Strong adaptability",
                    "weaknesses": "Lack of experience",
                },
            }

        return fallbacks.get(setting_type, {})  # type: ignore[return-value]

    def generate_opening_story(
        self,
        character_settings: Dict[str, Any],
        player_name: str,
        life_vision: str,
        *,
        stream_callback: Optional[Callable[[str], None]] = None,
        request_deadline: Optional[float] = None,
        preview_only: bool = False,
    ) -> Union[str, Iterator[Any]]:
        """
        Generate an opening story based on all character settings.
        Uses streaming to return story text progressively.

        Args:
            character_settings: All character settings
            player_name: Player's name
            life_vision: Player's life vision
            preview_only: Only publish a stable introduction through the callback.
                The caller validates the returned story before delivering the rest.

        Returns:
            With a callback, return the complete story after the provider stops.
            Without a callback, preserve the raw iterator interface.
        """
        era = character_settings.get("era", {})
        age_info = character_settings.get("age", {})
        gender = character_settings.get("gender", {})
        family = character_settings.get("family", {})

        formatted_members = self._format_family_members(
            family.get("family_members", []), self.language
        )
        quality = getattr(self.ai_generator, "quality_level", None) or "expert"
        budget = resolve_scene_budget(NarrativeKind.OPENING, quality, self.language)
        tracker = GenerationCallTracker(budget, deadline=request_deadline)
        length_requirement = f"{format_length_requirement(budget)}. {format_length_guard(budget)}"

        prompt = get_opening_story_prompt(
            character_settings=character_settings,
            player_name=player_name,
            life_vision=life_vision,
            formatted_family_members=formatted_members,
            language=self.language,
            length_requirement=length_requirement,
        )

        request: Dict[str, Any] = {
            "system_prompt": (
                "You are a skilled storyteller. Create engaging narrative openings "
                "based on character backgrounds."
            ),
            "temperature": 0.9,
            "max_tokens": budget.max_output_tokens,
            "thinking": False,
            "generation_tracker": tracker,
        }
        preview = ""
        pending = ""
        hold = False
        started = False

        def forward(text: str) -> None:
            nonlocal preview, pending, hold, started
            if not text or stream_callback is None:
                return
            started = True
            if hold:
                return
            # Preview a short introduction immediately. Keep the rest private
            # until the whole opening (including recovered prose) fits.
            if preview_only and pending.endswith(".") and text[0].isspace():
                # One character confirms the previous sentence. The following
                # packet may be longer than the entire preview allowance.
                text = text[0]
            fragment = text if preview else (pending + text).lstrip()
            if not preview and fragment and hold_preview(fragment):
                hold = True
                return
            if (
                (preview_only and budget.exceeds_absolute_limit(fragment))
                or measure_narrative_length(preview + fragment, self.language) > budget.length.target_min // 4
            ):
                hold = True
                return
            if preview_only:
                # Only commit a delimiter that is also a claim boundary.
                # A dot at the packet edge may still be part of an ellipsis.
                boundary = re.search(r"[!?。！？;；\n]|\.(?=\s)", fragment)
                # One SDK packet can contain both the introduction and a cut
                # ending. A partial packet can also split an interface command.
                if boundary:
                    fragment = fragment[:boundary.end()]
                elif (
                    budget.length.unit != "words"
                    or not fragment[-1:].isspace()
                    # A space inside Chinese prose or dialogue is not a
                    # committed word boundary, even in an English opening.
                    or re.search(r"[\u4e00-\u9fff]", fragment)
                ):
                    pending = fragment
                    return
                # Only a prefix we actually publish can constrain a later repair.
                if hold_for_professional_context(fragment) or contains_interface_instruction(fragment):
                    hold = True
                    return
            else:
                boundary = re.search(r"[.!?。！？\n]", fragment)
            # An English word boundary can already be visible during recovery.
            # Once a preview is sent, only the accepted story can extend it.
            hold = preview_only or boundary is not None
            if boundary:
                fragment = fragment.rstrip()
            preview += fragment
            if fragment:
                stream_callback(fragment)

        def generate(user_prompt: str) -> str:
            nonlocal hold
            story = self.ai_generator.generate_completion(
                **request, prompt=user_prompt, language=self.language,
                stream_callback=forward, request_timeout=tracker.cap_timeout(),
            )
            hold = True
            try:
                return require_narrative(story, "opening_story")
            except MissingNarrativeBody:
                observe_story(
                    story, entry="opening", phase="normalize", old_action="reject",
                    language=self.language, owner=self.ai_generator, budget=budget,
                )
                raise

        try:
            if stream_callback is None:
                stream = self.ai_generator.generate_stream(
                    **request, prompt=prompt, request_timeout=tracker.cap_timeout()
                )
                return opening_stream(iter(stream))
            story = generate_bounded_prose(
                prompt, tracker, generate, opening_preview=lambda: preview,
                shadow_owner=self.ai_generator,
            )
            observe_story(
                story, entry="opening", phase="length", old_action="accept", language=self.language,
                owner=self.ai_generator, settings=character_settings, player=player_name,
                budget=budget, protected_prefix=preview,
            )
            if not preview_only and len(story) > len(preview):
                stream_callback(story[len(preview):])
            return story
        except Exception as exc:
            # Preserve the local fallback for an initial provider outage. Never
            # replace a streamed prefix, filtered text or failed recovery with it.
            if stream_callback is not None and (
                started or not isinstance(exc, openai.APIError)
            ):
                raise
            logger.warning("Opening story unavailable (%s), using fallback", type(exc).__name__)

        # Return a fallback story
        if self.language == "zh":
            return iter(
                [
                    f"在{era.get('year', '某个')}年的{era.get('era_description', '某个时代')}，{player_name}站在人生的十字路口。{age_info.get('age', '年轻')}岁的{gender.get('gender', 'TA')}，心中怀揣着{life_vision}的梦想，即将开启一段全新的人生旅程..."
                ]
            )
        else:
            return iter(
                [
                    f"In the year {era.get('year', 'of a certain era')}, {player_name} stands at a crossroads. At {age_info.get('age', 'young')} years old, with a dream of {life_vision}, {gender.get('gender', 'they')} are about to embark on a new life journey..."
                ]
            )

    def generate_family_members_details(
        self, old_format_members: list, character_settings: dict, player_name: str
    ) -> list:
        """
        将旧格式的家庭成员列表升级为新格式。

        Args:
            old_format_members: 旧格式的家庭成员列表，如 ["父母", "弟弟"]
            character_settings: 角色设定字典
            player_name: 玩家名称

        Returns:
            新格式的家庭成员列表，包含 name, role, relationship
        """
        era_info = character_settings.get("era", {})
        family_desc = character_settings.get("family", {}).get("family_description", "")

        prompt = f"""请为以下家庭成员生成具体姓名。

主角姓名：{player_name}
时代背景：{era_info.get('era_description', '现代')}
家庭描述：{family_desc}
家庭成员：{', '.join(old_format_members)}

请为每个家庭成员生成具体姓名，返回JSON格式：
{{{{
    "members": [
        {{"name": "全名", "role": "角色（如父亲、母亲）", "relationship": "与主角的关系描述"}}
    ]
}}}}

**⚠️ 命名规则 - 必须严格匹配时代和地域文化：**
- 古代中国：使用古风名字，如"李青云"、"王婉儿"、"赵明轩"
- 现代中国：使用现代中文名字，如"张伟"、"李娜"、"王明"
- 民国时期：使用民国风格名字，如"林徽音"、"陈独秀"
- 欧美西方：使用英文名字，如"John Smith"、"Emma Watson"
- 日本：使用日文名字，如"田中一郎"、"佐藤美咲"
- 韩国：使用韩文名字，如"金智秀"、"朴俊浩"

注意：
- 姓名必须严格符合时代背景和地域文化
- 如果主角有姓，父母应该同姓（除非母亲娘家姓）
- 只返回JSON，不要其他内容"""

        try:
            data = self.ai_generator.generate_completion_json(
                prompt=prompt,
                system_prompt="你是一个人物信息生成器，生成符合背景设定的具体人物信息。",
                temperature=0.7,
                max_tokens=4096,  # Increased for detailed family info
            )
            if data:
                return data.get("members", [])  # type: ignore[no-any-return]
        except (json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
            logger.warning(f"生成家庭成员详情失败: {e}")
        except Exception as e:
            logger.exception(f"生成家庭成员详情失败 (unexpected): {e}")

        return []

    def check_and_fix_missing_attributes(self, player_state) -> None:
        """
        检测并修复角色设定中缺失的属性。

        检测项目：
        1. family_members - 旧格式（字符串数组）需要升级为新格式（对象数组，包含具体姓名）
        2. birth_year - 如果缺失，根据 era.year 和 age.age 计算

        Args:
            player_state: PlayerState 实例
        """
        if not player_state or not player_state.character_settings:
            return

        character_settings = player_state.character_settings
        fixed_any = False

        # 1. 检查并修复 birth_year
        if "age" in character_settings:
            age_info = character_settings["age"]
            if "birth_year" not in age_info or age_info["birth_year"] is None:
                era_year = character_settings.get("era", {}).get("year", 2024)
                age = age_info.get("age", 22)
                birth_year = era_year - age
                age_info["birth_year"] = birth_year
                fixed_any = True
                logger.debug(f"修复缺失的 birth_year: {birth_year} (时代: {era_year}, 年龄: {age})")

        # 2. 检查并修复 family_members 格式
        if "family" in character_settings:
            family = character_settings["family"]
            raw_members = family.get("family_members", [])

            if raw_members and isinstance(raw_members[0], str):
                logger.debug(f"检测到旧格式 family_members: {raw_members}，尝试升级...")

                try:
                    player_name = player_state.player_name or "主角"
                    new_members = self.generate_family_members_details(
                        raw_members, character_settings, player_name
                    )
                    if new_members:
                        family["family_members"] = _preserve_explicit_family_member_names(
                            {"family_members": new_members},
                            getattr(player_state, "life_vision", ""),
                        )["family_members"]
                        fixed_any = True
                        logger.debug(
                            "升级 family_members 成功: "
                            f"{[m.get('name') for m in family['family_members'] if isinstance(m, dict)]}"
                        )

                        for member in family["family_members"]:
                            if not isinstance(member, dict):
                                continue
                            name = member.get("name", "")
                            if name and name not in player_state.relationships:
                                player_state.relationships[name] = 60
                                logger.debug(f"添加家庭成员到关系列表: {name}")
                except (json.JSONDecodeError, ValueError, TypeError, KeyError) as e:
                    logger.warning(f"升级 family_members 失败: {e}")
                except Exception as e:
                    logger.exception(f"升级 family_members 失败 (unexpected): {e}")

        if fixed_any:
            logger.debug("角色设定属性已修复")
