"""Unified feature flag system.

Inspired by Claude Code's feature() gate pattern. Centralizes all
experimental feature toggles with environment variable mapping.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Dict

from typing_extensions import TypedDict

logger = logging.getLogger(__name__)


class FeatureFlags(TypedDict, total=False):
    """All available feature flags."""

    constraint_harness: bool
    narrative_style_engine: bool
    creative_enhancement: bool
    epic_narrative: bool
    daily_projection_observed_only: bool
    daily_story_evidence: bool
    model_fallback: bool
    truncation_recovery: bool
    reactive_compression: bool
    parallel_postprocessing: bool
    generation_state_tracking: bool
    story_voice_reading: bool
    story_video: bool
    soft_narrative_lengths: bool
    unified_narrative_budgets: bool
    protect_narrative_candidates: bool
    structured_story_memory: bool
    save_point_confirmation: bool
    daily_timeline_v2: bool
    daily_recommended_prefetch: bool
    daily_recommended_tts_prefetch: bool
    daily_choice_payoff: bool
    daily_listening_length: bool
    daily_listening_guide: bool
    compact_daily_opening_prompt: bool
    daily_enrichment_history: bool
    daily_world_projection_v1: bool
    four_week_retry_limit: bool
    ai_narration_plan: bool


# Mapping from feature flag name -> environment variable name
_ENV_VAR_MAP: Dict[str, str] = {
    "constraint_harness": "ENABLE_CONSTRAINT_HARNESS",
    "narrative_style_engine": "ENABLE_NARRATIVE_STYLE_ENGINE",
    "creative_enhancement": "ENABLE_CREATIVE_ENHANCEMENT",
    "epic_narrative": "ENABLE_EPIC_NARRATIVE",
    "daily_projection_observed_only": "ENABLE_DAILY_PROJECTION_OBSERVED_ONLY",
    "daily_story_evidence": "ENABLE_DAILY_STORY_EVIDENCE",
    "model_fallback": "ENABLE_MODEL_FALLBACK",
    "truncation_recovery": "ENABLE_TRUNCATION_RECOVERY",
    "reactive_compression": "ENABLE_REACTIVE_COMPRESSION",
    "parallel_postprocessing": "ENABLE_PARALLEL_POSTPROCESSING",
    "generation_state_tracking": "ENABLE_GENERATION_STATE_TRACKING",
    "story_voice_reading": "ENABLE_STORY_VOICE_READING",
    "story_video": "ENABLE_STORY_VIDEO",
    "soft_narrative_lengths": "ENABLE_SOFT_NARRATIVE_LENGTHS",
    "unified_narrative_budgets": "ENABLE_UNIFIED_NARRATIVE_BUDGETS",
    "protect_narrative_candidates": "ENABLE_PROTECT_NARRATIVE_CANDIDATES",
    "structured_story_memory": "ENABLE_STRUCTURED_STORY_MEMORY",
    "save_point_confirmation": "ENABLE_SAVE_POINT_CONFIRMATION",
    "daily_timeline_v2": "ENABLE_DAILY_TIMELINE_V2",
    "daily_recommended_prefetch": "ENABLE_DAILY_RECOMMENDED_PREFETCH",
    "daily_recommended_tts_prefetch": "ENABLE_DAILY_RECOMMENDED_TTS_PREFETCH",
    "daily_choice_payoff": "ENABLE_DAILY_CHOICE_PAYOFF",
    "daily_listening_length": "ENABLE_DAILY_LISTENING_LENGTH",
    "daily_listening_guide": "ENABLE_DAILY_LISTENING_GUIDE",
    "compact_daily_opening_prompt": "ENABLE_COMPACT_DAILY_OPENING_PROMPT",
    "daily_enrichment_history": "ENABLE_DAILY_ENRICHMENT_HISTORY",
    "daily_world_projection_v1": "ENABLE_DAILY_WORLD_PROJECTION_V1",
    "four_week_retry_limit": "ENABLE_FOUR_WEEK_RETRY_LIMIT",
    "ai_narration_plan": "ENABLE_AI_NARRATION_PLAN",
}

FEATURE_DEFAULTS: FeatureFlags = {
    "constraint_harness": False,
    "narrative_style_engine": False,
    "creative_enhancement": False,
    "epic_narrative": False,
    "daily_projection_observed_only": False,
    "daily_story_evidence": False,
    "model_fallback": False,
    "truncation_recovery": True,  # ★ 软限制默认开启：截断后自动续写
    "reactive_compression": False,
    "parallel_postprocessing": False,
    "generation_state_tracking": False,
    "story_voice_reading": True,
    "story_video": False,
    "soft_narrative_lengths": False,
    "unified_narrative_budgets": False,
    "protect_narrative_candidates": False,
    "structured_story_memory": False,
    "save_point_confirmation": False,
    "daily_timeline_v2": False,
    "daily_recommended_prefetch": False,
    "daily_recommended_tts_prefetch": False,
    "daily_choice_payoff": False,
    "daily_listening_length": False,
    "daily_listening_guide": False,
    "compact_daily_opening_prompt": False,
    "daily_enrichment_history": False,
    "daily_world_projection_v1": False,
    "four_week_retry_limit": False,
    # AI narration plans are the preferred path; the service has a deterministic
    # fallback and can be forced to use it with ENABLE_AI_NARRATION_PLAN=false.
    "ai_narration_plan": True,
}


# Module-level override storage (for testing)
_overrides: Dict[str, bool] = {}
_lock = threading.Lock()


def get_feature(name: str) -> bool:
    """Get the current value of a feature flag.

    Priority: override > environment variable > default
    """
    # 1. Check overrides
    with _lock:
        if name in _overrides:
            return _overrides[name]

    # 2. Check environment variable
    env_var = _ENV_VAR_MAP.get(name)
    if env_var is not None:
        env_val = os.environ.get(env_var)
        if env_val is not None:
            return env_val.lower() in ("true", "1", "yes")

    # 3. Return default (False for unknown flags)
    default: bool = bool(FEATURE_DEFAULTS.get(name, False))
    return default


def use_listening_guide() -> bool:
    """The writer and the speculative cache must use the same set of prerequisites."""
    return (
        get_feature("daily_listening_guide") and get_feature("daily_choice_payoff")
        and get_feature("daily_world_projection_v1")
        and get_feature("daily_enrichment_history") and get_feature("daily_story_evidence")
    )


def protect_narrative_candidates(game_id: object) -> bool:
    """Resolve the rollout once per round, before selecting a candidate."""
    return get_feature("protect_narrative_candidates")


def set_feature(name: str, value: bool) -> None:
    """Override a feature flag value (for testing only)."""
    with _lock:
        _overrides[name] = value


def reset_features() -> None:
    """Reset all feature flag overrides (for testing only)."""
    with _lock:
        _overrides.clear()


def get_all_features() -> FeatureFlags:
    """Return current state of all feature flags."""
    result: Dict[str, bool] = {}
    for name in FEATURE_DEFAULTS:
        result[name] = get_feature(name)
    return FeatureFlags(**result)  # type: ignore
