"""Summary generation service.

Handles story compression, weekly summaries, four-week summaries,
and yearly summaries.
"""

import json
import logging
import re as _re
import time
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

import openai

from src.ai.budgets import (
    InformationBudget,
    format_information_budget_requirement,
    measure_narrative_length,
    resolve_information_budget,
)
from src.ai.client import AIClient, AIResponseTruncatedError
from src.ai.period_summary import PeriodSource, monthly_source, recover_period, weekly_source
from src.ai.professional_risk import (
    apply_professional_risk_guardrail,
    find_unsafe_professional_claims,
    guarded_summary_units,
    mixed_claim_language,
)
from src.ai.system_prompts import get_system_prompt
from src.ai.summary_quality import usable_summary
from src.ai.provider_attempts import PROVIDER_STOP_ERRORS
from src.ai.utils import extract_json
from src.services.life_summary_parts import EVIDENCE_MAX_CHARS, Evidence, pack
from src.utils.financial_narrative import sanitize_authoritative_financial_clauses

if TYPE_CHECKING:
    from src.game.world_projection_schema import WorldProjectionPayload

logger = logging.getLogger(__name__)

_PROJECTION_ATTEMPT_SECONDS = 60


# Match boundaries, not whole sentences. Searching for complete sentences
# can silently discard the beginning of "2.5 mg" at an internal period.
_SENTENCE_END = _re.compile(r"""(?:[。！？!?]+[”’"']*|[.][”’"']*(?=\s|$))""")


def normalize_narrative_memory(
    raw: Any, source: str, pending_causes: Optional[list[Any]] = None,
) -> Dict[str, Any]:
    """Keep optional, bounded story cues separate from authoritative world facts."""
    from config.prompts.summary_prompts import numbered_causes
    from src.ai.prompt_sanitizer import sanitize_persisted_life_vision

    if not isinstance(raw, dict):
        return {}

    def clean(value: Any) -> str:
        if not isinstance(value, str):
            return ""
        return sanitize_persisted_life_vision(" ".join(value.split()))[:160]

    def entries(key: str) -> list[Any]:
        values = raw.get(key)
        return values[:4] if isinstance(values, list) else []

    characters = []
    for item in entries("characters"):
        if not isinstance(item, dict):
            continue
        name = clean(item.get("name"))
        if not name or name not in source:
            continue
        profile = {
            key: value
            for key in ("desire", "fear", "secret", "belief", "intention")
            if (value := clean(item.get(key)))
        }
        turn = clean(item.get("turn"))
        if turn and len(turn) <= 40 and turn in source:
            profile["turn"] = turn
            if item.get("change") in ("growth", "setback", "new_goal"):
                profile["change"] = item["change"]
        if profile:
            characters.append({"name": name, **profile})

    # Only an ID shown in this branch's compression request can be updated.
    offered = {
        row["consequence_id"]: row for row in (pending_causes or [])[:6]
        if isinstance(row, dict) and isinstance(row.get("consequence_id"), str)
    }
    references = numbered_causes(pending_causes)
    updated: set[str] = set()
    consequences: list[Dict[str, Any]] = []
    for item in entries("consequences"):
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        cause = clean(item.get("cause"))
        effect = clean(item.get("possible_effect"))
        cid = item.get("consequence_id")
        ref = item.get("cause_id")
        if ref is not None and ref != "":
            if status != "resolved" or cid or not isinstance(ref, str) or ref not in references:
                continue
            if cause in references.values() and cause != references[ref]:
                continue
            cause = references[ref]
        if status in ("resolved", "continues") and (cid or offered or status == "continues"):
            evidence = clean(item.get("evidence"))
            if (
                not isinstance(cid, str) or cid not in offered or cid in updated
                or not evidence or evidence not in source
                or (cause != offered[cid]["cause"] and any(cause == r["cause"] for r in offered.values()))
            ):
                continue
            updated.add(cid)
            consequences.append({
                "consequence_id": cid, "cause": offered[cid]["cause"],
                "status": status, "evidence": evidence,
            })
            continue
        if status not in ("pending", "resolved") or not cause or cid:
            continue
        if status == "pending" and not effect:
            continue
        if status == "resolved" and pending_causes is not None and cause not in references.values():
            continue
        names = item.get("involved")
        involved = [
            name for n in names[:4] if (name := clean(n)) and name in source
        ] if isinstance(names, list) else []
        consequences.append({
            "cause": cause, "possible_effect": effect,
            "involved": involved, "status": status,
        })
    result: Dict[str, Any] = {}
    if characters or consequences:
        result.update(characters=characters, consequences=consequences)
    landmark = raw.get("landmark")
    if isinstance(landmark, dict):
        category = landmark.get("kind")
        quote = clean(landmark.get("evidence"))
        if (
            category in ("promise", "betrayal", "sacrifice", "secret", "irreversible")
            and quote and len(quote) <= 60 and quote in source
        ):
            result["landmark"] = {"kind": category, "evidence": quote}
    return result


