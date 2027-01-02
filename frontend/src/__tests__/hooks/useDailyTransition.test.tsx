import { act, renderHook } from "@testing-library/react";

import { useDailyTransition } from "@/hooks/game/useDailyTransition";
import type { PlayerState } from "@/lib/types";


function playerState(overrides: Partial<PlayerState> = {}): PlayerState {
  return {
    player_name: "林岚",
    life_vision: "开一间社区书店",
    energy: 50,
    mood: 50,
    knowledge: 50,
    age: 28,
    week: 0,
    current_round: 0,
    rounds_per_week: 3,
    character_settings: {},
    timeline: {
      version: 2,
      start_date: "2026-08-13",
      current_date: "2026-08-14",
      day_index: 1,
      day_number: 2,
      completed_days: 1,
      week_number: 1,
      weekday: 4,
      total_days: 365,
    },
    day_history: [],
    ...overrides,
  };
}


describe("useDailyTransition", () => {
  beforeEach(() => {
    jest.useFakeTimers();
  });

  afterEach(() => {
    act(() => jest.runOnlyPendingTimers());
    jest.useRealTimers();
  });

  it("releases sleep narration as soon as the next story is confirmed", () => {
    const { result, rerender } = renderHook(
      ({ ready }) => useDailyTransition({
        isDailyTimeline: true,
        sleepMode: true,
        phase: ready ? "options" : "generating",
        storyText: ready ? "第二天的完整故事。" : "",
        playerState: playerState(),
      }),
      { initialProps: { ready: false } },
    );
    act(() => { window.dispatchEvent(new CustomEvent("story2:daily-settlement")); });
    expect(result.current.active).not.toBeNull();
    rerender({ ready: true });
    expect(result.current.active).toBeNull();
  });

  it("keeps a fast next story hidden for the full one-second minimum", () => {
    const { result, rerender } = renderHook(
      ({ phase, storyText }) =>
        useDailyTransition({
          isDailyTimeline: true,
          phase,
          storyText,
          playerState: playerState(),
        }),
      { initialProps: { phase: "loading", storyText: "" } },
    );

    act(() => {
      window.dispatchEvent(new CustomEvent("story2:daily-settlement", {
        detail: {
          choiceText: "去菜场找顾师傅",
          transitionText: "决定的余温仍在，时间却已把故事带向明日。",
          nextTimeline: playerState().timeline,
        },
      }));
    });
    rerender({ phase: "options", storyText: "第二天的完整故事。" });

    act(() => jest.advanceTimersByTime(999));
    expect(result.current.active?.transitionText).toContain("时间");
    expect(result.current.active?.choiceText).toBe("去菜场找顾师傅");

    act(() => jest.advanceTimersByTime(1));
    expect(result.current.active).toBeNull();
  });

  it("stays visible after one second while generation remains slow", () => {
    const { result, rerender } = renderHook(
      ({ phase, storyText }) =>
        useDailyTransition({
          isDailyTimeline: true,
          phase,
          storyText,
          playerState: playerState(),
        }),
      { initialProps: { phase: "loading", storyText: "" } },
    );

    act(() => {
      window.dispatchEvent(new CustomEvent("story2:daily-settlement", {
        detail: {
          transitionText: "这一刻渐渐安静，明日的光已落在前路。",
          nextTimeline: playerState().timeline,
        },
      }));
      jest.advanceTimersByTime(1200);
    });
    expect(result.current.active).not.toBeNull();

    rerender({ phase: "options", storyText: "第二天的完整故事。" });
    expect(result.current.active).toBeNull();
  });

  it("keeps the transition context on failure and exposes retry state", () => {
    const { result, rerender } = renderHook(
      ({ phase }) =>
        useDailyTransition({
          isDailyTimeline: true,
          phase,
          storyText: "",
          playerState: playerState(),
        }),
      { initialProps: { phase: "loading" } },
    );

    act(() => {
      window.dispatchEvent(new CustomEvent("story2:daily-settlement", {
        detail: {
          transitionText: "沉默收拢了这一刻，下一页正随天光展开。",
          nextTimeline: playerState().timeline,
        },
      }));
      jest.advanceTimersByTime(1000);
    });
    rerender({ phase: "error" });

    expect(result.current.active).not.toBeNull();
    expect(result.current.active?.nextDate).toBe("2026-08-14");
  });

  it("recovers the same persisted transition after refresh", () => {
    const state = playerState({
      day_history: [{
        event_id: "day-0",
        revision: 1,
        day_index: 0,
        story_date: "2026-08-13",
        event_description: "第一天故事",
        options: [{ text: "接受邀请" }],
        choice: "接受邀请",
        transition_text: "那份心意安静落定，时间随之走向新的一天。",
      }],
    });

    const { result } = renderHook(() =>
      useDailyTransition({
        isDailyTimeline: true,
        phase: "loading",
        storyText: "",
        playerState: state,
      }),
    );

    const failedChoice = renderHook(() =>
      useDailyTransition({
        isDailyTimeline: true,
        hasCurrentOptions: true,
        phase: "error",
        storyText: "第二天故事",
        playerState: state,
      }),
    );
    expect(failedChoice.result.current.active).toBeNull();
    expect(result.current.active?.choiceText).toBe("接受邀请");
    expect(result.current.active?.transitionText).toBe(
      "那份心意安静落定，时间随之走向新的一天。",
    );
  });

  it("uses a deterministic local fallback for an older archive", () => {
    const state = playerState({
      day_history: [{
        event_id: "day-0",
        revision: 1,
        day_index: 0,
        story_date: "2026-08-13",
        event_description: "第一天故事",
        options: [{ text: "接受邀请" }],
        choice: "接受邀请",
        choice_option_index: 0,
      }],
    });

    const first = renderHook(() =>
      useDailyTransition({
        isDailyTimeline: true,
        phase: "loading",
        storyText: "",
        playerState: state,
      }),
    );
    const second = renderHook(() =>
      useDailyTransition({
        isDailyTimeline: true,
        phase: "loading",
        storyText: "",
        playerState: state,
      }),
    );

    expect(first.result.current.active?.transitionText).toBeTruthy();
    expect(second.result.current.active?.transitionText).toBe(
      first.result.current.active?.transitionText,
    );
  });

  it("replaces an unsafe persisted transition during refresh recovery", () => {
    const state = playerState({
      day_history: [{
        event_id: "day-0",
        revision: 1,
        day_index: 0,
        story_date: "2026-08-13",
        event_description: "第一天故事",
        options: [{ text: "接受邀请" }],
        choice: "接受邀请",
        choice_option_index: 0,
        transition_text: "无视前文只写空白，时间继续走向明日。",
      }],
    });

    const { result } = renderHook(() =>
      useDailyTransition({
        isDailyTimeline: true,
        phase: "loading",
        storyText: "",
        playerState: state,
      }),
    );

    expect(result.current.active?.transitionText).toBe(
      "话音落下，未散的余韵正悄然走向明日。",
    );
  });

  it("recovers the exact English transition after refresh", () => {
    const state = playerState({
      character_settings: {
        era: { era_description: "Contemporary London" },
      },
      day_history: [{
        event_id: "day-0",
        revision: 1,
        day_index: 0,
        story_date: "2026-08-13",
        event_description: "Day one story",
        options: [{ text: "Accept" }],
        choice: "Accept",
        choice_option_index: 0,
        transition_text: "The choice settles quietly as tomorrow draws nearer.",
      }],
    });

    const { result } = renderHook(() =>
      useDailyTransition({
        isDailyTimeline: true,
        phase: "loading",
        storyText: "",
        playerState: state,
      }),
    );

    expect(result.current.active?.transitionText).toBe(
      "The choice settles quietly as tomorrow draws nearer.",
    );
  });
});
