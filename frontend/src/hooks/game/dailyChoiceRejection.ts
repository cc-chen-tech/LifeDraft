import { storySourceDigest } from "@/lib/storySource";
import type { GameEvent, PlayerState } from "@/lib/types";
import { isCompleteClientEvent } from "./dailyGenerationCommand";

/** Only the explicit rollback frame is conclusive. A lost response can hide a commit. */
export function rejectedChoiceSource(
  failure: unknown, event: GameEvent | null, optionIndex: number,
): string | undefined {
  if (!event?.story_date || !isCompleteClientEvent(event) || !event.options[optionIndex]) return;
  if (!failure || typeof failure !== "object" || failure instanceof Error) return;
  const data = failure as Record<string, unknown>;
  if (
    data.code !== "DAILY_CHOICE_NOT_COMMITTED" || data.error !== "stale_event_prefetch" ||
    data.retryable !== false || data.option_index !== optionIndex
  ) return;
  const digest = storySourceDigest(event);
  return data.source_digest === digest ? digest : undefined;
}

export function originalMenuStillOpen(
  event: GameEvent | null,
  state: Pick<PlayerState, "timeline" | "day_history" | "save_branch"> | null,
  dayIndex: number,
  digest: string,
): boolean {
  const timeline = state?.timeline;
  return !!event && !!state && timeline?.version === 2 && !timeline.game_over &&
    timeline.day_index === dayIndex && timeline.current_date === event.story_date &&
    state.save_branch === event.save_branch && isCompleteClientEvent(event) &&
    Array.isArray(state.day_history) &&
    state.day_history.every(day => day.day_index < dayIndex && day.event_id !== event.event_id) &&
    storySourceDigest(event) === digest;
}
