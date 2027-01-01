import { resolveNarrativeLoadingCopy } from "@/components/narrative-loading/narrativeLoading";
import { rejectedChoiceSource, originalMenuStillOpen } from "@/hooks/game/dailyChoiceRejection";
import { storySourceDigest } from "@/lib/storySource";
import type { GameEvent, DailyTimeline } from "@/lib/types";

test("only a proven failed choice offers to return to options", () => {
  const choice = { context: "gameplay", operation: "choice", transport: "failed" } as const;
  expect(resolveNarrativeLoadingCopy(choice).actionLabel).toBe("重试");
  const rejected = { ...choice, phase: "choice_not_committed" };
  expect(resolveNarrativeLoadingCopy(rejected).actionLabel).toBe("返回选项");
  expect(resolveNarrativeLoadingCopy({ ...rejected, operation: "event" }).actionLabel).toBe("重试");
  expect(resolveNarrativeLoadingCopy({ ...rejected, transport: "polling" }).actionLabel).toBe("重新连接");
});

const event: GameEvent = {
  story: "书店贷款获批。", story_date: "2026-12-31", event_id: "bookstore", revision: 1,
  options: [{ text: "先等一天" }, { text: "邀请邻居", likely_choice: true }],
};
const source = storySourceDigest(event);
const rollback = {
  error: "stale_event_prefetch", code: "DAILY_CHOICE_NOT_COMMITTED",
  source_digest: source, option_index: 1, retryable: false,
};
const timeline: DailyTimeline = {
  version: 2, start_date: "2026-12-31", current_date: "2026-12-31", day_index: 0, day_number: 1,
  completed_days: 0, week_number: 1, weekday: 4, total_days: 365,
};
const player = { timeline, day_history: [] };

test("network errors and mismatched prefetch rejections cannot reopen a menu", () => {
  expect(rejectedChoiceSource(rollback, event, 1)).toBe(source);
  for (const error of [
    new Error("stale_event_prefetch"), Object.assign(new Error(), rollback),
    { error: "stale_event_prefetch" }, { ...rollback, source_digest: "other" },
    { ...rollback, option_index: 0 }, { ...rollback, retryable: true },
  ]) expect(rejectedChoiceSource(error, event, 1)).toBeUndefined();
});

test("a fresh read has to match every original option and an unsettled day", () => {
  expect(originalMenuStillOpen(event, player, 0, source)).toBe(true);
  for (const changed of [
    { ...event, revision: 2 }, { ...event, story: "贷款尚未获批。" },
    { ...event, options: [...event.options].reverse() },
    { ...event, options: [event.options[0], { text: "邀请邻居" }] },
    { ...event, save_branch: "another" },
  ]) expect(originalMenuStillOpen(changed, player, 0, source)).toBe(false);
  expect(originalMenuStillOpen(event, { ...player, save_branch: "another" }, 0, source)).toBe(false);
  expect(originalMenuStillOpen(event, { ...player, timeline: { ...timeline, day_index: 1 } }, 0, source)).toBe(false);
  expect(originalMenuStillOpen(event, { ...player, day_history: [{
    day_index: 0, story_date: timeline.current_date, event_id: "bookstore", revision: 1,
    choice: "先等一天", options: event.options, event_description: event.story,
  }] }, 0, source)).toBe(false);
});
