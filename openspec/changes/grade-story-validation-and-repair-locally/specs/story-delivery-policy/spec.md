## ADDED Requirements

### Requirement: Delivery depends on evidence and severity

The system SHALL keep empty output, incomplete output, hard length limits, explicit instructions, definite setting conflicts, ambiguous vocabulary and editorial preferences distinct across all validation stages.

#### Scenario: A complete story contains unfamiliar vocabulary
- **WHEN** no explicit violation can be shown beyond a lexical match
- **THEN** the draft SHALL remain eligible for direct delivery without an extra call, score reduction, retry or fallback caused by the match
- **AND** diagnostics SHALL record a bounded advisory without raw prose

#### Scenario: Literary judgment is subjective
- **WHEN** a reviewer evaluates style, pacing or other editorial preferences
- **THEN** the semantic evaluation MAY report suggestions but SHALL NOT overrule an otherwise playable story on those grounds alone

#### Scenario: The provider returned an incomplete or oversized candidate
- **WHEN** the candidate is empty, truncated or exceeds the product ceiling
- **THEN** the system SHALL require recovery for missing content and condense excess prose before delivery
- **AND** only a complete candidate within its ceiling may be persisted or disclosed as final

### Requirement: Repair the smallest confirmed error first

The system SHALL prefer a targeted edit for a localized violation and SHALL preserve valid text outside the edit.

#### Scenario: A sentence contains a clear anachronism or interface instruction
- **WHEN** evidence identifies a safely editable passage
- **THEN** the service SHALL try a local correction before a full rewrite
- **AND** it SHALL validate the composed story under the original call and time budgets before delivering, generating choices or persisting it

#### Scenario: A proposed correction fails
- **WHEN** the replacement is incomplete, invalid, changes protected text or exceeds the available budget
- **THEN** the service SHALL withhold the invalid edit and follow the bounded recovery or explicit failure path

### Requirement: Evaluate delivery outcomes per operation

The system SHALL report first-draft delivery, fallback, rework, elapsed time and provider usage in a way that includes unsuccessful work.

#### Scenario: Comparing the same adjudicated drafts
- **WHEN** an independently labelled acceptable draft is blocked or rewritten
- **THEN** the evaluation SHALL account for false rejection and unnecessary rewriting using explicit denominators

#### Scenario: Token usage or rates are unavailable
- **WHEN** a delivery has incomplete usage or no trustworthy rate
- **THEN** the evaluator SHALL report the available units and missing coverage and SHALL NOT invent a cost or treat missing data as zero
