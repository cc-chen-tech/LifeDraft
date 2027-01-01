import { act, renderHook } from "@testing-library/react";
import { useRef, useState } from "react";
import { historyReadingContext, useHistoryViewer } from "@/hooks/game/useHistoryViewer";
import type { EventOption } from "@/lib/types";
import type { Phase } from "@/hooks/game/usePhaseManager";

function open(state: Record<string, unknown>, requests: number[] = []) {
  return renderHook((current: Record<string, unknown>) => {
    const [options, setOptions] = useState<EventOption[]>([]);
    const [phase, setPhase] = useState<Phase>("options");
    const viewer = useHistoryViewer({
      fetchHistorySceneImage: async (week, round) => { requests.push(week, round); },
      playerState: current, gameId: 8, storyText: "现在", phaseRef: useRef(phase),
      generatingRef: useRef(false), setPhase, setOptions,
      currentEvent: { story: "现在", options: [{ text: "出门" }] },
    });
    return { ...viewer, options };
  }, { initialProps: state });
}

const body = { event_description: "城门刚闭。", story_continuation: "天色渐明。" };

it.each([
  [2, 1], ["2", "1"], ["02.0", " 01 "], ["2", 1], [2, "1.0"],
])("uses the weekly save with week %p and round %p even with an empty daily list", async (week, round) => {
  const raw = { ...body, week, round };
  const { result } = open({
    timeline_version: null, timeline: null, day_history: [], round_history: [raw],
  });
  expect(result.current.historyChapterCount).toBe(1);
  await act(async () => { await result.current.handleSelectHistoryRound(0); });
  const history = result.current.currentHistoryRound!;
  expect(history).toMatchObject({ week: 2, round: 1 });
  expect(result.current.displayText).toContain(body.story_continuation);
  expect(historyReadingContext(8, history, result.current.displayText)).toMatchObject({
    week: 2, round_number: 1, day_index: 7, attempt_id: "history-2-1",
  });
  expect(raw).toEqual({ ...body, week, round });
  act(() => result.current.handleBackToCurrent());
  expect(result.current.displayText).toBe("现在");
  expect(result.current.options).toEqual([{ text: "出门" }]);
});

it.each([
  { timeline: { version: 2, day_index: 0 }, day_history: [] },
  { timeline_version: 2, day_history: [] },
  { timeline: { version: 2, day_index: 0 } },
  { timeline_version: 2 },
])("does not resurrect old rounds on an empty calendar %p", (calendar) => {
  const { result } = open({ ...calendar, round_history: [{ week: 0, round: 0, ...body }] });
  expect(result.current.roundHistory).toEqual([]);
});

it.each([
  [null, null], [null, 1], [2, null], ["", "  "], [false, true],
  [2.5, 1], ["2.5", "1"], [2, "1.2"], ["0x02", "1"], ["2e0", "1"],
])("cannot coerce migrated coordinates %p and %p into an unrelated scene", (week, round) => {
  const { result } = open({
    timeline: { version: 2, day_index: 17 },
    day_history: [{
      event_description: "往事", day_index: 16, story_date: "1421-01-17",
      legacy_week: week, legacy_round: round,
    }],
    round_history: [{ week: 0, round: 0, ...body }],
  });
  expect(result.current.roundHistory).toMatchObject([
    { week: 2, round: 16, day_index: 16, event_description: "往事" },
  ]);
});

it.each([[2, 1], ["02.0", " 01 "], ["2", "1"]])("preserves the migrated slot %p/%p", (week, round) => {
  const { result } = open({
    day_history: [{ day_index: 16, story_date: "1421-01-17", legacy_week: week, legacy_round: round }],
  });
  const history = result.current.roundHistory[0];
  expect(historyReadingContext(8, history, "往事")).toMatchObject({
    week: 2, round_number: 1, day_index: 16, attempt_id: "history-16",
  });
});

it.each([
  { round_history: [{ week: null, round: 1, ...body }], day_history: [] },
  { round_history: [{ ...body }], day_history: [] },
  { round_history: [{ week: 2.5, round: 1, ...body }], day_history: [] },
  { round_history: [{ week: "", round: "", ...body }], day_history: [] },
  { round_history: [{ week: "1", round: true, ...body }], day_history: [] },
  { day_history: [{ day_index: null, ...body }] },
  { day_history: [{ day_index: -1, ...body }] },
  { day_history: [{ day_index: 2.5, ...body }] },
])("keeps text accessible without claiming an unverified media position %p", async (state) => {
  const requests: number[] = [];
  const { result } = open(state, requests);
  expect(result.current.historyChapterCount).toBe(1);
  expect(result.current.roundHistory[0]).toMatchObject({ unlocated: true, scene_image: null });
  await act(async () => { await result.current.handleSelectHistoryRound(0); });
  expect(requests).toEqual([]);
  expect(result.current.isViewingHistory).toBe(true);
  expect(result.current.currentHistoryRound).toBeNull();
  expect(result.current.displayText).toContain(body.event_description);
  expect(result.current.displayText).toContain(body.story_continuation);
  act(() => result.current.handleBackToCurrent());
  expect(result.current.options).toEqual([{ text: "出门" }]);
});

const old = { ...body, week: 2, round: 1, choice: "等待", event_id: "gate", revision: 3 };

it.each([
  ["new branch", { ...old }, "new"],
  ["same slot rewrite", { ...old, event_description: "换了城门。" }, "first"],
  ["different continuation", { ...old, story_continuation: "雨停了。" }, "first"],
  ["different choice", { ...old, choice: "走开" }, "first"],
  ["different revision", { ...old, revision: 4 }, "first"],
  ["different slot", { ...old, round: 2 }, "first"],
  ["history removed", null, "first"],
] as const)("detaches selected history on %s", async (_, next, branch) => {
  const requests: number[] = [];
  const initial = { save_branch: "first", round_history: [old], day_history: [] };
  const { result, rerender } = open(initial, requests);
  await act(async () => { await result.current.handleSelectHistoryRound(0); });
  expect(result.current.displayText).toContain(body.event_description);
  rerender({ ...initial, save_branch: branch, round_history: next ? [next] : [] });
  expect(result.current.historyRoundIndex).toBeNull();
  expect(result.current.displayText).toBe("现在");
  expect(result.current.currentHistoryRound).toBeNull();
  expect(result.current.options).toEqual([{ text: "出门" }]);
  rerender(initial);
  expect(result.current.isViewingHistory).toBe(false);
  expect(requests).toEqual([2, 1]);
});

it("keeps reading when a later round or a background summary arrives", async () => {
  const { result, rerender } = open({ round_history: [old] });
  await act(async () => { await result.current.handleSelectHistoryRound(0); });
  rerender({ round_history: [{ ...old, summary: "已到城门" }, { ...old, round: 2 }] });
  expect(result.current.historyRoundIndex).toBe(0);
  expect(result.current.displayText).toContain(body.story_continuation);
  expect(result.current.hasNextHistoryRound).toBe(true);
});

it.each([
  { round_history: [{ week: 0, round: 0, summary: "归来" }], day_history: [] },
  { day_history: [{ day_index: 4, story_date: "1421-01-05", summary: "归来" }] },
])("reads the actual summary without requesting media for %p", async state => {
  const requests: number[] = [];
  const { result } = open(state, requests);
  await act(async () => { await result.current.handleSelectHistoryRound(0); });
  expect(result.current.displayText).toBe("归来");
  expect(result.current.currentHistoryRound).toBeNull();
  expect(requests).toEqual([]);
});
