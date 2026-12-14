## Context
Paragraph audio and seek cues already work. User-selected voice becomes narrator.
## Goals / Non-Goals
Keep single mode compatible. Preserve every original character. Voice cloning is out of scope.
## Decisions
Bind persistent cast and overrides to owned saves. Use time-specific age bands, conservative aliases, quote offsets and validated speaker choices. Speculation uses a private snapshot. Hash the ordered plan into media identity. Combine clips into paragraphs before publishing. Keep paragraph indexes stable.
## Risks / Trade-offs
Short clips increase calls. Reuse clips and merge contiguous speech. Default ambiguous dialogue to narrator. Audition candidate tags before wider rollout.