def display_summary_overflow_fallback(language: str) -> str:
    """Return a complete, non-authoritative placeholder for uncompactable prose."""
    return (
        "完整记录仍保存在事件账本中。"
        if str(language).lower().startswith("zh")
        else "The complete record remains preserved in the event ledger."
    )


class _LegacyCompletionClientAdapter:
    """One-release adapter for standalone summary generator callers."""

    def __init__(self, generator: Any):
        self.generator = generator

    def call_with_retry(self, **kwargs: Any) -> str:
        return str(
            self.generator.generate_completion(
                prompt=kwargs["user_prompt"],
                system_prompt=kwargs["system_prompt"],
                temperature=kwargs.get("temperature", 0.7),
                max_tokens=kwargs.get("max_tokens", 2048),
            )
        )


def _summary_sentences(text: str, language: str) -> list[str]:
    sentences: list[str] = []
    start = 0
    for end in _SENTENCE_END.finditer(text):
        sentences.append(text[start:end.end()].strip())
        start = end.end()
    tail = text[start:].strip()
    if tail:
        sentences.append(tail + ("。" if language == "zh" else "."))
    return sentences


def compact_display_summary(text: str, budget: InformationBudget) -> str:
    """Compact display prose without cutting a sentence or event in half."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return cleaned
    language = "zh" if budget.unit == "characters" else "en"
    punctuation = "。" if language == "zh" else "."
    if not cleaned.rstrip("”’\"'").endswith(("。", "！", "？", ".", "!", "?")):
        cleaned += punctuation
    if measure_narrative_length(cleaned, language) <= budget.compression_threshold:
        return cleaned

    selected: list[str] = []
    separator = "" if language == "zh" else " "
    for sentence in _summary_sentences(cleaned, language):
        candidate = separator.join([*selected, sentence])
        if measure_narrative_length(candidate, language) > budget.compression_threshold:
            break
        selected.append(sentence)
    return separator.join(selected) or display_summary_overflow_fallback(language)


def _compact_guarded_summary(source: str, budget: InformationBudget) -> str:
    """Budget one complete source sentence and its qualification as a unit."""
    language = "zh" if budget.unit == "characters" else "en"
    separator = "" if language == "zh" else " "
    remaining = budget.compression_threshold
    selected: dict[int, str] = {}
    corrections: dict[int, str] = {}
    if not source.rstrip("”’」』\"'").endswith(("。", "！", "？", ".", "!", "?")):
        source += "。" if language == "zh" else "."
    # Only consider complete corrections within the original budgeted prefix.
    # Later independent narration can fill gaps, never a new guarantee.
    prefix_space = remaining
    for index, (part, corrected, guarantee) in enumerate(guarded_summary_units(source)):
        part = part.strip()
        if not part:
            continue
        size = measure_narrative_length(part, language)
        prefix_space -= size
        if corrected or guarantee:
            if corrected and guarantee:
                prefix_space = 0
            elif prefix_space >= 0:
                corrections[index] = part
        elif size <= remaining:
            selected[index] = part
            remaining -= size
    for index, part in corrections.items():
        size = measure_narrative_length(part, language)
        if size > remaining:
            break
        selected[index] = part
        remaining -= size
    return separator.join(selected[i] for i in sorted(selected))


class SummaryGenerator:
    """Generates summaries and compresses stories."""

    def __init__(self, client: AIClient):
        self.client = client

    @classmethod
    def for_compatibility_generator(cls, generator: Any) -> "SummaryGenerator":
        """Resolve the shared service behind an EventGenerator or legacy stub."""
        existing = getattr(generator, "summary_gen", None)
        if isinstance(existing, cls):
            return existing
        if callable(getattr(generator, "generate_completion", None)):
            return cls(_LegacyCompletionClientAdapter(generator))  # type: ignore[arg-type]
        client = getattr(generator, "ai_client", None)
        if client is not None:
            return cls(client)
        return cls(_LegacyCompletionClientAdapter(generator))  # type: ignore[arg-type]

    @classmethod
    def _checked_text(
        cls, value: Any, budget: InformationBudget, *, intermediate: bool = False,
        allow_envelope: bool = False,
    ) -> str:
        text, _ = cls._checked_candidate(
            value, budget, intermediate=intermediate, allow_envelope=allow_envelope,
        )
        return text

    @classmethod
    def _checked_candidate(
        cls, value: Any, budget: InformationBudget, *, intermediate: bool = False,
        allow_envelope: bool = False, period: Optional[PeriodSource] = None,
    ) -> tuple[str, bool]:
        """Never settle a reward or mark extraction complete on a placeholder."""
        if not isinstance(value, str):
            raise ValueError("invalid summary type")
        wrapped = _re.sub(r"^```(?:json)?\s*|\s*```$", "", value.strip(), flags=_re.I)
        if wrapped.startswith("{") or (wrapped.startswith("[") and wrapped.endswith("]")):
            data = json.loads(wrapped)
            if (not isinstance(data, dict) or not isinstance(data.get("summary"), str)
                    or (not allow_envelope and set(data) != {"summary"})):
                raise ValueError("unexpected nested summary structure")
            value = data["summary"]
            if not usable_summary(value):
                raise ValueError("invalid nested summary")
        source = cls._summary_body(value)
        cleaned = apply_professional_risk_guardrail(source)
        if not usable_summary(cleaned):
            raise ValueError("invalid summary content")
        if intermediate:
            return cleaned, True
        compact = compact_display_summary(cleaned, budget)
        shortened = not compact.startswith(cleaned)
        unsafe = bool(find_unsafe_professional_claims(compact)) or (
            source != cleaned and mixed_claim_language(source)
        )
        if period is not None and (shortened or unsafe):
            candidate, award = recover_period(
                source, budget, period, corrected="" if shortened else compact,
            )
            # Preserve ordinary hard-content recovery if even the first
            # sentence cannot fit. Do not retry an unsafe or disputed cut.
            if (not candidate and not usable_summary(compact)
                    and not unsafe and not find_unsafe_professional_claims(source)):
                raise ValueError("summary exceeds available space")
            return candidate, award
        if unsafe or (shortened and find_unsafe_professional_claims(source)):
            compact = _compact_guarded_summary(source, budget)
            if find_unsafe_professional_claims(compact):
                raise ValueError("unsafe summary")
        if not usable_summary(compact):
            raise ValueError("summary exceeds available space")
        return compact, period is None or source == cleaned

    @classmethod
    def _safe_fallback(cls, story: str, language: str) -> str:
        """Preserve qualitative prose even when both structured attempts fail."""
        safe = sanitize_authoritative_financial_clauses(story)
        try:
            return cls._checked_text(safe, resolve_information_budget("week", language))
        except ValueError:
            return display_summary_overflow_fallback(language)

    def generate_display_summary(
        self,
        *,
        summary_kind: str,
        prompt: str,
        language: str,
        fallback: str,
        temperature: float = 0.7,
        evidence: Optional[list[str]] = None,
        period: Optional[PeriodSource] = None,
        intermediate: bool = False,
        is_current: Optional[Callable[[], bool]] = None,
    ) -> str:
        """Generate recoverable display prose using the shared localized budget."""
        if evidence:
            # A missing four-week review may expose a whole year of original
            # chapters. Reduce only the overflow, preserving their input order.
            windows = pack(Evidence(0, 0, text) for text in evidence)
            while len(windows) > 1:
                children = []
                instruction = (
                    "依时间总结这一段已发生的故事，保留主要人物、选择、转折、后果与未决事项。只返回正文。"
                    if language == "zh" else
                    "Summarize this part chronologically. Keep the people, choices, consequences and open questions. Return only the text."
                )
                for window in windows:
                    child = self.generate_display_summary(
                        summary_kind="month", prompt=f"{instruction}\n\n{window.text}",
                        language=language, fallback="", temperature=temperature, intermediate=True,
                        is_current=is_current,
                    )
                    if not child or len(child) >= EVIDENCE_MAX_CHARS // 2:
                        return fallback
                    children.append(Evidence(0, 0, child))
                windows = pack(children)
            prompt = f"{prompt}\n\n{windows[0].text}"
        if is_current and not is_current():
            return fallback
        budget = resolve_information_budget(summary_kind, language)
        user_prompt = f"{prompt}\n\n{format_information_budget_requirement(summary_kind, language)}"
        try:
            summary = self.client.call_with_retry(
                system_prompt=get_system_prompt("narrative_summary", language),
                user_prompt=user_prompt,
                retry_count=2,
                temperature=temperature,
                max_tokens=2048,
                language=language,
            )
            text, _ = self._checked_candidate(
                summary, budget, intermediate=intermediate, allow_envelope=True, period=period,
            )
            return text or fallback
        except Exception as exc:
            logger.warning("Display summary failed error_type=%s", type(exc).__name__)
            return fallback

    # -------------------- Story Compression --------------------

    def compress_story(
        self,
        story: str,
        choice: str,
        language: str,
        pending_storylines: Optional[list] = None,
        established_facts: Optional[list] = None,
        character_habits: Optional[list] = None,
    ) -> Dict[str, Any]:
        """
        Compress a story into a summary and evaluate storyline status.

        Args:
            story: The full story text
            choice: The player's choice text
            language: Language code ('zh' or 'en')
            pending_storylines: Current pending storylines for evaluation
            established_facts: Current established world facts
            character_habits: Current character habits for tracking changes

        Returns:
            Dict with 'summary', 'storyline_updates', 'fact_updates',
            'event_concluded', 'foreshadowing_seeds', 'habit_updates'
        """
        from config.prompts import get_story_compression_prompt

        logger.info(f"Compressing story of {len(story)} chars")

        prompt = get_story_compression_prompt(
            story,
            choice,
            language,
            pending_storylines,
            established_facts,
            character_habits,
        )

        sys_prompt = get_system_prompt("story_compressor", language)

        last_error: Optional[str] = None
        for attempt in range(2):
            try:
                user_prompt = prompt
                if attempt > 0 and last_error:
                    feedback = (
                        f"\n\n【上次生成失败，原因：{last_error}。请避免同样的问题，确保输出有效的JSON格式。】"
                        if language == "zh"
                        else f"\n\n[Previous attempt failed: {last_error}. Please ensure valid JSON output.]"
                    )
                    user_prompt = prompt + feedback

                content = self.client.call(
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                    temperature=0.5,
                    max_tokens=4096,
                )

                # Try to parse as JSON
                data = extract_json(content)
                if data and "summary" in data:
                    summary = self._checked_text(
                        data["summary"], resolve_information_budget("week", language)
                    )
                    storyline_updates = data.get("storyline_updates", [])
                    fact_updates = data.get("fact_updates", [])
                    event_concluded = data.get("event_concluded", True)
                    foreshadowing_seeds = data.get("foreshadowing_seeds", [])
                    habit_updates = data.get("habit_updates", [])
                    logger.info(
                        f"Compressed to {len(summary)} chars with "
                        f"{len(storyline_updates)} storyline updates, "
                        f"{len(fact_updates)} fact updates, "
                        f"event_concluded={bool(event_concluded)}, "
                        f"{len(foreshadowing_seeds)} foreshadowing seeds, "
                        f"{len(habit_updates)} habit updates"
                    )
                    return {
                        "summary": summary,
                        "storyline_updates": storyline_updates,
                        "fact_updates": fact_updates,
                        "event_concluded": event_concluded,
                        "foreshadowing_seeds": foreshadowing_seeds,
                        "habit_updates": habit_updates,
                    }

                # JSON parsed but missing 'summary' field
                last_error = f"JSON缺少summary字段，返回keys: {list(data.keys()) if data else 'None'}"
                logger.warning("Invalid summary on attempt %d/2", attempt + 1)

                # On last attempt, try fallback extraction
                if attempt == 1:
                    logger.warning("Attempting summary-only extraction")
                    summary_text = self._extract_summary_from_raw(
                        content, story, language
                    )
                    summary_text = self._checked_text(
                        summary_text, resolve_information_budget("week", language)
                    )
                    logger.info(f"Fallback summary: {len(summary_text)} chars")
                    return {
                        "summary": summary_text,
                        "storyline_updates": [],
                        "fact_updates": [],
                        "event_concluded": True,
                        "foreshadowing_seeds": [],
                        "habit_updates": [],
                    }

            except PROVIDER_STOP_ERRORS:
                break
            except Exception as e:
                last_error = str(e)
                logger.warning("Summary attempt %d/2 failed error_type=%s", attempt + 1, type(e).__name__)

        logger.error("compress_story failed, using sentence fallback")
        fallback = self._safe_fallback(story, language)
        return {
            "summary": fallback,
            "storyline_updates": [],
            "fact_updates": [],
            "event_concluded": True,
            "foreshadowing_seeds": [],
            "habit_updates": [],
        }

    # -------------------- Split Compression (Parallel) --------------------

    def compress_narrative(
        self,
        story: str,
        choice: str,
        language: str,
        pending_storylines: Optional[list[Any]] = None,
        pending_causes: Optional[list[Any]] = None,
    ) -> Dict[str, Any]:
        """
        Narrative compression only: summary + event_concluded + storyline_updates.
        Designed to run in parallel with extract_world_updates.

        Returns:
            Dict with 'summary', 'event_concluded', 'storyline_updates'
        """
        from config.prompts import get_narrative_compression_prompt

        logger.info(f"[Narrative] Compressing story of {len(story)} chars")

        prompt = get_narrative_compression_prompt(
            story,
            choice,
            language,
            pending_storylines,
            pending_causes=pending_causes,
        )
        sys_prompt = get_system_prompt("story_compressor", language)

        last_error: Optional[str] = None
        for attempt in range(2):
            try:
                user_prompt = prompt
                if attempt > 0 and last_error:
                    feedback = (
                        f"\n\n【上次生成失败，原因：{last_error}。请避免同样的问题，确保输出有效的JSON格式。】"
                        if language == "zh"
                        else f"\n\n[Previous attempt failed: {last_error}. Please ensure valid JSON output.]"
                    )
                    user_prompt = prompt + feedback

                content = self.client.call(
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                    temperature=0.5,
                    max_tokens=4096,
                )

                data = extract_json(content)
                if isinstance(data, dict) and isinstance(data.get("summary"), str):
                    summary = self._checked_text(
                        data["summary"], resolve_information_budget("week", language)
                    )
                    storyline_updates = data.get("storyline_updates", [])
                    if not isinstance(storyline_updates, list) or not all(
                        isinstance(item, dict) for item in storyline_updates
                    ):
                        raise ValueError("invalid storyline updates")
                    event_concluded = data.get("event_concluded", True)
                    logger.info(
                        f"[Narrative] Compressed to {len(summary)} chars, "
                        f"{len(storyline_updates)} storyline updates, "
                        f"event_concluded={bool(event_concluded)}"
                    )
                    memory = normalize_narrative_memory(
                        data.get("narrative_memory"), f"{story}\n{choice}", pending_causes or []
                    )
                    return {
                        "summary": summary,
                        "event_concluded": event_concluded,
                        "storyline_updates": storyline_updates,
                        **({"narrative_memory": memory} if memory else {}),
                    }

                last_error = f"JSON缺少summary字段，返回keys: {list(data.keys()) if data else 'None'}"
                logger.warning("Invalid summary on attempt %d/2", attempt + 1)

                if attempt == 1:
                    summary_text = self._extract_summary_from_raw(
                        content, story, language
                    )
                    summary_text = self._checked_text(
                        summary_text, resolve_information_budget("week", language)
                    )
                    return {
                        "extraction_failed": True,
                        "summary": summary_text,
                        "event_concluded": True,
                        "storyline_updates": [],
                    }

            except PROVIDER_STOP_ERRORS:
                break
            except Exception as e:
                last_error = str(e)
                logger.warning("Summary attempt %d/2 failed error_type=%s", attempt + 1, type(e).__name__)

        logger.error(
            "[Narrative] compress_narrative failed, using sentence fallback"
        )
        fallback = self._safe_fallback(story, language)
        return {
            "extraction_failed": True,
            "summary": fallback,
            "event_concluded": True,
            "storyline_updates": [],
        }

    def extract_world_updates(
        self,
        story: str,
        choice: str,
        language: str,
        established_facts: Optional[list] = None,
        character_habits: Optional[list] = None,
    ) -> Dict[str, Any]:
        """
        World state extraction only: fact_updates, foreshadowing_seeds,
        habit_updates, location_updates, career_updates,
        commitment_updates, causal_updates.
        Designed to run in parallel with compress_narrative.

        Returns:
            Dict with all world extraction fields.
        """
        from config.prompts import get_world_extraction_prompt

        logger.info(f"[WorldExtract] Extracting world updates from {len(story)} chars")

        prompt = get_world_extraction_prompt(
            story,
            choice,
            language,
            established_facts,
            character_habits,
        )
        sys_prompt = get_system_prompt("story_compressor", language)

        _empty_result: Dict[str, Any] = {
            "fact_updates": [],
            "foreshadowing_seeds": [],
            "habit_updates": [],
            "location_updates": [],
            "career_updates": [],
            "commitment_updates": [],
            "causal_updates": [],
        }

        last_error: Optional[str] = None
        for attempt in range(2):
            try:
                user_prompt = prompt
                if attempt > 0 and last_error:
                    feedback = (
                        f"\n\n【上次生成失败，原因：{last_error}。请避免同样的问题，确保输出有效的JSON格式。】"
                        if language == "zh"
                        else f"\n\n[Previous attempt failed: {last_error}. Please ensure valid JSON output.]"
                    )
                    user_prompt = prompt + feedback

                content = self.client.call(
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                    temperature=0.5,
                    max_tokens=4096,
                )

                data = extract_json(content)
                if isinstance(data, dict) and _empty_result.keys() & data.keys():
                    result = {key: data.get(key, []) for key in _empty_result}
                    for key, updates in result.items():
                        if not isinstance(updates, list) or not all(
                            isinstance(item, dict) for item in updates
                        ):
                            raise ValueError(f"invalid world update list: {key}")
                    total_items = sum(len(v) for v in result.values())
                    logger.info(
                        f"[WorldExtract] Extracted {total_items} total items across {len(result)} categories"
                    )
                    return result

                last_error = f"JSON解析失败，返回类型: {type(data).__name__}"
                logger.warning("Invalid summary on attempt %d/2", attempt + 1)

            except PROVIDER_STOP_ERRORS:
                break
            except Exception as e:
                last_error = str(e)
                logger.warning("Summary attempt %d/2 failed error_type=%s", attempt + 1, type(e).__name__)

        logger.error(
            "[WorldExtract] extract_world_updates failed, returning empty"
        )
        return {**_empty_result, "extraction_failed": True}

    def extract_daily_world_projection(
        self,
        story: str,
        options: list[Any],
        tracked_state: Any = None,
        *,
        language: str = "zh",
        retry_count: int = 2,
        reduced_tokens: bool = False,
    ) -> "WorldProjectionPayload":
        """Extract a typed daily projection without converting failures to empty data."""
        from config.prompts import get_daily_world_projection_prompt
        from src.game.world_projection_schema import (
            WorldProjectionExtractionError,
            validate_projection_payload,
        )

        prompt = get_daily_world_projection_prompt(
            story, options, language, tracked_state
        )
        system_prompt = get_system_prompt("story_compressor", language)
        last_error: Optional[WorldProjectionExtractionError] = None
        attempts = max(1, int(retry_count))
        for attempt in range(attempts):
            try:
                data = self.client.call_json(
                    system_prompt=system_prompt,
                    user_prompt=prompt,
                    temperature=0.5,
                    max_tokens=4000 if reduced_tokens else 4096,
                    thinking=False,
                    # One reservation funds one request. A deadline disables
                    # transport retries, token fallback and model switching.
                    request_deadline=time.monotonic() + _PROJECTION_ATTEMPT_SECONDS,
                    response_format={"type": "json_object"},
                    allow_truncation_recovery=False,
                )
                if not isinstance(data, dict):
                    response_type = type(data).__name__
                    if data is None:
                        response_type = "empty response"
                    raise WorldProjectionExtractionError(
                        f"Daily world projection response was {response_type}, not a JSON object",
                        code="invalid_json",
                    )
                return validate_projection_payload(data, story, options, tracked_state)
            except WorldProjectionExtractionError as exc:
                last_error = exc
            except AIResponseTruncatedError:
                last_error = WorldProjectionExtractionError(
                    "Daily world projection reached the output limit",
                    code="provider_truncated",
                )
            except openai.APIStatusError as exc:
                if exc.response.headers.get("x-should-retry") == "false":
                    raise WorldProjectionExtractionError(
                        "Daily world projection retry denied", code="provider_retry_denied"
                    ) from exc
                rejected = exc.code == "invalid_max_tokens"
                reduced_tokens = reduced_tokens or rejected
                last_error = WorldProjectionExtractionError(
                    "Daily world projection provider rejected the request",
                    code="provider_max_tokens_rejected" if rejected else "provider_error",
                )
            except TimeoutError as exc:
                last_error = WorldProjectionExtractionError(
                    f"Daily world projection provider timed out: {exc}",
                    code="provider_timeout",
                )
            except Exception as exc:
                last_error = WorldProjectionExtractionError(
                    f"Daily world projection provider failed: {exc}",
                    code="provider_error",
                )
            logger.warning(
                "[DailyWorldProjection] attempt %s/%s failed error_type=%s",
                attempt + 1, attempts, type(last_error).__name__,
            )

        assert last_error is not None
        raise last_error

    def compress_and_extract(
        self,
        story: str,
        choice: str,
        language: str,
        pending_storylines: Optional[list] = None,
        established_facts: Optional[list] = None,
        character_habits: Optional[list] = None,
    ) -> Dict[str, Any]:
        """P1-成本优化：叙事压缩 + 世界状态提取合并为一次 LLM 调用。

        故事原文只发送一次；返回的 dict 同时包含 narrative 字段
        （summary / event_concluded / storyline_updates）与 world 字段
        （fact_updates / foreshadowing_seeds / habit_updates / location_updates /
        career_updates / commitment_updates / causal_updates）。
        """
        from config.prompts import get_combined_choice_postprocess_prompt

        logger.info(f"[CombinedPostprocess] Processing story of {len(story)} chars")

        prompt = get_combined_choice_postprocess_prompt(
            story,
            choice,
            language,
            pending_storylines,
            established_facts,
            character_habits,
        )
        sys_prompt = get_system_prompt("story_compressor", language)

        last_error: Optional[str] = None
        for attempt in range(2):
            try:
                user_prompt = prompt
                if attempt > 0 and last_error:
                    feedback = (
                        f"\n\n【上次生成失败，原因：{last_error}。请避免同样的问题，确保输出有效的JSON格式。】"
                        if language == "zh"
                        else f"\n\n[Previous attempt failed: {last_error}. Please ensure valid JSON output.]"
                    )
                    user_prompt = prompt + feedback

                content = self.client.call(
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                    temperature=0.5,
                    max_tokens=8192,
                )

                data = extract_json(content)
                if data and isinstance(data, dict) and "summary" in data:
                    summary = self._checked_text(
                        data["summary"], resolve_information_budget("week", language)
                    )
                    result = {
                        "summary": summary,
                        "event_concluded": data.get("event_concluded", True),
                        "storyline_updates": data.get("storyline_updates", []),
                    }
                    for key in (
                        "fact_updates",
                        "foreshadowing_seeds",
                        "habit_updates",
                        "location_updates",
                        "career_updates",
                        "commitment_updates",
                        "causal_updates",
                    ):
                        result[key] = data.get(key, [])
                    logger.info(
                        f"[CombinedPostprocess] summary={len(summary)} chars, "
                        f"storylines={len(result['storyline_updates'])}, "
                        f"facts={len(result['fact_updates'])}"
                    )
                    return result

                last_error = f"JSON缺少summary字段，返回keys: {list(data.keys()) if data else 'None'}"
                logger.warning("Invalid summary on attempt %d/2", attempt + 1)

            except PROVIDER_STOP_ERRORS:
                break
            except Exception as e:
                last_error = str(e)
                logger.warning("Summary attempt %d/2 failed error_type=%s", attempt + 1, type(e).__name__)

        logger.error(
            "[CombinedPostprocess] failed, returning deterministic fallback"
        )
        fallback = self._safe_fallback(story, language)
        return {
            "summary": fallback,
            "event_concluded": True,
            "storyline_updates": [],
            "fact_updates": [],
            "foreshadowing_seeds": [],
            "habit_updates": [],
            "location_updates": [],
            "career_updates": [],
            "commitment_updates": [],
            "causal_updates": [],
        }

    # -------------------- Weekly Summary --------------------

    def generate_weekly_summary(
        self,
        rounds: List[Dict[str, Any]],
        character_settings: Optional[Dict[str, Any]],
        language: str,
        game_date_info: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Generate weekly summary and bonus effects.

        Args:
            rounds: List of round records for the week
            character_settings: Character background settings
            language: Language code ('zh' or 'en')
            game_date_info: Game-internal date info

        Returns:
            Dict with 'summary' and 'bonus_effects'
        """
        from config.prompts import get_weekly_summary_prompt

        logger.info(f"Generating weekly summary for {len(rounds)} rounds")

        # A stale answer (including malformed JSON) cannot authorize another
        # request or a reward on a newly edited record with the same wording.
        snapshot = deepcopy(rounds)
        prompt = get_weekly_summary_prompt(
            snapshot, character_settings, language, game_date_info
        )
        period = weekly_source(snapshot)
        sys_prompt = get_system_prompt("weekly_summary", language)

        last_error: Optional[str] = None
        for attempt in range(2):
            if rounds != snapshot:
                break
            try:
                user_prompt = prompt
                if attempt > 0 and last_error:
                    feedback = (
                        f"\n\n【上次生成失败，原因：{last_error}。请避免同样的问题，确保输出有效的JSON格式。】"
                        if language == "zh"
                        else f"\n\n[Previous attempt failed: {last_error}. Please ensure valid JSON output.]"
                    )
                    user_prompt = prompt + feedback

                content = self.client.call(
                    system_prompt=sys_prompt,
                    user_prompt=user_prompt,
                    temperature=0.7,
                    max_tokens=4096,
                )
                # Extract JSON
                data = extract_json(content)
                if isinstance(data, dict):
                    summary, award = self._checked_candidate(
                        data.get("summary"), resolve_information_budget("week", language), period=period,
                    )
                    if not summary or rounds != snapshot:
                        break
                    bonus_effects = data.get("bonus_effects")
                    valid_bonus = {}
                    if award and isinstance(bonus_effects, dict):
                        for key in ("energy", "mood", "knowledge"):
                            val = bonus_effects.get(key)
                            if (type(val) is int or type(val) is float) and -20 <= val <= 20:
                                valid_bonus[key] = int(val)

                    return {"summary": summary, "bonus_effects": valid_bonus}

                last_error = "JSON解析失败，未能提取有效结果"
                logger.warning("Invalid summary on attempt %d/2", attempt + 1)

            except PROVIDER_STOP_ERRORS:
                break
            except Exception as e:
                last_error = type(e).__name__

        # Fallback
        logger.error("generate_weekly_summary failed, using fallback")
        return {
            "summary": (
                "本周平静地度过了。"
                if language == "zh"
                else "This week passed quietly."
            ),
            "bonus_effects": {},
        }

    # -------------------- Four-Week Summary --------------------

    def generate_four_week_summary(
        self,
        stories: List[str],
        decisions: List[Dict[str, Any]],
        character_settings: Optional[Dict[str, Any]] = None,
        language: str = "zh",
        game_date_info: Optional[Dict[str, Any]] = None,
        is_current: Optional[Callable[[], bool]] = None,
    ) -> str:
        """
        Generate a summary for the past 4 weeks.

        Args:
            stories: List of story descriptions from the past 4 weeks
            decisions: List of decisions made in the past 4 weeks
            character_settings: Character background settings
            language: Language code
            game_date_info: Game-internal date info

        Returns:
            Summary text
        """
        from config.prompts.summary_prompts import four_week_material, get_four_week_summary_prompt

        evidence = None
        period = PeriodSource()
        if game_date_info and game_date_info.get("timeline_version") == 2:
            period = monthly_source(stories, decisions)
            prompt, evidence = four_week_material(stories, decisions, language, game_date_info)
        else:
            prompt = get_four_week_summary_prompt(
                stories, decisions, character_settings, language, game_date_info
            )
        return self.generate_display_summary(
            summary_kind="month",
            evidence=evidence,
            # Legacy stories may contain only a pre-choice 200-character excerpt.
            period=period,
            is_current=is_current,
            prompt=prompt,
            language=language,
            fallback=(
                "这4周平静地度过了。"
                if language == "zh"
                else "These 4 weeks passed quietly."
            ),
        )

    # -------------------- Yearly Summary --------------------

    def generate_yearly_summary(
        self,
        four_week_summaries: List[Dict[str, Any]],
        character_settings: Optional[Dict[str, Any]] = None,
        start_week: int = 0,
        end_week: int = 47,
        language: str = "zh",
        game_date_info: Optional[Dict[str, Any]] = None,
        is_current: Optional[Callable[[], bool]] = None,
    ) -> str:
        """
        Generate a yearly summary based on 4-week summaries.

        Args:
            four_week_summaries: List of 4-week summaries (up to 12)
            character_settings: Character background settings
            start_week: Starting week number
            end_week: Ending week number
            language: Language code
            game_date_info: Game-internal date info

        Returns:
            Yearly summary text
        """
        from config.prompts.summary_prompts import get_yearly_summary_prompt, yearly_material

        evidence = None
        if game_date_info and game_date_info.get("timeline_version") == 2:
            prompt, evidence = yearly_material(four_week_summaries, language, game_date_info)
        else:
            prompt = get_yearly_summary_prompt(
                four_week_summaries, character_settings, start_week, end_week, language, game_date_info,
            )
        return self.generate_display_summary(
            summary_kind="year",
            evidence=evidence,
            is_current=is_current,
            prompt=prompt,
            language=language,
            fallback=(
                "这一年充满了各种经历。"
                if language == "zh"
                else "This year was full of experiences."
            ),
        )

    # -------------------- Internal Helpers --------------------

    @staticmethod
    def _clean_summary_text(summary: str) -> str:
        return apply_professional_risk_guardrail(SummaryGenerator._summary_body(summary))

    @staticmethod
    def _summary_body(summary: str) -> str:
        """
        Clean summary text by removing any residual code block markers,
        JSON structural artifacts, or nested format prefixes.
        This is a final safety net applied to ALL summary paths.
        """
        if not summary:
            return summary

        # Remove code block markers (backticks and single quotes, with optional lang tag)
        cleaned = _re.sub(r"`{3}(?:json)?\s*", "", summary)
        cleaned = _re.sub(r"`{3}", "", cleaned)
        cleaned = _re.sub(r"'{3}(?:json)?\s*", "", cleaned)
        cleaned = _re.sub(r"'{3}", "", cleaned)

        # Remove standalone "json" / "JSON" prefix at the start
        cleaned = _re.sub(r"^\s*[Jj][Ss][Oo][Nn]\s*[：:]?\s*", "", cleaned)

        # Remove JSON structural prefix: {"summary":" or "summary":" or summary:
        cleaned = _re.sub(
            r'^\s*\{?\s*["\']?summary["\']?\s*[：:]\s*["\']?', "", cleaned
        )

        # Remove trailing JSON artifacts: "} or '} or just }
        cleaned = _re.sub(r'["\']?\s*\}\s*$', "", cleaned)

        # Remove any remaining leading/trailing quotes that wrap the entire text
        cleaned = cleaned.strip()
        if len(cleaned) >= 2 and cleaned[0] == '"' and cleaned[-1] == '"':
            cleaned = cleaned[1:-1]

        return cleaned.strip()

    @staticmethod
    def _extract_summary_from_raw(
        content: str, original_story: str, language: str
    ) -> str:
        """
        Try to extract a clean summary from raw/malformed AI response.
        Handles cases where JSON parsing fails but summary text exists.

        Args:
            content: Raw AI response text
            original_story: Original story for last-resort truncation
            language: Language code

        Returns:
            Clean summary text without any JSON/code markers
        """
        text = content.strip()

        # Strategy 1: Try to extract "summary" value via regex from partial JSON
        summary_match = _re.search(r'"summary"\s*:\s*"((?:[^"\\]|\\.)*)"', text)
        if summary_match:
            extracted = summary_match.group(1)
            extracted = (
                extracted.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")
            )
            return compact_display_summary(
                extracted, resolve_information_budget("week", language)
            )

        # Strategy 2: Remove all JSON/code markers and extract readable text
        cleaned = text
        cleaned = _re.sub(r"```(?:json)?\s*", "", cleaned)
        cleaned = _re.sub(r"```", "", cleaned)
        cleaned = _re.sub(r"'''(?:json)?\s*", "", cleaned)
        cleaned = _re.sub(r"'''", "", cleaned)
        cleaned = cleaned.strip().strip("{}").strip()
        value_match = _re.search(r'"[^"]+"\s*:\s*"((?:[^"\\]|\\.)*)"', cleaned)
        if value_match:
            extracted = value_match.group(1)
            return compact_display_summary(
                extracted, resolve_information_budget("week", language)
            )

        # Strategy 3: If cleaned text is reasonable length, use it
        cleaned = _re.sub(r'"[^"]+"\s*:', "", cleaned)  # Remove JSON keys
        cleaned = _re.sub(r"[{}\[\],]", "", cleaned)  # Remove JSON syntax chars
        cleaned = _re.sub(r"\s+", " ", cleaned).strip().strip('"')
        if 5 < len(cleaned) < 800:
            return compact_display_summary(
                cleaned, resolve_information_budget("week", language)
            )

        return compact_display_summary(
            original_story, resolve_information_budget("week", language)
        )
