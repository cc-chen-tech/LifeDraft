"""AI event generation package.

Architecture (post-refactoring):
  client.py              - AIClient: unified AI calling abstraction
  system_prompts.py      - Centralized system prompt registry (KV cache)
  story_generator.py     - StoryGenerator: story text generation
  option_generator.py    - OptionGenerator: option generation + validation
  summary_generator.py   - SummaryGenerator: compression + summaries
  story_rewriter.py      - StoryRewriter: rewriting + regeneration
  profile_synthesizer.py - ProfileSynthesizer: character profile synthesis
  generator.py           - EventGenerator: backward-compatible Facade
  consistency_validator.py - Story consistency validation
  story_analyzer.py      - Dynamic fact extraction
  cache.py               - Event caching
  models.py              - Data models
  utils.py               - Utilities
"""

from src.observability.story_logging import protect_story_logs

protect_story_logs(
    __name__,
    legacy="""
        cache generator profile_synthesizer story_analyzer image_client image_generator
        creative.emotional_arc creative.foreshadowing_tech creative.novelty_scorer
        creative.preference_learner
        harness.cause_effect_validator harness.character_state_validator harness.commitment_validator
        harness.diagnostics harness.info_barrier_validator harness.item_continuity_validator
        harness.metrics harness.narrative_validators harness.npc_attribute_validator
        harness.polish_controller harness.preflight_checker harness.retry_controller
        harness.spatial_validator harness.temporal_validator
        narrative.character_arc narrative.conflict_tower narrative.fate_echo narrative.style_manifest
        narrative.style_matcher narrative.style_prompt_builder narrative.style_validator
        narrative.world_breathing
    """,
    reviewed="""
        story_generator summary_generator option_generator quick_validator
        consistency_validator long_story_context story_rewriter image_prompt_builder
    """,
)
