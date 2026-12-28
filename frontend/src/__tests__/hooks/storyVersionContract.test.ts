import { handleEventComplete } from "@/hooks/game/eventUtils";
import { useEventStore } from "@/stores/useEventStore";
import { useGameStore } from "@/stores/useGameStore";
import type { EventOption } from "@/lib/types";

const old = "于谦抬头看了看远处的城楼，决定翻开那本卷宗。";
const next = "于谦下马，走到桥头，等待船夫靠岸。";
const options = [{ text: "等候船夫" }, { text: "徒步过桥" }, { text: "请人带路" }];
const version = { event_id: "source", revision: 2, story_date: "1421-04-11" };

function complete(story: string, retry = false, active = true) {
  const store = useGameStore.getState();
  const ui = { options: [] as EventOption[], phase: "", transport: "" };
  const accepted = handleEventComplete({ ...version, event_description: story, options }, {
    setStoryText: store.setStoryText,
    appendStoryText: store.appendStoryText,
    setCurrentEvent: store.setCurrentEvent,
    setOptions: value => { ui.options = value; },
    setPhase: value => { ui.phase = value; },
    setTransport: value => { ui.transport = value; },
    setGameOver: store.setGameOver,
    setProcessing: () => {},
    setConnectionStatus: () => {},
    setRoundSummary: () => {},
    generatingRef: { current: true },
    hadRetryRef: { current: retry },
    isCurrentRun: () => active,
  });
  return { accepted, ...ui };
}

beforeEach(() => useGameStore.getState().clearCurrentEvent());
afterEach(() => useGameStore.getState().clearCurrentEvent());

describe("story revision delivery with both live stores", () => {
  it.each([
    [old.repeat(6), next, false],
    [old.repeat(6), next, true],
    [old.repeat(6), next.repeat(5), true],
    [old, "船".repeat(old.length), false],
    ["于谦", "Mara turned the key.", false],
    [old, "", false],
  ] as const)("never promotes a different completion %s / %s (retry %s)", (stream, story, retry) => {
    useGameStore.getState().setStoryText(stream);
    const result = complete(story, retry);
    expect(result).toMatchObject({ accepted: false, phase: "error", transport: "failed", options: [] });
    for (const state of [useGameStore.getState(), useEventStore.getState()]) {
      expect(state.storyText).toBe(stream);
      expect(state.currentEvent).toBeNull();
    }
  });

  it.each(["", next, next.slice(0, 5)])("completes an exact preview %s", stream => {
    useGameStore.getState().setStoryText(stream);
    expect(complete(next)).toMatchObject({ accepted: true, phase: "options", options });
    for (const state of [useGameStore.getState(), useEventStore.getState()]) {
      expect(state.storyText).toBe(next);
      expect(state.currentEvent).toEqual({ ...version, story: next, options });
    }
  });

  it("does not roll back a newer revision with identical prose", () => {
    const newer = { ...version, revision: 3, story: next, options: [{ text: "返回" }] };
    useGameStore.getState().setCurrentEvent(newer);
    expect(complete(next).accepted).toBe(false);
    expect(useGameStore.getState().currentEvent).toEqual(newer);
    expect(useEventStore.getState().currentEvent).toEqual(newer);
  });

  it("ignores stale callbacks even when both stories are identical", () => {
    useGameStore.getState().setStoryText(next);
    expect(complete(next, false, false)).toEqual({ accepted: false, phase: "", transport: "", options: [] });
  });

  it("restores a whole saved event, never its options on top of another story", () => {
    const restored = { ...version, story: next, options };
    useGameStore.getState().setStoryText(old);
    useGameStore.getState().setCurrentEvent(restored);
    for (const state of [useGameStore.getState(), useEventStore.getState()]) {
      expect(state.storyText).toBe(next);
      expect(state.currentEvent).toEqual(restored);
    }
  });
});
