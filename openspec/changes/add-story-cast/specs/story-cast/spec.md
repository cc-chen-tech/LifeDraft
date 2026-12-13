## ADDED Requirements
### Requirement: Story voices
The reader SHALL support optional per-story casting with manual selection, preview and reset.
#### Scenario: Return to a speaker
- **WHEN** a known character speaks on another day
- **THEN** reuse the voice for that life stage unless overridden
#### Scenario: Speculative story
- **WHEN** a predicted event is rendered
- **THEN** new cast members do not appear in the saved cast
### Requirement: Mixed narration
Dialogue SHALL retain original text and paragraph order.
#### Scenario: Uncertain dialogue
- **WHEN** the speaker is unresolved
- **THEN** the narrator reads the line
#### Scenario: Recasting
- **WHEN** the listener changes one character
- **THEN** affected audio is rebuilt and unrelated clips remain reusable
