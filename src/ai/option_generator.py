"""Option generation and validation service.

Handles option generation for existing stories (Step 2 of the two-stage pipeline),
relationship name validation/fixing, and event quality checks.
"""

import logging
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from pydantic_core import SchemaValidator, core_schema

from src.ai.budgets import (
    DisplayBudget,
    GenerationCallTracker,
    GenerationOperation,
    measure_option_length,
    resolve_display_budget,
)
from src.ai.client import AIClient
from src.ai.long_story_context import (
    DynamicContextParts,
    LongStoryContextBuilder,
    is_deepseek_v4_model,
    prepend_history_prefix,
)
from src.ai.daily_scene import recent_decisions
from src.ai.models import EventOption, GameEvent
from src.ai.quick_validator import QuickValidator
from src.ai.system_prompts import get_system_prompt
from src.ai.utils import extract_json
from src.game.constants import GENERIC_CHARACTER_NAMES, GENERIC_OPTION_TEXTS
from src.game.daily_timeline import is_daily_timeline
from src.game.daily_transition import prepare_daily_option_transitions
from src.game.relationship_authority import normalize_relationships_settings
from src.observability.story_delivery import model_phase, note_option_fallback, note_option_repair
from src.observability.story_policy_shadow import observe_story

if TYPE_CHECKING:
    from src.ai.round_options import RoundOptionRecovery

logger = logging.getLogger(__name__)

OPTION_GENERATION_REQUEST_TIMEOUT_SECONDS = 45.0
RESOURCE_EFFECT_LIMIT = 30

# Require a base character beyond controls, ignorable characters and combining
# marks. Match the check key only; keep accents and emoji joiners in the label.
_OPTION_BASE = SchemaValidator(
    core_schema.str_schema(pattern=r"[^\p{Default_Ignorable_Code_Point}\p{Cc}\p{Cf}\p{Mn}\p{Me}]")
)
_IGNORABLE = SchemaValidator(core_schema.str_schema(pattern=r"\p{Default_Ignorable_Code_Point}"))


def _replacement_key(text: str) -> str:
    """Do not promote a visually identical command. Keep the display text untouched."""
    return "".join(ch for ch in text if not _IGNORABLE.isinstance_python(ch))


def _normalize_option_text(text: str) -> str:
    """Normalize option text for deduplication and recommendation matching."""
    return re.sub(r"[\s，。！？、,.!?]+", "", text).lower()


def published_option_key(text: str) -> str:
    """Validate a label's visible base without changing what the reader sees."""
    key = _normalize_option_text(_replacement_key(text))
    return key if _OPTION_BASE.isinstance_python(key) else ""


# Limit additional equality checks to plain labels. Joiners and variation
# selectors can distinguish emoji or change the shaping of complex scripts.
_PLAIN_LABEL = SchemaValidator(
    core_schema.str_schema(pattern=r"^[\p{Script=Han}\p{Script=Latin}\p{Nd}\p{P}\p{Zs}]+$")
)

_HAN_VARIANT = SchemaValidator(
    core_schema.str_schema(pattern=r"\p{Script=Han}[\uFE00-\uFE0D\x{E0100}-\x{E01EF}]")
)


def _fresh_label(text: str) -> str:
    # A braille blank has width but no dots. Never change the displayed text.
    if not published_option_key(text.replace("\u2800", "")):
        return ""
    visible = _replacement_key(text).strip()
    if not _PLAIN_LABEL.isinstance_python(visible):
        return text
    # Identical base ideographs may explicitly request different glyphs.
    return "".join(
        ch for i, ch in enumerate(text)
        if not _IGNORABLE.isinstance_python(ch) or (i > 0 and _HAN_VARIANT.isinstance_python(text[i - 1:i + 1]))
    ).strip()


# Match generic choices as whole actions. "rest" inside "forest" and the
# verb in "Study the sealed letter" do not make the choice generic.
_GENERIC_EN = re.compile(
    r"\b(?:" + "|".join(map(re.escape, GENERIC_OPTION_TEXTS["en"])) + r")\b"
)
_GENERIC_ZH = re.compile("|".join(map(re.escape, GENERIC_OPTION_TEXTS["zh"])))
_FILLER_EN = frozenset(
    "a an the to for some now just it this that about on over and or take have keep "
    "maintain stay go do again more hard harder while little bit longer going doing "
    "things as they are focus get back briefly quietly first then ahead further".split()
)
_FILLER_ZH = re.compile(
    r"保持平常心|一会儿?|一下子?|好好|继续|努力|暂时|暂且|选择|原地|一点|一阵|再说"
    r"|然后|或者|还是|先|再|去|多|下|吧|了|就|和|或"
)


def _is_generic_option(text: str, language: str) -> bool:
    if language == "zh":
        compact = re.sub(r"[\W_]+", "", text)
        rest, count = _GENERIC_ZH.subn("", compact)
        return count > 0 and not _FILLER_ZH.sub("", rest)
    words = " ".join(re.findall(r"[^\W_]+", text.casefold()))
    rest, count = _GENERIC_EN.subn(" ", words)
    return count > 0 and all(word in _FILLER_EN for word in rest.split())


