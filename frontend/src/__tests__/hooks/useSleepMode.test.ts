import { act, renderHook } from "@testing-library/react";
import { useSleepMode } from "@/hooks/game/useSleepMode";
import { openMembership } from "@/lib/membership";
import type { GameEvent } from "@/lib/types";

function chapter(day: number, recommended = [day % 3]): GameEvent {
  return {
    event_id: "day-" + day, revision: 1, story: "渡口的第" + day + "天。",
    options: ["出发", "挂灯", "喝茶"].map((text, i) => ({ text, likely_choice: recommended.includes(i) })),
  };
}

function start() {
  const onChoice = jest.fn();
  const base = { gameId: 42, dayIndex: 7, event: chapter(7), phase: "options" as const,
    branch: undefined, blocked: false, onChoice };
  const hook = renderHook((args: Parameters<typeof useSleepMode>[0]) => useSleepMode(args), { initialProps: base });
  act(() => hook.result.current.onChange(10));
  return { ...hook, base, onChoice };
}

it.each([3, 5, 10] as const)("listens to %i days including today, consuming only intervening recommendations", days => {
  const { result, rerender, base, onChoice } = start();
  act(() => result.current.onChange(days));
  for (let day = 7; day < 7 + days - 1; day++) {
    expect(result.current.days).toBe(days);
    act(() => { expect(result.current.advance()).toBe(true); });
    rerender({ ...base, dayIndex: day, phase: "choosing" });
    rerender({ ...base, dayIndex: day + 1, phase: "loading", event: null });
    rerender({ ...base, dayIndex: day + 1, event: chapter(day + 1) });
  }
  expect(result.current.days).toBe(days);
  act(() => { expect(result.current.advance()).toBe(false); });
  expect(result.current.days).toBeNull();
  expect(onChoice.mock.calls.flat()).toEqual([1, 2, 0, 1, 2, 0, 1, 2, 0].slice(0, days - 1));
});

it("does not spend a new pass on a sleep run interrupted by the membership prompt", () => {
  const { result, rerender, base, onChoice } = start();
  act(() => { expect(result.current.advance()).toBe(true); });
  rerender({ ...base, phase: "choosing" });
  act(() => { openMembership(); });
  rerender(base);
  // After redeeming the reader chooses manually. The earlier run is over.
  rerender({ ...base, phase: "choosing" });
  rerender({ ...base, dayIndex: 8, event: chapter(8) });
  expect(result.current.days).toBeNull();
  act(() => { expect(result.current.advance()).toBe(false); });
  expect(onChoice).toHaveBeenCalledTimes(1);
});

it.each([[], [0, 1]])("never guesses when recommendation flags are ambiguous: %j", (...indexes) => {
  const { result, rerender, base, onChoice } = start();
  rerender({ ...base, event: chapter(7, indexes) });
  act(() => result.current.onChange(3));
  act(() => { expect(result.current.advance()).toBe(false); });
  expect(onChoice).not.toHaveBeenCalled();
  expect(result.current.days).toBeNull();
});

it.each([
  { branch: "new" }, { gameId: 9 }, { dayIndex: 8 }, { blocked: true },
  { event: { ...chapter(7), revision: 2 } }, { event: chapter(7, [2]) },
  { phase: "error" as const }, { phase: "ending" as const },
])("never resumes a cancelled plan after leaving its source %j", change => {
  const { result, rerender, base, onChoice } = start();
  rerender({ ...base, ...change });
  rerender(base);
  act(() => { expect(result.current.advance()).toBe(false); });
  expect(onChoice).not.toHaveBeenCalled();
});
