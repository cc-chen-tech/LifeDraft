import { matchesChoiceReceiptSource } from "@/lib/storySource";

interface WeeklyTarget {
  eventId?: string;
  revision?: number;
  sourceDigest?: string;
  sourceStory?: string;
  saveBranch?: string;
  choiceText: string;
  operation: { kind: "normal"; optionIndex: number } | { kind: "custom" };
}

type SavedRecord = Record<string, unknown>;

// A matching phrase in an older round is not evidence of the last submission.
export function checkWeeklyReceipt(
  target: WeeklyTarget,
  current: { event_id?: string; revision?: number } | null,
  last: SavedRecord | undefined,
  resume: SavedRecord | null,
): "complete" | "pending" | "failed" | "conflict" {
  if (current) {
    return current.event_id === target.eventId && current.revision === target.revision
      ? "pending"
      : "failed";
  }
  const visible = resume?.phase === "result" || resume?.phase === "summary" || resume?.phase === "ending";
  if (!last) return visible ? "failed" : "pending";
  if (last.choice !== target.choiceText) return "failed";
  if (!matchesChoiceReceiptSource(target, last, "weekly")) return "conflict";

  // Old saves without versioned events can only be matched to their last round.
  if (target.eventId == null && target.revision == null && last.event_id == null && last.revision == null) {
    return visible || last.story_continuation ? "complete" : "pending";
  }

  const result = last.choice_result;
  if (
    !target.eventId || !target.revision ||
    last.event_id !== target.eventId || last.revision !== target.revision ||
    Boolean(last.is_custom) !== (target.operation.kind === "custom") ||
    last.choice_option_index !== (target.operation.kind === "normal" ? target.operation.optionIndex : null) ||
    !result || typeof result !== "object" ||
    (result as SavedRecord).summary !== last.summary ||
    (result as SavedRecord).story_continuation !== last.story_continuation ||
    typeof last.event_description !== "string" || typeof last.story_continuation !== "string"
  ) return "failed";
  if (!visible) return "pending";

  const story = [last.event_description, last.story_continuation].filter(Boolean).join("\n\n");
  return typeof last.week === "number" && last.week === resume.completed_week &&
    typeof last.round === "number" && last.round === resume.completed_round &&
    story === resume.story_text ? "complete" : "failed";
}