def unverified_relationship_names(
    scores: dict[str, int], story: str, available_people: list[str], language: str,
    *, legacy_final: bool = False,
) -> list[str]:
    """Keep the historical lowercase comparison at the final validation boundary."""
    normalize = str.lower if legacy_final else str.casefold
    normalized = normalize(story)
    return [
        name
        for name in scores
        if name not in available_people
        and name not in GENERIC_CHARACTER_NAMES
        and (
            normalize(name) not in normalized
            or QuickValidator.only_embedded_title(name, story, language, available_people)
        )
    ]


class IncompleteModelOptions(ValueError):
    """The provider did not supply enough usable options without local fill."""


class OptionGenerator:
    """Generates and validates options for game events."""

    def __init__(self, client: AIClient):
        self.client = client

    # -------------------- Public API --------------------

    @model_phase("option")
    def generate_options_only(
        self,
        story_description: str,
        player_state: Dict[str, Any],
        character_settings: Optional[Dict[str, Any]] = None,
        language: str = "zh",
        retry_count: int = 2,
        history_prefix: Optional[str] = None,
        generation_tracker: Optional[GenerationCallTracker] = None,
        *,
        recovery: Optional["RoundOptionRecovery"] = None,
        allow_contextual_fallback: bool = True,
    ) -> GameEvent:
        """
        Generate options for an existing story (used for opening story).

        Args:
            story_description: The existing story text
            player_state: Current player state
            character_settings: Character background settings
            language: Language code
            retry_count: Number of retries on failure
            allow_contextual_fallback: Allow local completion of missing choices.

        Returns:
            GameEvent with the story and generated options
        """
        from config.prompts import get_options_only_prompt

        logger.info("=" * 80)
        logger.info("GENERATING OPTIONS ONLY")
        logger.info(f"Story length: {len(story_description)} characters")
        logger.info(f"Language: {language}")
        logger.info("=" * 80)

        prompt = get_options_only_prompt(
            story_description, player_state, character_settings, language
        )
        sys_prompt = get_system_prompt("option_generator", language)
        if history_prefix is None and is_deepseek_v4_model(
            getattr(self.client, "model", None)
        ):
            history_prefix = (
                LongStoryContextBuilder()
                .build_for_request(
                    player_state,
                    DynamicContextParts(current_request=sys_prompt + prompt),
                )
                .history_prefix
            )
        prompt = prepend_history_prefix(history_prefix or "", prompt)
        logger.info(f"Prompt length: {len(prompt)} characters")

        last_error: Optional[str] = None
        allowed_option_calls = min(
            2,
            (
                generation_tracker.budget.option_call_limit
                if generation_tracker is not None
                else 2
            ),
        )
        display_budget = resolve_display_budget(
            language,
            option_call_limit=allowed_option_calls,
        )
        retained_options: List[EventOption] = []
        retry_count = min(retry_count, display_budget.option_call_limit)
        if generation_tracker is not None and generation_tracker.budget.option_reply_limit is not None:
            retry_count = min(retry_count, generation_tracker.budget.option_reply_limit)
        if recovery is not None and not retry_count and not recovery.reasons:
            recovery.reasons.append("option_budget")
        daily_mode = is_daily_timeline(player_state)
        effect_check = recovery
        if daily_mode and effect_check is None:
            from src.ai.round_options import RoundOptionRecovery, validation_people_names

            effect_check = RoundOptionRecovery(
                story_description, language, character_settings,
                validation_people_names(player_state, character_settings, for_options=True),
            )

        def selected(event: GameEvent) -> GameEvent:
            observe_story(
                "", entry="round", phase="options", old_action="accept", language=language,
                owner=self, state=player_state, options=event.options,
                budget=generation_tracker.budget if generation_tracker is not None else None,
            )
            return event

        for attempt in range(retry_count):
            try:
                logger.info(f"Attempt {attempt + 1}/{retry_count}...")

                user_prompt = prompt
                if recovery is not None and attempt:
                    user_prompt += (
                        "\n正文已经通过检查，不得改写正文。只返回缺少的有效选项 JSON，"
                        "使用已有角色，数值控制在 -20 到 20 之间。"
                        if language == "zh"
                        else "\nThe story is approved. Do not rewrite it. Return only the missing "
                        "options as JSON. Use the existing cast and effects between -20 and 20."
                    )
                if retained_options:
                    retained_text = "\n".join(f"- {option.text}" for option in retained_options)
                    missing_count = display_budget.option_count - len(retained_options)
                    if not missing_count:
                        # Text and effects are valid. A retry can only supply
                        # the missing recommendation, never rewrite the choices.
                        user_prompt += (
                            f"\n请原样返回以下选项，只标记其中一个 likely_choice 为 true。\n{retained_text}"
                            if language == "zh"
                            else f"\nRepeat these options unchanged with exactly one likely_choice set to true.\n{retained_text}"
                        )
                    elif language == "zh":
                        user_prompt += (
                            "\n\n【只补充缺失选项】\n"
                            f"以下 {len(retained_options)} 个选项已经合格，必须原样保留且不得重复：\n"
                            f"{retained_text}\n只返回 {missing_count} 个新的替代选项。"
                        )
                    else:
                        user_prompt += (
                            "\n\n[Fill only the missing option slots]\n"
                            f"Keep these {len(retained_options)} valid options unchanged and do not repeat them:\n"
                            f"{retained_text}\nReturn only {missing_count} new replacement options."
                        )
                    if (
                        daily_mode
                        and missing_count
                        and any(o.likely_choice for o in retained_options)
                    ):
                        user_prompt += (
                            "\n已有推荐项，新增选项的 likely_choice 全部填 false。"
                            if language == "zh"
                            else "\nA recommendation is already retained. Set likely_choice to false on every new option."
                        )
                elif attempt > 0 and last_error and recovery is None:
                    if language == "zh":
                        user_prompt += (
                            f"\n\n【上次生成失败，原因：{last_error}。"
                            f"请避免同样的问题，确保输出格式正确。】"
                        )
                    else:
                        user_prompt += (
                            f"\n\n[Previous attempt failed: {last_error}. "
                            f"Please avoid the same issue and ensure correct format.]"
                        )

                if generation_tracker is not None:
                    generation_tracker.consume("option")
                if attempt:
                    note_option_repair()
                content = self.client.call(
                    language=language,
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                    temperature=0.7,  # 从 0.8 降至 0.7，减少选项幻觉
                    max_tokens=2000,  # 从 1000 增至 2000，防止截断
                    request_timeout=(
                        generation_tracker.cap_timeout(OPTION_GENERATION_REQUEST_TIMEOUT_SECONDS)
                        if generation_tracker is not None
                        else OPTION_GENERATION_REQUEST_TIMEOUT_SECONDS
                    ),
                    thinking=False,
                    generation_tracker=generation_tracker,
                )

                content = content.strip()
                logger.info(f"AI response length: {len(content)} characters")

                # Extract JSON from response
                data = extract_json(content)
                if recovery is not None and not isinstance(data, dict):
                    data = None
                if data:
                    parsed_options = self._parse_candidate_options(
                        data.get("options", []),
                        daily_mode=daily_mode,
                        repair_recommendation=recovery is not None,
                    )
                    if daily_mode and effect_check is not None:
                        parsed_options = effect_check.prepare_daily_options(
                            parsed_options, player_state, screen_all=recovery is not None,
                        )
                    elif recovery is not None:
                        self.normalize_option_relationships(parsed_options, character_settings)
                        parsed_options = recovery.screen(parsed_options)
                    if daily_mode and len(retained_options) == display_budget.option_count:
                        flags = [
                            _normalize_option_text(opt.text)
                            for opt in parsed_options
                            if opt.likely_choice
                        ]
                        if len(flags) == 1 and any(
                            _normalize_option_text(opt.text) == flags[0] for opt in retained_options
                        ):
                            for opt in retained_options:
                                opt.likely_choice = _normalize_option_text(opt.text) == flags[0]
                    retained_options = self._merge_usable_options(
                        retained_options,
                        parsed_options,
                        display_budget=display_budget,
                        decision_history=recent_decisions(player_state),
                        language=language,
                    )
                    logger.info("Retained %d valid options", len(retained_options))

                    if len(retained_options) == display_budget.option_count:
                        # The contract applies to the merged set. A supplement
                        # to an already recommended pair should carry no flag.
                        if (
                            daily_mode
                            and recovery is None
                            and attempt + 1 < retry_count
                            and sum(o.likely_choice for o in retained_options) != 1
                        ):
                            continue
                        logger.info("Options generated successfully!")
                        event = GameEvent(
                            event_description=story_description,
                            options=self._prepare_display_options(
                                retained_options, player_state, language=language, recovery=recovery,
                                screened=parsed_options,
                            ),
                        )
                        return selected(event)

                if recovery is not None:
                    recovery.incomplete(data)
                last_error = f"{display_budget.option_count - len(retained_options)} option slots remain invalid"
                logger.warning(
                    "Attempt %d left invalid option slots; repairing", attempt + 1
                )

            except Exception as e:
                if recovery is not None:
                    recovery.record_error(e)
                if not allow_contextual_fallback:
                    raise
                last_error = str(e)
                logger.warning("Option attempt=%d failed error_type=%s", attempt + 1, type(e).__name__)
                break

        if not allow_contextual_fallback:
            raise IncompleteModelOptions("Model options require local completion")

        event = self.complete_option_event(
            retained_options,
            story_description=story_description,
            player_state=player_state,
            language=language,
            recovery=recovery,
            for_edit=(
                generation_tracker is not None
                and generation_tracker.budget.operation == GenerationOperation.REWRITE
            ),
        )
        return selected(event)

    @classmethod
    def complete_option_event(
        cls,
        retained_options: List[EventOption],
        *,
        story_description: str,
        player_state: Dict[str, Any],
        language: str,
        recovery: Optional["RoundOptionRecovery"] = None,
        for_edit: bool = False,
    ) -> GameEvent:
        """Fill only missing slots, without constructing a new model request."""
        display_budget = resolve_display_budget(language)
        if recovery is not None:
            recovery.fallback_count = display_budget.option_count - len(retained_options)
        logger.warning(
            "Option repair exhausted; filling only missing slots contextually"
        )
        completed_options = cls._complete_with_contextual_fallbacks(
            retained_options,
            story_description=story_description,
            language=language,
            decision_history=recent_decisions(player_state),
            display_budget=display_budget,
            recovery=recovery,
            for_edit=for_edit,
        )
        return GameEvent(
            event_description=story_description,
            options=cls._prepare_display_options(
                completed_options, player_state, language=language, recovery=recovery,
                retained_count=len(retained_options),
            ),
        )

    @staticmethod
    def _unusable_slots(options: List[EventOption]) -> List[int]:
        from src.ai.story_cache import is_interface_option

        labels = [_fresh_label(o.text) for o in options]
        blocked = {labels[i] for i, o in enumerate(options) if is_interface_option(o.text)}
        # Prefer the model's recommendation, then original order. Keep the
        # winner's slot and effects rather than transferring the flag.
        owners: Dict[str, int] = {}
        for i in sorted(range(len(options)), key=lambda i: not options[i].likely_choice):
            if labels[i] and labels[i] not in blocked:
                owners.setdefault(labels[i], i)
        return [i for i in range(len(options)) if i not in owners.values()]

    @classmethod
    def _recommendable_slots(cls, options: List[EventOption], authored: List[int]) -> List[int]:
        blocked = cls._unusable_slots(options)
        return [i for i in authored if i not in blocked] or [
            i for i in range(len(options)) if i not in blocked
        ]

    @classmethod
    def _prepare_display_options(
        cls,
        options: List[EventOption],
        player_state: Dict[str, Any],
        *,
        language: str,
        recovery: Optional["RoundOptionRecovery"],
        screened: Optional[List[EventOption]] = None,
        retained_count: Optional[int] = None,
    ) -> List[EventOption]:
        authored = list(range(len(options) if retained_count is None else retained_count))
        if recovery is not None:
            from src.ai.story_cache import is_interface_option

            # Check only the final slots. Preserve the other actions and their
            # flags before assigning daily transitions and the recommendation.
            slots = cls._unusable_slots(options)
            if slots:
                unsafe = any(is_interface_option(options[i].text) for i in slots)
                recovery.reasons.append("option_unsafe" if unsafe else "option_format")
                recovery.rejected.update(options[i].text for i in slots)
                kept = [option for i, option in enumerate(options) if i not in slots]
                # A larger reply may already contain an approved replacement.
                # Apply the same length, uniqueness and recent-choice rules.
                history = recent_decisions(player_state)
                budget = resolve_display_budget(language)
                filled = cls._merge_usable_options(
                    kept, [o for o in screened or () if not is_interface_option(_replacement_key(o.text))],
                    display_budget=budget, decision_history=history, language=language, distinct_labels=True,
                )
                missing = len(options) - len(filled)
                # Only the screened surplus carries authorship into a vacated
                # slot. Later local replacements can be interleaved with it.
                authored = [i for i in authored if i not in slots] + slots[:len(filled) - len(kept)]
                if missing:
                    filled = cls._complete_with_contextual_fallbacks(
                        filled, story_description=recovery.story, language=language,
                        decision_history=history, display_budget=budget, recovery=recovery,
                        for_display=True,
                    )
                    recovery.fallback_count += missing
                options = list(options)
                for slot, replacement in zip(slots, filled[len(kept):]):
                    if replacement.likely_choice and any(o.likely_choice for o in kept):
                        replacement.likely_choice = False
                    options[slot] = replacement
            # Weekly menus may have no recommendation, but never highlight two.
            flagged = [i for i, option in enumerate(options) if option.likely_choice]
            if len(flagged) > 1:
                options = list(options)
                for i in flagged[1:]:
                    options[i] = options[i].model_copy(update={"likely_choice": False})
        elif is_daily_timeline(player_state):
            # A fresh, unseen menu can still be screened on resume. Pick from
            # its usable originals while we know which slots were filled.
            authored = cls._recommendable_slots(options, authored)
        return prepare_daily_option_transitions(
            options, player_state, language=language, preferred_slots=authored,
        )

    @staticmethod
    def _parse_candidate_options(
        raw_options: Any, *, daily_mode: bool = False, repair_recommendation: bool = False
    ) -> List[EventOption]:
        """Keep well-formed candidates even when a sibling item is malformed."""
        if not isinstance(raw_options, list):
            return []
        parsed: List[EventOption] = []
        for raw_option in raw_options:
            if not isinstance(raw_option, dict):
                continue
            if daily_mode:
                # Daily transitions are always assigned by prepare_daily_option_transitions.
                # A discarded provider field must not reject a usable action and its effects.
                raw_option = raw_option.copy()
                raw_option.pop("transition_text", None)
                if repair_recommendation and not isinstance(raw_option.get("likely_choice"), bool):
                    raw_option.pop("likely_choice", None)
            try:
                candidate = EventOption(**raw_option)
                # An explicitly neutral action is valid on the original menu
                # path. A supplied score that failed parsing is not neutral.
                if daily_mode:
                    supplied = raw_option.get("effects")
                    if not candidate.effects and supplied != {} and not repair_recommendation:
                        continue
                    if isinstance(supplied, dict) and "relationships" in supplied:
                        # Keep the presence of a relationship claim through label
                        # screening even if normalization removed all its deltas.
                        # prepare_daily_options removes the empty group.
                        candidate.effects.setdefault("relationships", {})
                parsed.append(candidate)
            except Exception as exc:
                logger.warning("Ignoring malformed option candidate error_type=%s", type(exc).__name__)
        return parsed

    @staticmethod
    def _recent_choice_keys(decision_history: Any) -> set[str]:
        if not isinstance(decision_history, list):
            return set()
        return {
            _normalize_option_text(str(entry.get("choice") or ""))
            for entry in decision_history[-12:]
            if isinstance(entry, dict) and entry.get("choice")
        }

    @classmethod
    def _merge_usable_options(
        cls,
        retained: List[EventOption],
        candidates: List[EventOption],
        *,
        display_budget: DisplayBudget,
        decision_history: Any,
        language: str,
        distinct_labels: bool = False,
    ) -> List[EventOption]:
        merged = list(retained)
        if len(merged) >= display_budget.option_count:
            return merged[: display_budget.option_count]
        seen = {_normalize_option_text(option.text) for option in merged}
        recent = cls._recent_choice_keys(decision_history)
        for option in candidates:
            text = option.text.strip()
            key = _normalize_option_text(text)
            if not _OPTION_BASE.isinstance_python(key) or key in seen or key in recent:
                continue
            if measure_option_length(text, language) > display_budget.repair_threshold:
                continue
            # Repair only this slot while sibling choices and prose are still available.
            if _is_generic_option(text, language):
                continue
            if distinct_labels:
                label = _fresh_label(text)
                if not label or any(_fresh_label(o.text) == label for o in merged):
                    continue
            merged.append(option.model_copy(update={"text": text}))
            seen.add(key)
            if len(merged) == display_budget.option_count:
                break
        return merged

    @classmethod
    def _complete_with_contextual_fallbacks(
        cls,
        retained: List[EventOption],
        *,
        story_description: str,
        language: str,
        decision_history: Any,
        display_budget: DisplayBudget,
        recovery: Optional["RoundOptionRecovery"] = None,
        for_edit: bool = False,
        for_display: bool = False,
    ) -> List[EventOption]:
        # Recovery already has approved prose. Only model-provided options can
        # safely assume a particular event occurred. Fill empty slots with the
        # independent pool below, even when the story quotes a plausible event.
        fallback_pool = (
            cls.build_contextual_fallback_options(story_description, language)
            if recovery is None and not for_edit
            else []
        )
        if for_edit:
            fallback_pool = cls._edit_fallbacks(language)
        elif language == "zh":
            fallback_pool.extend(
                [
                    EventOption(text="先观察局势变化", effects={"knowledge": 4}),
                    EventOption(text="与当事人确认细节", effects={"mood": 2}),
                    EventOption(text="保留余地再做决定", effects={"energy": 2}),
                ]
            )
        else:
            fallback_pool.extend(
                [
                    EventOption(
                        text="Observe how the situation changes",
                        effects={"knowledge": 4},
                    ),
                    EventOption(
                        text="Confirm details with those involved", effects={"mood": 2}
                    ),
                    EventOption(
                        text="Keep options open before deciding", effects={"energy": 2}
                    ),
                ]
            )
        if not for_edit:
            fallback_pool.extend(cls._build_diverse_contingency_options(language))
        if for_display or (recovery is not None and any(_fresh_label(o.text) != o.text for o in retained)):
            # Extra reserve only for final slot repair or a partial menu where
            # visual deduplication can remove an otherwise usable local action.
            fallback_pool.extend(cls._edit_fallbacks(language))
        if recovery is not None and recovery.rejected:
            blocked = {_normalize_option_text(text) for text in recovery.rejected}
            fallback_pool = [
                choice for choice in fallback_pool if _normalize_option_text(choice.text) not in blocked
            ]
        completed = cls._merge_usable_options(
            retained,
            fallback_pool,
            display_budget=display_budget,
            decision_history=decision_history,
            language=language,
            distinct_labels=recovery is not None,
        )
        if len(completed) != display_budget.option_count:
            raise ValueError("Unable to build three unique contextual options")
        note_option_fallback(len(completed) - len(retained))
        return completed

    @staticmethod
    def _edit_fallbacks(language: str) -> List[EventOption]:
        # The old menu predates the edit. A mention in the new prose need not
        # imply an active scene. Leave room for 12 recent choices plus 3 slots.
        actions = (
            ("停下来听听周围的动静", "Pause to listen closely", {"knowledge": 4}),
            ("回想刚才忽略的细节", "Recall what might have gone unnoticed", {"mood": 2}),
            ("先试一个随时能收手的办法", "Try one small reversible step", {"energy": -2, "knowledge": 3}),
            ("缓一口气再行动", "Catch your breath before acting", {"energy": 3}),
            ("从头理一理事情的经过", "Trace the events from the beginning", {"knowledge": 3}),
            ("换个角度审视处境", "Look at the situation from another angle", {"mood": 1, "knowledge": 2}),
            ("找出眼下最要紧的事", "Decide what matters most right now", {"knowledge": 2}),
            ("先想好不顺利时的退路", "Plan a way out if things go wrong", {"energy": -1, "knowledge": 3}),
            ("把下一步拆成几件小事", "Break the next step into smaller tasks", {"energy": 1}),
            ("静候片刻看看有何变化", "Wait a moment to see what changes", {"energy": 2}),
            ("想想此刻最不愿失去什么", "Consider what is most worth protecting", {"mood": 2}),
            ("仔细辨认身边的环境", "Examine the immediate surroundings", {"knowledge": 3}),
            ("先做最有把握的事", "Start with the surest course", {"energy": -2, "mood": 3}),
            ("重新权衡得失", "Weigh the costs against the benefits", {"knowledge": 2}),
            ("顺着直觉迈出第一步", "Follow your instincts and take a step", {"energy": -3, "mood": 4}),
        )
        return [EventOption(text=zh if language == "zh" else en, effects=effects) for zh, en, effects in actions]

    @staticmethod
    def _build_diverse_contingency_options(language: str) -> List[EventOption]:
        """Provide semantically distinct actions when story-specific pools were exhausted."""
        if language == "zh":
            candidates = [
                ("核验最关键的事实", {"energy": -2, "knowledge": 4}),
                ("请可信任的人复核", {"mood": 2, "knowledge": 2}),
                ("做一次低风险试探", {"energy": -2, "knowledge": 3}),
                ("暂缓承诺收集证据", {"energy": 2, "knowledge": 2}),
                ("明确底线后再回应", {"mood": 1, "knowledge": 2}),
                ("接受可控风险推进", {"energy": -4, "mood": 3}),
                ("拒绝并说明现实顾虑", {"energy": 2, "mood": -1}),
                ("提出折中方案谈判", {"energy": -2, "mood": 2, "knowledge": 2}),
                ("先确认对方真实意图", {"mood": 1, "knowledge": 3}),
                ("记录分歧等待时机", {"energy": 2, "knowledge": 1}),
                ("公开关键疑问求证", {"energy": -2, "knowledge": 5}),
                ("私下联系相关人物", {"mood": 3, "knowledge": 2}),
                ("把决定拆成小步骤", {"energy": -1, "knowledge": 2}),
                ("设定退出条件再尝试", {"energy": -3, "knowledge": 3}),
                ("优先保护当前承诺", {"energy": 1, "mood": 2}),
                ("转向更稳妥的替代", {"energy": 3, "knowledge": 1}),
                ("承担责任立即行动", {"energy": -5, "mood": 4}),
                ("保留证据果断退出", {"energy": 2, "mood": 1}),
            ]
        else:
            candidates = [
                ("Verify the most important fact", {"energy": -2, "knowledge": 4}),
                ("Ask a trusted person to review", {"mood": 2, "knowledge": 2}),
                ("Try one low-risk probe", {"energy": -2, "knowledge": 3}),
                ("Delay commitment and gather evidence", {"energy": 2, "knowledge": 2}),
                ("Set boundaries before responding", {"mood": 1, "knowledge": 2}),
                ("Accept the manageable risk", {"energy": -4, "mood": 3}),
                ("Decline and explain practical concerns", {"energy": 2, "mood": -1}),
                (
                    "Negotiate a workable compromise",
                    {"energy": -2, "mood": 2, "knowledge": 2},
                ),
                ("Confirm their real intentions first", {"mood": 1, "knowledge": 3}),
                ("Record the disagreement and wait", {"energy": 2, "knowledge": 1}),
                ("Raise the key question openly", {"energy": -2, "knowledge": 5}),
                ("Contact someone involved privately", {"mood": 3, "knowledge": 2}),
                ("Break the decision into small steps", {"energy": -1, "knowledge": 2}),
                ("Set an exit condition before trying", {"energy": -3, "knowledge": 3}),
                ("Protect the current commitment first", {"energy": 1, "mood": 2}),
                ("Choose a safer alternative path", {"energy": 3, "knowledge": 1}),
                ("Take responsibility and act now", {"energy": -5, "mood": 4}),
                ("Preserve evidence and withdraw", {"energy": 2, "mood": 1}),
            ]
        return [EventOption(text=text, effects=effects) for text, effects in candidates]

    @classmethod
    def complete_new_event_options(
        cls,
        options: List[EventOption],
        *,
        story_description: str,
        language: str,
        decision_history: Any = None,
        player_state: Optional[Dict[str, Any]] = None,
    ) -> List[EventOption]:
        """Normalize nonstandard generation paths to three options without touching saves."""
        display_budget = resolve_display_budget(language)
        retained = cls._merge_usable_options(
            [],
            options,
            display_budget=display_budget,
            decision_history=decision_history,
            language=language,
        )
        completed = cls._complete_with_contextual_fallbacks(
            retained,
            story_description=story_description,
            language=language,
            decision_history=decision_history,
            display_budget=display_budget,
        )
        if not is_daily_timeline(player_state):
            return completed
        from src.game.daily_recommendation import prepare_daily_option_recommendation

        authored = cls._recommendable_slots(completed, list(range(len(retained))))
        return prepare_daily_option_recommendation(completed, player_state, preferred_slots=authored)

    @staticmethod
    def build_contextual_fallback_options(
        story_description: str,
        language: str = "zh",
    ) -> List[EventOption]:
        """Build three non-generic fallback choices from broad story context."""
        text = story_description or ""

        if language == "zh":
            # Prefer the live decision at the end over unrelated keywords
            # in the backstory (e.g. a medical report is not customer data).
            ending = text[-120:]
            if re.search(r"接听键|来电显示|电话(?:又)?响|手机(?:又)?响", ending) and not re.search(
                r"接通|挂断|接了电话|通话结束", ending
            ):
                return [
                    EventOption(
                        text="等铃声停下，想好措辞再回电", effects={"energy": 2, "mood": -2}
                    ),
                    EventOption(
                        text="接起电话，先听对方怎么说", effects={"mood": -2, "knowledge": 4}
                    ),
                    EventOption(
                        text="挂断后发消息，约个时间面谈", effects={"energy": -3, "mood": 2}
                    ),
                ]
            if "房东" in ending and any(word in ending for word in ("定金", "租金", "租约")):
                return [
                    EventOption(text="和房东谈分期付款", effects={"energy": -3, "mood": 2}),
                    EventOption(text="先问清提前退租的代价", effects={"mood": -2, "knowledge": 5}),
                    EventOption(text="推迟答复，去附近比价", effects={"energy": -5, "knowledge": 4}),
                ]

            if any(token in text for token in ("协议", "签约", "合作", "合同")):
                return [
                    EventOption(
                        text="细读合作条款",
                        effects={"energy": -8, "mood": -2, "knowledge": 10},
                    ),
                    EventOption(
                        text="请伙伴一起把关",
                        effects={"energy": -5, "mood": 5, "knowledge": 5},
                    ),
                    EventOption(
                        text="先锁定关键风险",
                        effects={"energy": -6, "mood": 0, "knowledge": 8},
                    ),
                ]

            if any(
                token in text
                for token in ("用户数据", "用户调研", "用户反馈", "市场调研", "数据分析")
            ):
                return [
                    EventOption(
                        text="整理用户数据",
                        effects={"energy": -8, "mood": 0, "knowledge": 10},
                    ),
                    EventOption(
                        text="找同伴交叉核验",
                        effects={"energy": -5, "mood": 5, "knowledge": 6},
                    ),
                    EventOption(
                        text="提炼最关键痛点",
                        effects={"energy": -6, "mood": 2, "knowledge": 8},
                    ),
                ]

            if any(
                token in text
                for token in ("方案", "计划", "提案", "会议", "汇报", "演示")
            ):
                return [
                    EventOption(
                        text="完善方案细节",
                        effects={"energy": -10, "mood": 0, "knowledge": 8},
                    ),
                    EventOption(
                        text="协调关键资源",
                        effects={"energy": -6, "mood": 5, "knowledge": 3},
                    ),
                    EventOption(
                        text="提前演练汇报",
                        effects={"energy": -8, "mood": 4, "knowledge": 6},
                    ),
                ]

            return [
                EventOption(
                    text="梳理刚发生的变化",
                    effects={"energy": -5, "mood": 0, "knowledge": 6},
                ),
                EventOption(
                    text="询问可信任的人",
                    effects={"energy": -4, "mood": 4, "knowledge": 4},
                ),
                EventOption(
                    text="先确认下一步风险",
                    effects={"energy": -6, "mood": 0, "knowledge": 7},
                ),
            ]

        return [
            EventOption(
                text="Review the key terms",
                effects={"energy": -6, "mood": 0, "knowledge": 7},
            ),
            EventOption(
                text="Ask an ally to cross-check",
                effects={"energy": -5, "mood": 4, "knowledge": 5},
            ),
            EventOption(
                text="Identify the next risk",
                effects={"energy": -6, "mood": 0, "knowledge": 7},
            ),
        ]

    @staticmethod
    def fallback_options_repeat_recent_history(
        options: List[EventOption], decision_history: Any
    ) -> bool:
        """Return whether every fallback option repeats a recent committed choice."""
        return OptionGenerator.options_repeat_recent_history(options, decision_history)

    @staticmethod
    def options_repeat_recent_history(
        options: List[EventOption], decision_history: Any
    ) -> bool:
        """Return whether every candidate option replays a recent committed choice."""
        if not isinstance(decision_history, list) or not options:
            return False

        recent_choices = {
            _normalize_option_text(str(entry.get("choice") or ""))
            for entry in decision_history[-12:]
            if isinstance(entry, dict) and entry.get("choice")
        }
        fallback_choices = {
            _normalize_option_text(option.text) for option in options if option.text
        }
        return bool(fallback_choices) and fallback_choices.issubset(recent_choices)

    # -------------------- Validation --------------------

    def validate_and_fix_relationships(
        self,
        event: GameEvent,
        character_settings: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Validate and fix relationship names in event options.
        Ensures names are corrected if they match key_people or family_members,
        and allows non-key_people characters to have relationship changes.

        Matching strategy (in order):
        1. Exact match against valid names (key_people + family_members)
        2. Case-insensitive exact match
        3. Role-based match (name matches a key_person's role)
        4. Keep the original name as-is (non-key_people can still have relationships)

        Args:
            event: GameEvent to validate
            character_settings: Character settings containing key_people and family
        """
        self.normalize_option_relationships(event.options, character_settings)

    @staticmethod
    def normalize_option_relationships(
        options: List[EventOption],
        character_settings: Optional[Dict[str, Any]],
    ) -> None:
        if not character_settings:
            return

        roster = normalize_relationships_settings(character_settings.get("relationships"))
        key_people = [p for p in roster["key_people"] if isinstance(p, dict)]

        # Build list of valid names from key_people + family_members
        valid_names = [p.get("name", "") for p in key_people if p.get("name")]

        # Also include family members as valid names
        if "family" in character_settings:
            for member in character_settings["family"].get("family_members", []):
                if isinstance(member, dict):
                    member_name = member.get("name", "")
                    if member_name and member_name not in valid_names:
                        valid_names.append(member_name)

        if not valid_names:
            return

        # Fix relationship names in each option
        for option in options:
            if hasattr(option, "effects") and option.effects:
                relationships = option.effects.get("relationships", {})
                if relationships:
                    fixed_relationships = {}
                    for name, value in relationships.items():
                        # Check if name is valid
                        if name in valid_names:
                            fixed_relationships[name] = value
                        else:
                            found_match = False

                            # Try exact match first (case-insensitive)
                            for valid_name in valid_names:
                                if name.lower() == valid_name.lower():
                                    fixed_relationships[valid_name] = value
                                    found_match = True
                                    logger.warning("Matched option relationship by normalized name")
                                    break

                            # If not found, try to match by role
                            if not found_match:
                                for person in key_people:
                                    role = person.get("role", "").lower()
                                    if role and (
                                        name.lower() in role or role in name.lower()
                                    ):
                                        person_name = person.get("name", "")
                                        if person_name in valid_names:
                                            fixed_relationships[person_name] = value
                                            found_match = True
                                            logger.warning("Matched option relationship by role")
                                            break

                            # If no match in key_people/family, keep as-is
                            # Non-key_people characters can still have relationship changes
                            if not found_match:
                                fixed_relationships[name] = value
                                logger.info("Keeping additional relationship from option")

                    # Update relationships in effects
                    option.effects["relationships"] = fixed_relationships

    def validate_event_quality(self, event: GameEvent) -> None:
        """
        Validate that the event has good quality.

        Checks:
        - All options have required effects
        - Options present real trade-offs
        """
        if len(event.options) < 2:
            raise ValueError("Event must have at least 2 options")

        # Check that all options have effects
        for option in event.options:
            # Ensure effects are reasonable
            for key in ["energy", "mood", "knowledge"]:
                if key in option.effects:
                    value = option.effects[key]
                    if abs(value) > 50:  # Sanity check
                        logger.warning(f"Large effect value for {key}: {value}")

        # Check for trade-offs (not all options should be clearly better)
        total_effects = []
        for option in event.options:
            total = sum(
                [
                    abs(option.effects.get("energy", 0)),
                    abs(option.effects.get("mood", 0)),
                    abs(option.effects.get("knowledge", 0)),
                ]
            )
            total_effects.append(total)

        if max(total_effects) - min(total_effects) < 5:
            logger.warning("Event options may not present clear trade-offs")

    @staticmethod
    def validate_options_consistency(
        event: GameEvent,
        story_description: str,
        available_people: Optional[List[str]] = None,
        language: str = "zh",
    ) -> List[str]:
        """
        Validate that options are consistent with the story.

        Checks:
        1. Options relate to the story's decision point
        2. Character names in effects are valid
        3. Effects values are reasonable

        Args:
            event: GameEvent to validate
            story_description: The story text
            available_people: List of allowed character names
            language: Language code

        Returns:
            List of issues found (empty if all valid)
        """
        issues = []

        if not event.options or len(event.options) < 2:
            issues.append("Less than 2 options generated")
            return issues

        display_budget = resolve_display_budget(language)
        for i, option in enumerate(event.options):
            # 检查选项文本长度
            measured_length = measure_option_length(option.text, language)
            if measured_length > display_budget.repair_threshold:
                if language == "zh":
                    issues.append(
                        f"选项{i+1}文本过长({measured_length}字)，超过40字修复阈值"
                    )
                else:
                    issues.append(
                        f"Option {i+1} text too long ({measured_length} words), exceeds 16-word repair threshold"
                    )

            # 检查是否是通用选项（与故事无关）
            if _is_generic_option(option.text, language):
                if language == "zh":
                    issues.append(
                        f"选项{i+1}「{option.text}」过于通用，应与故事情境相关"
                    )
                else:
                    issues.append(
                        f"Option {i+1} '{option.text}' is too generic, should relate to story"
                    )

        # 2. 检查人物名是否在允许列表中
        # 如果人物已在故事文本中出现，则允许其在 relationships 中使用
        if available_people:
            for i, option in enumerate(event.options):
                for name in unverified_relationship_names(
                    option.effects.get("relationships", {}), story_description or "", available_people, language,
                    legacy_final=True,
                ):
                    issues.append(
                        f"选项{i+1}中人物「{name}」不在可用人物列表中"
                        if language == "zh"
                        else f"Option {i+1} character '{name}' not in available people list"
                    )

        # 3. 检查 effects 数值是否合理
        for i, option in enumerate(event.options):
            effects = option.effects

            # 检查极端数值
            for key in ["energy", "mood", "knowledge"]:
                value = effects.get(key, 0)
                if abs(value) > RESOURCE_EFFECT_LIMIT:
                    if language == "zh":
                        issues.append(
                            f"选项{i+1}的{key}变化过大({value})，建议在-20到20之间"
                        )
                    else:
                        issues.append(
                            f"Option {i+1} {key} change too large ({value}), suggest -20 to 20"
                        )

        if issues:
            logger.warning("Options consistency issues count=%d", len(issues))

        return issues

    @staticmethod
    def ensure_options_consistency(
        event: GameEvent,
        story_description: str,
        available_people: Optional[List[str]] = None,
        language: str = "zh",
    ) -> None:
        """Raise when options are too generic or detached from the story."""
        issues = OptionGenerator.validate_options_consistency(
            event=event,
            story_description=story_description,
            available_people=available_people,
            language=language,
        )
        if issues:
            issue_text = "; ".join(issues)
            generic_markers = (
                "通用",
                "generic",
                "不在可用人物列表",
                "not in available",
            )
            if any(marker in issue_text for marker in generic_markers):
                raise ValueError(f"generic or inconsistent options: {issue_text}")

            raise ValueError(f"inconsistent options: {issue_text}")
