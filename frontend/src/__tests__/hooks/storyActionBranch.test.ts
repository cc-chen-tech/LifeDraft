import { createServer } from "node:http";
import { createElement } from "react";
import PlayPage from "@/app/play/page";
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { startLoopback } from "@/__tests__/helpers/loopback";
import { beginGameplayRun } from "@/hooks/game/gameplayRun";
import { handleFallbackChoice } from "@/hooks/game/choiceUtils";
import { prepareGameSnapshot } from "@/stores/useSessionStore";
import type { GameEvent, GameStateResponse } from "@/lib/types";
import { useChoiceHandler } from "@/hooks/game/useChoiceHandler";
import type { Phase } from "@/hooks/game/usePhaseManager";
import api from "@/lib/api";
import { storySourceDigest } from "@/lib/storySource";
import { useGameStore, useSessionStore } from "@/stores/useGameStore";

const old = "a".repeat(32);
const restored = "b".repeat(32);
const version = { event_id: "tower", revision: 3 };
const choice = "查看粮道";
const story = "于谦登上城楼。";
const options = [{ text: choice }, { text: "回家" }];
const event = { ...version, story, options };
// Server SHA-256 fixtures, including the original option order and branch.
const weeklyDigest = "182a3cbbdb124f3b8fe0ea9f682d0182bcf0a3fb17fd404e2d0f4817c1bf51c3";
const calls: Array<{
  path: string; branch?: string | string[]; cursor?: string | string[]; digest?: string | string[]; body: string;
}> = [];
const nextTimeline = { version: 2, day_index: 2, current_date: "1449-10-12" };
let mode: "assistant-edit" | "weekly-stale" | "expired-one" | "expired-blank" | "daily-edit-refresh" | "weekly-edit-refresh" | "weekly-ending" | "daily-rewind" | "daily-rewind-pending" | "daily-rewind-ending" | "expired-unavailable" | "daily-complete" | "weekly-complete" | "expired" | "expired-receipt" | "expired-ending" | "expired-invalid" |
  "expired-defaults" | "expired-absent" | "expired-effects" | "expired-incomplete" | "expired-missing" | "expired-options" | "expired-story" | "empty" | "conflict" | "sync";
let savedBranch: string;
let readError: number | undefined;
let settled: { source: GameEvent; menu: unknown; digest?: string } | undefined;
const revised = {
  ...version, event_description: "于谦走下城楼。", revision: 4, options: [options[0], { text: "去驿站" }],
};
let pendingRead: {
  start: () => void; wait: Promise<object | undefined>; empty: boolean; status: number; choiceStream?: string;
} | undefined;
function pauseNextRead(empty = false, status = 200, choiceStream?: string) {
  let release!: (snapshot?: object) => void;
  const wait = new Promise<object | undefined>(resolve => { release = resolve; });
  const started = new Promise<void>(start => { pendingRead = { start, wait, empty, status, choiceStream }; });
  return { started, release };
}
const server = createServer(async (req, res) => {
  const path = req.url?.replace("/api/games/17", "") ?? "";
  if (!req.url?.startsWith("/api/games/17")) {
    return void res.writeHead(200, { "Content-Type": "application/json" })
      .end(JSON.stringify({ images: [], voices: [], settings: {}, scenes: [] }));
  }
  let body = "";
  for await (const chunk of req) body += chunk;
  calls.push({
    path, body, branch: req.headers["x-story-source-branch"], cursor: req.headers["last-event-id"],
    digest: req.headers["x-story-source-sha256"],
  });
  if (pendingRead?.choiceStream !== undefined && (path === "/choice" || path === "/custom-choice")) {
    const read = pendingRead;
    pendingRead = undefined;
    read.start();
    await read.wait;
    return void res.writeHead(200, { "Content-Type": "text/event-stream" }).end(read.choiceStream);
  }
  if ((path === "" || path === "/choice-snapshot") && !readError && pendingRead) {
    const read = pendingRead;
    pendingRead = undefined;
    read.start();
    const snapshot = await read.wait;
    return void res.writeHead(read.status, { "Content-Type": "application/json" }).end(JSON.stringify(snapshot ?? {
      game_id: 17, player_state: { save_branch: old, energy: 91 }, progress: { week: 91 },
      current_event: read.empty ? null : { ...version, event_description: story, options },
    }));
  }
  if (path === "/chat") {
    if (calls.filter(x => x.path === path).length === 1) return void res.writeHead(404).end();
    return void res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({ reply: "回复" }));
  }
  if (mode === "assistant-edit" && path === "/rewrite-stream") {
    const payload = { request_id: JSON.parse(body).request_id, persisted: true, event: revised, new_story: revised.event_description };
    return void res.writeHead(200, { "Content-Type": "text/event-stream" })
      .end("event: complete\ndata: " + JSON.stringify(payload) + "\n\n");
  }
  if (mode === "weekly-stale" && (path === "/choice" || path === "/custom-choice")) {
    return void res.writeHead(200, { "Content-Type": "text/event-stream" })
      .end('event: story\ndata: "他展开舆图。"\n\nevent: error\ndata: {"code":"STALE_EVENT_REVISION","error":"版本变化"}\n\n');
  }
  if (mode === "daily-edit-refresh" || mode === "weekly-edit-refresh") {
    if (req.method !== "GET") return void res.writeHead(path === "/rewrite-stream" ? 404 : 409).end();
    const daily = mode === "daily-edit-refresh";
    const timeline = daily ? nextTimeline : undefined;
    return void res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({
      game_id: 17,
      player_state: { save_branch: savedBranch, player_name: "于谦", character_settings: {}, timeline },
      current_event: {
        ...version, story_date: timeline?.current_date,
        ...(savedBranch === old
          ? { event_description: story, options }
          : { event_description: "于谦走下城楼。", revision: 4, options: [options[0], { text: "去驿站" }] }),
      },
    }));
  }
  if (req.method === "GET") {
    if (readError) {
      const status = readError;
      readError = undefined;
      return void res.writeHead(status).end();
    }
    if (mode === "expired-unavailable") return void res.writeHead(404).end();
    if (mode.startsWith("daily-rewind")) {
      const timeline = mode === "daily-rewind-ending" && savedBranch === old && calls.some(x => x.path === "/choice")
        ? { ...nextTimeline, game_over: true }
        : { ...nextTimeline, day_index: 1, current_date: "1449-10-11", game_over: false };
      return void res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({
        game_id: 17,
        current_event: timeline.game_over || (mode === "daily-rewind-pending" && savedBranch === restored) ? null
          : { ...version, event_description: story, story_date: timeline.current_date, options },
        player_state: { save_branch: savedBranch, player_name: "于谦", character_settings: {}, day_history: [], timeline },
      }));
    }
    if (settled?.source.story_date) {
      return void res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({
        game_id: 17, current_event: null,
        player_state: {
          save_branch: savedBranch, timeline: nextTimeline,
          day_history: [{
            ...version, day_index: 1, story_date: settled.source.story_date,
            event_description: settled.source.story, options: settled.menu,
            choice, choice_option_index: 0, choice_source_digest: settled.digest,
          }],
        },
      }));
    }
    const continuation = "他展开舆图。";
    const result = { story_continuation: continuation, summary: "巡查粮道" };
    const custom = calls[0].path === "/custom-choice";
    const pending = [
      "expired", "expired-incomplete", "expired-options", "expired-story",
      "expired-one", "expired-blank", "expired-absent", "expired-effects", "expired-defaults",
    ].includes(mode);
    const record = {
      ...(settled ? { event_id: settled.source.event_id, revision: settled.source.revision } : version),
      ...result, event_description: settled?.source.story ?? story,
      choice: mode === "expired-invalid" ? "别的选择" : choice,
      options: settled ? settled.menu : options.map(option => ({ ...option, effects: {} })),
      choice_source_digest: settled ? settled.digest : weeklyDigest,
      is_custom: custom, choice_option_index: custom ? null : 0,
      choice_result: result, week: 1, round: 2,
    };
    return void res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({
      current_event: pending ? {
        ...version, event_description: mode === "expired-story" ? "另一段正文。" : story,
        options: mode === "expired-absent" ? undefined
          : mode === "expired-incomplete" ? []
          : mode === "expired-defaults" ? options.map(option => ({ ...option, effects: {}, likely_choice: false }))
          : mode === "expired-effects" ? [options[0], { ...options[1], effects: { energy: -3 } }]
          : mode === "expired-one" ? [options[0]]
          : mode === "expired-blank" ? [options[0], { text: " " }]
          : mode === "expired-options" ? [options[0], { text: "去驿站" }] : options,
      } : null,
      player_state: {
        save_branch: savedBranch,
        ...(mode === "daily-complete" ? { timeline: nextTimeline } : {}),
        round_history: mode === "expired-missing" || pending ? [] : [record],
        resume_view: mode === "expired-missing" || pending ? null : {
          phase: mode === "expired-ending" ? "ending" : "result", completed_week: 1, completed_round: 2, story_text: record.event_description + "\n\n" + continuation,
        },
      },
    }));
  }
  if (mode.startsWith("daily-rewind") || mode === "daily-complete" || mode === "weekly-complete" || mode === "weekly-ending") {
    const result = mode.startsWith("weekly") ? {
      story_continuation: "他展开舆图。", game_over: mode === "weekly-ending",
    } : {
      next_timeline: nextTimeline, game_over: mode === "daily-rewind-ending",
    };
    return void res.writeHead(200, { "Content-Type": "text/event-stream" })
      .end("event: complete\ndata: " + JSON.stringify(result) + "\n\n");
  }
  if (mode === "sync") return void res.writeHead(200, { "Content-Type": "application/json" }).end("{}");
  if (mode === "empty") return void res.writeHead(200, { "Content-Type": "text/event-stream" })
    .end(settled && !settled.source.story_date ? 'event: story\ndata: "尚未确认的片段"\n\n' : "");
  res.writeHead(mode.startsWith("expired") && calls.length === 1 ? 404 : 409).end();
});

let stop: () => Promise<void>;
beforeAll(async () => { stop = await startLoopback(server, { drainOnClose: true }); });
afterAll(async () => { await stop(); });
beforeEach(() => {
  calls.length = 0;
  settled = undefined;
  readError = undefined;
  pendingRead = undefined;
  savedBranch = restored;
  useGameStore.setState({
    gameId: 17, storyText: story, currentEvent: { ...event, save_branch: old },
    playerState: { ...useGameStore.getState().playerState!, save_branch: restored, timeline: undefined },
  });
});

function reader() {
  const store = useGameStore.getState();
  const ui: { phase: Phase; conflict: boolean } = { phase: "options", conflict: false };
  const params: Parameters<typeof useChoiceHandler>[0] = {
    gameId: 17, visibleEvent: store.currentEvent, runTokenRef: { current: 0 }, abortRef: { current: null }, generatingRef: { current: false },
    setPhase: next => { ui.phase = typeof next === "function" ? next(ui.phase) : next; },
    onStoryConflict: () => { ui.conflict = true; },
    setStoryText: store.setStoryText, appendStoryText: store.appendStoryText,
    setCurrentEvent: store.setCurrentEvent, setGameOver: store.setGameOver,
    setConnectionStatus: () => {}, setReconnectAttempt: () => {}, setTransport: () => {},
    setLoadingOperation: () => {}, setLoadingIdentity: () => {}, setSummaryText: () => {},
    setOptions: () => {}, setProcessing: () => {}, setRoundSummary: () => {},
  };
  const { result, rerender } = renderHook((props: typeof params) => useChoiceHandler(props), { initialProps: params });
  return { result, ui, params, rerender };
}

it.each(["normal", "custom", "replay"])("binds %s to the displayed daily save, including option metadata", async kind => {
  mode = "conflict";
  const snapshot = prepareGameSnapshot({
    game_id: 17, player_state: { save_branch: old },
    current_event: {
      ...version, story_date: "1449-10-11", event_description: story,
      options: [
        { text: choice, likely_choice: true, effects: { mood: 2, energy: -1 }, transition_text: "先看看" },
        { text: "回家", transition_text: "" },
      ],
    },
  } as GameStateResponse);
  useGameStore.setState({ currentEvent: snapshot.event });
  const { result } = reader();
  const visible = result.current;
  act(() => useGameStore.setState({ currentEvent: { ...event, story: "已改写。", save_branch: restored } }));
  await act(() => kind === "custom" ? visible.handleCustomChoice(choice) : visible.handleChoice(0, kind === "replay"));
  expect(calls).toHaveLength(1);
  expect(calls[0]).toMatchObject({
    path: kind === "custom" ? "/custom-choice" : "/choice", branch: old,
    cursor: kind === "replay" ? "-1" : undefined,
    digest: "30584a8231dd99d32cfb9781b1fcfa4b029d15d8858ebb3ccb5c2ae69139a6f0",
  });
  expect(JSON.parse(calls[0].body)).toEqual({
    ...version, ...(kind === "custom" ? { custom_text: choice } : { option_index: 0 }),
  });
});

it("keeps a pending request and cursor together when the same event is reloaded", async () => {
  mode = "conflict";
  const { result, params, rerender } = reader();
  await act(() => result.current.handleChoice(0));
  const reloaded = { ...event, save_branch: old };
  act(() => useGameStore.setState({ currentEvent: reloaded }));
  rerender({ ...params, visibleEvent: reloaded });
  await act(() => result.current.handleChoice(0, true));
  expect(calls.map(x => [x.branch, x.digest, x.cursor])).toEqual([
    [old, weeklyDigest, undefined], [old, weeklyDigest, "-1"],
  ]);
  expect(calls[1].body).toBe(calls[0].body);
});

it.each([
  [{ ...event, save_branch: restored }, "a90a4bd7cda6c8f9d78799708135df19602bb2c52492fe80ff0d47fcada3a90d"],
  [{ ...event, save_branch: old, story: "于谦走下城楼。" }, "c3053ec4ec1a5b0d0b2fb97e12e1df9839fc26f7fb07b85355a7158545102de3"],
] as const)("does not replay a pending choice on a different source (%j)", async (newer, digest) => {
  mode = "conflict";
  const { result, params, rerender } = reader();
  await act(() => result.current.handleChoice(0));
  act(() => useGameStore.setState({ currentEvent: newer }));
  rerender({ ...params, visibleEvent: newer });
  await act(() => result.current.handleChoice(0, true));
  expect(calls).toHaveLength(1);
  await act(() => result.current.handleChoice(0, true));
  expect(calls).toHaveLength(1);
  await act(() => result.current.handleChoice(0));
  expect(calls.map(x => [x.branch, x.digest, x.cursor])).toEqual([
    [old, weeklyDigest, undefined], [newer.save_branch, digest, undefined],
  ]);
});

it("ignores a replay from a retired request without interrupting the next run", async () => {
  mode = "conflict";
  const { result, params } = reader();
  await act(() => result.current.handleChoice(0));
  const next = beginGameplayRun(params.runTokenRef, params.abortRef);
  await act(() => result.current.handleChoice(0, true));
  expect(next.isLive()).toBe(true);
  expect(calls).toHaveLength(1);
});

it("drops a late retry callback after switching to another game", async () => {
  mode = "conflict";
  const { result, params, rerender } = reader();
  const first = result.current.handleChoice;
  await act(() => first(0));
  act(() => useGameStore.setState({ gameId: 18 }));
  rerender({ ...params, gameId: 18 });
  const next = beginGameplayRun(params.runTokenRef, params.abortRef);
  await act(() => first(0, true));
  expect(next.isLive()).toBe(true);
  expect(calls).toHaveLength(1);
});

it("a detached callback cannot replay a newer click with the same option index", async () => {
  mode = "conflict";
  const { result, params, rerender } = reader();
  const first = result.current.handleChoice;
  await act(() => first(0));
  const next = { ...event, save_branch: restored };
  act(() => useGameStore.setState({ currentEvent: next }));
  rerender({ ...params, visibleEvent: next });
  await act(() => result.current.handleChoice(0));
  await act(() => first(0, true));
  expect(calls.map(x => [x.branch, x.cursor])).toEqual([[old, undefined], [restored, undefined]]);
});

it.each([false, true])("uses the captured sync fallback source (custom=%s)", async custom => {
  mode = "conflict";
  const { params } = reader();
  const source = { ...version, save_branch: old, sourceDigest: weeklyDigest };
  act(() => useGameStore.setState({ currentEvent: { ...event, revision: 4, save_branch: restored } }));
  await handleFallbackChoice(17, {
    source, sseSucceeded: false, isRetry: false, ...(custom ? { customText: choice } : { optionIndex: 0 }),
  }, { ...params, gameId: 17 }, "choice");
  expect(calls).toHaveLength(1);
  expect(calls[0]).toMatchObject({
    path: custom ? "/custom-choice-sync" : "/choice-sync", branch: old, digest: weeklyDigest,
  });
  expect(JSON.parse(calls[0].body)).toEqual({
    ...version, ...(custom ? { custom_text: choice } : { option_index: 0 }),
  });
});

it("binds direct synchronous choices to their event without sending the story or menu", async () => {
  mode = "sync";
  const source = { ...event, save_branch: old };
  await api.gameplay.makeChoiceSync(17, { ...source, option_index: 1 });
  await api.gameplay.makeCustomChoiceSync(17, { ...source, custom_text: choice });
  expect(calls.map(x => JSON.parse(x.body))).toEqual([
    { ...version, option_index: 1 }, { ...version, custom_text: choice },
  ]);
  expect(calls.map(x => [x.branch, x.digest])).toEqual([[old, weeklyDigest], [old, weeklyDigest]]);
});

it("never adopts a newer page version for an unversioned sync fallback", async () => {
  mode = "conflict";
  const { params } = reader();
  await handleFallbackChoice(17, {
    optionIndex: 0, sseSucceeded: false, isRetry: false,
  }, { ...params, gameId: 17 }, "choice");
  expect(calls).toHaveLength(1);
  expect(JSON.parse(calls[0].body)).toEqual({ option_index: 0 });
  expect(calls[0].digest).toBeUndefined();
});

it.each<[Partial<GameEvent>, string | undefined]>([
  [{ options: options.slice(0, 1) }, "dbb52cedd19ada303f9ebab5a93d43199d8fa16ebddefc2f4c78d8fe4160ca8d"],
  [{ revision: undefined }, undefined], [{ revision: 0 }, undefined], [{ event_id: " " }, undefined],
  [{ story: " " }, undefined], [{ options: [options[0], { text: " " }] }, undefined],
])("only fingerprints readable versioned choices (%j)", async (patch, expected) => {
  mode = "conflict";
  useGameStore.setState({ currentEvent: { ...event, save_branch: old, ...patch } });
  const { result } = reader();
  await act(() => result.current.handleChoice(0));
  expect(calls).toHaveLength(1);
  expect(calls[0].digest).toBe(expected);
});

it("never borrows a new branch for an older rendered choice callback", async () => {
  mode = "conflict";
  useGameStore.setState({ currentEvent: event });
  const { result } = reader();
  const choose = result.current.handleChoice;
  act(() => useGameStore.setState({ currentEvent: { ...event, save_branch: restored } }));
  await act(() => choose(0));
  expect(calls.map(x => [x.path, x.branch])).toEqual([["/choice", "original"]]);
  expect(calls[0].digest).toBe("258c8bfdf59a95932f075913f15ccfa0128bec37c6f41717fcce718066b2119e");
});

it.each([false, true])("binds the visible choice even after player state refresh (custom=%s)", async custom => {
  mode = "conflict";
  const { result, ui } = reader();
  await act(() => custom ? result.current.handleCustomChoice(choice) : result.current.handleChoice(0));
  expect(ui.phase).toBe("error");
  await act(() => result.current.recoverChoiceGeneration());
  expect(calls.map(x => x.path)).toEqual([custom ? "/custom-choice" : "/choice", ""]);
  expect(calls[0].branch).toBe(old);
  expect(ui.phase).toBe("error");
  expect(useGameStore.getState().storyText).toBe(story);
});

it.each([false, true])("restores options on a matching 404 and only submits on a new click (custom=%s)", async custom => {
  mode = "expired";
  savedBranch = old;
  const { result, ui } = reader();
  const choose = () => custom ? result.current.handleCustomChoice(choice) : result.current.handleChoice(0);
  const path = custom ? "/custom-choice" : "/choice";
  await act(choose);
  expect(calls.map(x => x.path)).toEqual([path, ""]);
  expect(ui.phase).toBe("options");
  expect(useGameStore.getState().currentEvent).toMatchObject({ ...event, save_branch: old });
  expect(useGameStore.getState().playerState?.save_branch).toBe(old);
  await act(() => result.current.recoverChoiceGeneration());
  expect(calls).toHaveLength(2);
  await act(choose);
  expect(calls.map(x => x.path)).toEqual([path, "", path]);
  expect(calls.filter(x => x.path).map(x => [x.branch, x.cursor])).toEqual([[old, undefined], [old, undefined]]);
  expect(calls[0].body).toEqual(calls[2].body);
  expect(calls.map(x => x.digest)).toEqual([weeklyDigest, undefined, weeklyDigest]);
});

it.each([401, 403, 404, 409])("stops disconnected choice recovery on GET %s", async status => {
  mode = "empty";
  readError = status;
  const { result, ui } = reader();
  await act(() => result.current.handleChoice(0));
  expect(ui.phase).toBe("error");
  expect(calls.map(x => x.path)).toEqual(["/choice", ""]);
});

it("only reads when retrying a failed snapshot after a 404", async () => {
  mode = "expired-unavailable";
  savedBranch = old;
  const { result, ui } = reader();
  await act(() => result.current.handleChoice(0));
  expect(ui.phase).toBe("error");
  mode = "expired";
  await act(() => result.current.recoverChoiceGeneration());
  expect(calls.map(x => x.path)).toEqual(["/choice", "", ""]);
  expect(ui.phase).toBe("options");
});

it.each(["expired", "expired-receipt", "expired-ending"] as const)(
  "rejects a 404 from a different branch even with a matching event or receipt (%s)", async response => {
    mode = response;
    const { result, ui } = reader();
    await act(() => result.current.handleChoice(0));
    expect(calls.map(x => x.path)).toEqual(["/choice", ""]);
    expect(ui.phase).toBe("error");
    expect(useGameStore.getState().storyText).toBe(story);
    expect(useGameStore.getState().currentEvent?.save_branch).toBe(old);
  },
);

it.each(["expired-invalid", "expired-missing", "expired-options", "expired-story"] as const)(
  "does not resume a mismatched or unproven same-branch 404 (%s)", async response => {
    mode = response;
    savedBranch = old;
    const { result, ui } = reader();
    await act(() => result.current.handleChoice(0));
    expect(calls.map(x => x.path)).toEqual(["/choice", ""]);
    expect(ui.phase).toBe("error");
    expect(useGameStore.getState().storyText).toBe(story);
  },
);

it.each([
  ["expired-receipt", false, "result"],
  ["expired-receipt", true, "result"],
  ["expired-ending", false, "ending"],
  ["expired-ending", true, "ending"],
] as const)("restores a verified weekly receipt on 404 (%s, custom=%s)", async (response, custom, expected) => {
  mode = response;
  savedBranch = old;
  const { result, ui } = reader();
  await act(() => custom ? result.current.handleCustomChoice(choice) : result.current.handleChoice(0));
  expect(calls.map(x => x.path)).toEqual([custom ? "/custom-choice" : "/choice", ""]);
  expect(ui.phase).toBe(expected);
  expect(useGameStore.getState().storyText).toBe(story + "\n\n他展开舆图。");
  expect(useGameStore.getState().currentEvent).toBeNull();
});

describe.each(["expired-receipt", "empty"] as const)("read-only choice receipts after %s", response => {
  describe.each(["daily", "weekly", "custom"])("%s", route => {
    it.each([
      ["body", "recorded", true], ["effects", "recorded", true],
      ["matching", "recorded", false], ["matching", "legacy", false],
      ["body", "legacy", true], ["effects", "legacy", true], ["absent", "legacy", true],
      ["body", "captured", true], ["effects", "captured", true], ["absent", "captured", true],
      ["unselected", "legacy", true], ["unselected", "captured", true],
      ["invalid", "captured", true], ["empty", "captured", true], ["defaults", "legacy", false],
      ["array", "captured", true], ["numeric", "legacy", false],
      ["missing-map", "captured", true], ["missing-map", "legacy", true],
    ] as const)("checks the submitted source against %s with %s digest", async (variant, evidence, conflict) => {
      mode = response;
      savedBranch = old;
      const daily = route === "daily";
      const original = variant === "array" || variant === "numeric"
        ? [options[0], { ...options[1], effects: { relationships: { "0": 1 } } }] : options;
      const displayed = { ...event, options: original, save_branch: old, story_date: daily ? "1449-10-11" : undefined };
      const source = {
        ...displayed,
        story: variant === "body" ? story + "天色转暗。" : story,
        options: variant === "effects" ? [{ ...options[0], effects: { mood: -3 } }, options[1]]
          : variant === "unselected" ? [options[0], { ...options[1], effects: { energy: 1 } }] : original,
      };
      // A matching digest cannot replace the menu that was saved with it.
      const rawMenu = variant === "absent" || (!daily && variant === "body" && evidence === "captured") ? undefined
        : variant === "invalid" ? [options[0], { ...options[1], effects: [] }]
        : variant === "array" ? [options[0], { ...options[1], effects: { relationships: [1] } }]
        : variant === "empty" ? []
        : variant === "defaults" ? options.map(option => ({ ...option, likely_choice: false, effects: {} }))
        : source.options;
      const menu = rawMenu?.map((option, index) =>
        variant === "missing-map" && index === 1 ? option : { effects: {}, ...option });
      const digest = evidence === "legacy" ? undefined : storySourceDigest(evidence === "captured" ? displayed : source);
      settled = { source, menu, digest };
      useSessionStore.setState({
        gameId: 17, playerState: { ...useGameStore.getState().playerState!, save_branch: old },
      });
      useGameStore.getState().setCurrentEvent(displayed);
      const before = useGameStore.getState().playerState;
      const { result, ui } = reader();
      let nextDay = 0;
      const advance = () => { nextDay++; };
      window.addEventListener("story2:generate-next-day", advance);
      try {
        await act(() => route === "custom" ? result.current.handleCustomChoice(choice) : result.current.handleChoice(0));
      } finally {
        window.removeEventListener("story2:generate-next-day", advance);
      }
      expect(calls.map(x => x.path)).toEqual([route === "custom" ? "/custom-choice" : "/choice", ""]);
      expect(calls[0].digest).toBe(storySourceDigest(displayed));
      expect(ui.phase).toBe(conflict ? "error" : daily ? "loading" : "result");
      expect(ui.conflict).toBe(conflict);
      expect(nextDay).toBe(daily && !conflict ? 1 : 0);
      if (conflict) {
        expect(useGameStore.getState().playerState).toBe(before);
        expect(useGameStore.getState().currentEvent).toEqual(displayed);
        expect(useGameStore.getState().storyText).toBe(story);
        await act(() => result.current.handleChoice(0, true));
        expect(calls).toHaveLength(2);
      } else {
        expect(useGameStore.getState().currentEvent).toBeNull();
        expect(useGameStore.getState().storyText).toBe(daily ? "" : story + "\n\n他展开舆图。");
      }
    });
  });
});

it.each(["daily", "weekly", "custom"])("retires a %s click on the server's stale-revision SSE error", async route => {
  mode = "expired-receipt";
  savedBranch = old;
  const daily = route === "daily";
  const displayed = { ...event, save_branch: old, story_date: daily ? "1449-10-11" : undefined };
  readError = 409;
  useGameStore.getState().setCurrentEvent(displayed);
  const { result, ui } = reader();
  const frames = (daily ? "" : 'event: story\ndata: "未提交的片段"\n\n')
    + 'event: error\ndata: {"error":"stale_event_revision","code":"STALE_EVENT_REVISION","status":409}\n\n';
  pauseNextRead(false, 200, frames).release();
  await act(() => route === "custom" ? result.current.handleCustomChoice(choice) : result.current.handleChoice(0));
  expect(ui).toEqual({ phase: "error", conflict: true });
  expect(useGameStore.getState()).toMatchObject({ currentEvent: displayed, storyText: story });
  await act(() => result.current.handleChoice(0, true));
  await act(() => result.current.recoverChoiceGeneration());
  expect(calls.map(x => x.path)).toEqual([route === "custom" ? "/custom-choice" : "/choice"]);
});

it("keeps unversioned weekly recovery without a digest on either side", async () => {
  mode = "expired-receipt";
  savedBranch = old;
  const original = { story, options, save_branch: old };
  settled = { source: original, menu: undefined };
  useSessionStore.setState({ gameId: 17, playerState: { ...useGameStore.getState().playerState!, save_branch: old } });
  useGameStore.getState().setCurrentEvent(original);
  const { result, ui } = reader();
  await act(() => result.current.handleChoice(0));
  expect(calls.map(x => [x.path, x.digest])).toEqual([["/choice", undefined], ["", undefined]]);
  expect(ui).toEqual({ phase: "result", conflict: false });
  expect(useGameStore.getState().storyText).toContain("他展开舆图。");
});

it("recovers a same-branch receipt by GET when the connection closes before frame zero", async () => {
  mode = "empty";
  savedBranch = old;
  const { result, ui } = reader();
  await act(() => result.current.handleChoice(0));
  expect(calls.map(x => x.path)).toEqual(["/choice", ""]);
  expect(ui.phase).toBe("result");
  expect(useGameStore.getState().storyText).toContain("他展开舆图。");
});

it.each(["daily-complete", "weekly-complete"] as const)(
  "keeps a single refresh from adopting a different branch after settlement (%s)", async response => {
    mode = response;
    useGameStore.setState({
      playerState: { ...useGameStore.getState().playerState!, save_branch: old },
    });
    let generated = 0;
    const next = () => { generated += 1; };
    window.addEventListener("story2:generate-next-day", next);
    try {
      const { result, ui } = reader();
      await act(() => result.current.handleChoice(0));
      await waitFor(() => expect(ui.phase === "error" || generated > 0 ||
        useGameStore.getState().playerState?.save_branch === restored).toBe(true));
      expect(calls.filter(x => x.path === "")).toHaveLength(1);
      expect(useGameStore.getState().playerState?.save_branch).toBe(old);
      expect(generated).toBe(0);
      expect(ui.phase).toBe("error");
    } finally {
      window.removeEventListener("story2:generate-next-day", next);
    }
  },
);

it("still advances once after a confirmed same-branch daily refresh", async () => {
  mode = "daily-complete";
  savedBranch = old;
  useGameStore.setState({ playerState: { ...useGameStore.getState().playerState!, save_branch: old } });
  let generated = 0;
  const next = () => { generated += 1; };
  window.addEventListener("story2:generate-next-day", next);
  try {
    const { result } = reader();
    await act(() => result.current.handleChoice(0));
    await waitFor(() => expect(generated).toBe(1));
    expect(calls.map(x => x.path)).toEqual(["/choice", ""]);
    expect(useGameStore.getState().playerState?.timeline).toEqual(nextTimeline);
  } finally {
    window.removeEventListener("story2:generate-next-day", next);
  }
});

describe.each(["complete", "reopen"] as const)("daily chapter length after %s", route => {
  afterEach(() => useSessionStore.getState().resetSession());

  it.each(["remote", "saving", "local write", "other game", "missing", "disabled", "enabled", "late null", "invalid"])(
    "accepts only a current preference read (%s)", async scenario => {
      mode = "daily-complete";
      const reopen = route === "reopen";
      const displayed = { ...event, save_branch: old, story_date: "1449-10-11" };
      const player = {
        ...useGameStore.getState().playerState!, save_branch: old, day_history: [], energy: 80,
        timeline: { ...nextTimeline, current_date: displayed.story_date, day_index: 1 },
      } as GameStateResponse["player_state"];
      useSessionStore.setState({
        gameId: 17, playerState: player,
        dailyChapterLength: scenario === "enabled" ? null : { value: "standard", status: "idle" },
      });
      useGameStore.getState().setCurrentEvent(displayed);
      const { result, ui } = reader();
      if (reopen) {
        const rejection = {
          code: "DAILY_CHOICE_NOT_COMMITTED", error: "stale_event_prefetch", retryable: false,
          source_digest: storySourceDigest(displayed), option_index: 0,
        };
        pauseNextRead(false, 200, "event: error\ndata: " + JSON.stringify(rejection) + "\n\n").release();
        await act(() => result.current.handleChoice(0));
        expect(ui.phase).toBe("error");
      }
      const session = useSessionStore.getState();
      if (scenario === "saving") session.beginDailyChapterLengthChange("listen");
      const read = pauseNextRead();
      await act(async () => {
        const operation = reopen ? result.current.recoverChoiceGeneration() : result.current.handleChoice(0);
        await read.started;
        if (scenario === "local write" || scenario === "late null") session.beginDailyChapterLengthChange("listen")?.finish(true);
        if (scenario === "other game") session.setGameId(18);
        read.release({
          game_id: 17,
          daily_chapter_length: scenario === "missing" ? undefined
            : scenario === "disabled" || scenario === "late null" ? null
              : scenario === "invalid" ? "bad" : scenario === "local write" ? "standard" : "listen",
          player_state: { ...player, energy: 91, timeline: reopen ? player.timeline : nextTimeline },
          current_event: reopen ? { ...displayed, event_description: story } : null,
        });
        await operation;
      });
      if (!reopen) await waitFor(() => expect(ui.conflict || useSessionStore.getState().playerState?.energy === 91).toBe(true));
      expect(calls.map(x => x.path)).toEqual(["/choice", reopen ? "/choice-snapshot" : ""]);
      expect(ui.conflict).toBe(scenario === "other game");
      if (reopen && !ui.conflict) {
        expect(ui.phase).toBe("options");
        expect(useSessionStore.getState().playerState).toBe(player);
      }
      const unavailable = scenario === "other game" || scenario === "disabled";
      expect(useSessionStore.getState().dailyChapterLength).toEqual(unavailable ? null : {
        value: ["remote", "local write", "enabled", "late null"].includes(scenario) ? "listen" : "standard",
        status: scenario === "saving" ? "saving" : "idle",
      });
    },
  );
});

it.each(["daily-rewind-ending", "weekly-ending"] as const)(
  "opens a confirmed ending on the same branch without starting another day (%s)", async response => {
    mode = response;
    savedBranch = old;
    useGameStore.setState({ playerState: { ...useGameStore.getState().playerState!, save_branch: old } });
    const { result, ui } = reader();
    await act(() => result.current.handleChoice(0));
    await waitFor(() => expect(ui.phase).toBe("ending"));
    expect(calls.map(x => x.path)).toEqual(["/choice", ""]);
    expect(useGameStore.getState().isGameOver).toBe(true);
    useGameStore.getState().setGameOver(false);
  },
);

it("does not navigate to a weekly ending when the save rejects the follow-up read", async () => {
  mode = "weekly-ending";
  readError = 409;
  const { result, ui } = reader();
  await act(() => result.current.handleChoice(0));
  await waitFor(() => expect(ui.phase).toBe("error"));
  expect(calls.map(x => x.path)).toEqual(["/choice", ""]);
  expect(useGameStore.getState().isGameOver).toBe(false);
});

it("sends the source on sync choices and edits without putting a branch in the payload", async () => {
  mode = "sync";
  const source = { ...version, save_branch: old };
  await api.gameplay.makeChoiceSync(17, { ...source, option_index: 0 });
  await api.gameplay.makeCustomChoiceSync(17, { ...source, custom_text: choice });
  await api.story.rewrite(17, { ...source, full_story: story, user_instruction: "写得更具体", language: "zh" });
  await api.gameplay.makeChoiceSync(17, { ...version, option_index: 0 });
  expect(calls.map(x => x.branch)).toEqual([old, old, old, "original"]);
  expect(calls.map(x => x.digest)).toEqual([undefined, undefined, undefined, undefined]);
  for (const call of calls) expect(JSON.parse(call.body)).not.toHaveProperty("save_branch");
});

it.each([
  ["daily-rewind", undefined], ["daily-rewind-pending", undefined], ["daily-rewind-ending", undefined],
  ["daily-rewind", 401], ["daily-rewind", 403], ["daily-rewind", 404], ["daily-rewind", 409],
  ["daily-rewind-ending", 409],
] as const)(
  "keeps recovery available after a different branch settles (%s, GET %s)", async (response, status) => {
    mode = response;
    savedBranch = old;
    useGameStore.getState().setGameId(17);
    render(createElement(PlayPage));
    const option = { name: /选择 1：查看粮道/ };
    const button = await screen.findByRole("button", option);
    expect(useGameStore.getState().currentEvent?.save_branch).toBe(old);

    calls.length = 0;
    savedBranch = restored;
    readError = status;
    fireEvent.click(button);
    const reopen = await screen.findByRole("button", { name: "读取已保存的章节" });
    expect(screen.queryByTestId("daily-transition-layer")).toBeNull();
    expect(screen.getByRole("alert")).toHaveTextContent(story);
    expect(useGameStore.getState().playerState?.save_branch).toBe(old);

    expect(useGameStore.getState().playerState?.timeline?.day_index).toBe(1);
    expect(screen.getByRole("link", { name: "查看存档" })).toHaveAttribute("href", "/saves");
    fireEvent.click(reopen);
    if (response === "daily-rewind-pending") {
      await waitFor(() => expect(calls.filter(x => x.path === "")).toHaveLength(2));
      await screen.findByRole("link", { name: "查看存档" });
    } else {
      await screen.findByRole("button", option, { timeout: 2500 });
      expect(useGameStore.getState().currentEvent?.save_branch).toBe(restored);
    }
    expect(calls.filter(x => x.path === "/choice").map(x => x.branch)).toEqual([old]);
    expect(calls.filter(x => x.path === "")).toHaveLength(2);
    expect(calls.some(x => /^\/(?:event|regenerate|choice-sync)/.test(x.path))).toBe(false);
  },
);

it.each(["daily-edit-refresh", "weekly-edit-refresh"] as const)(
  "keeps displayed options and the submitted choice together after a rewrite 404 (%s)", async response => {
    mode = response;
    savedBranch = old;
    useGameStore.getState().setGameId(17);
    render(createElement(PlayPage));
    const oldChoice = { name: /选择 2：回家/ };
    await screen.findByRole("button", oldChoice);
    fireEvent.click(screen.getByRole("button", { name: "打开工具" }));
    fireEvent.click(await screen.findByRole("button", { name: /改写今天|改写当前故事/ }));
    fireEvent.change(await screen.findByRole("textbox", { name: "改写要求" }), {
      target: { value: "写得更具体" },
    });
    savedBranch = restored;
    fireEvent.click(screen.getByRole("button", { name: "改写故事" }));
    await waitFor(() => expect(useGameStore.getState().currentEvent?.save_branch).toBe(restored));
    const close = screen.getByRole("button", { name: "关闭故事调整" });
    await waitFor(() => expect(close).toBeEnabled());
    fireEvent.click(close);
    expect(calls.filter(x => x.path === "/rewrite-stream").map(x => x.branch)).toEqual([old]);
    expect(screen.getByText("于谦走下城楼。")).toBeInTheDocument();
    const second = screen.getByRole("button", { name: /选择 2：/ });
    const label = second.getAttribute("aria-label");
    fireEvent.click(second);
    await waitFor(() => expect(calls.some(x => x.path === "/choice")).toBe(true));
    expect(calls.filter(x => x.path === "/choice").map(x => [
      label, x.branch, JSON.parse(x.body),
    ])).toEqual([["选择 2：去驿站", restored, { event_id: "tower", revision: 4, option_index: 1 }]]);
  },
);

it("keeps a weekly custom draft only while the same choice source is visible", async () => {
  mode = "expired";
  savedBranch = old;
  useGameStore.getState().setGameId(17);
  render(createElement(PlayPage));
  const custom = { name: "写下自己的选择" };
  const input = await screen.findByRole("textbox", custom);
  fireEvent.change(input, { target: { value: "我亲自守城" } });
  await act(() => useGameStore.getState().syncState());
  expect(screen.getByRole("textbox", custom)).toHaveValue("我亲自守城");
  savedBranch = restored;
  await act(() => useGameStore.getState().syncState());
  expect(useGameStore.getState().currentEvent?.save_branch).toBe(restored);
  expect(screen.getByRole("textbox", custom)).toHaveValue("");
  expect(screen.getByRole("button", { name: "提交自定义选择" })).toBeDisabled();
});

it.each(["expired-missing", "expired-incomplete", "expired-absent", "expired"] as const)(
  "rechecks a saved event before replaying a rewrite 404 (%s)", async saved => {
    await openWeekly();
    mode = saved;
    await rewrite();
    await waitFor(() => expect(calls.some(x => x.path === "")).toBe(true));
    if (saved === "expired") {
      await waitFor(() => expect(screen.getByRole("button", { name: "关闭故事调整" })).toBeEnabled());
      const writes = calls.filter(x => x.path === "/rewrite-stream");
      expect(writes).toHaveLength(2);
      expect(writes[1]).toEqual(writes[0]);
    } else {
      const reopen = await screen.findByRole("button", { name: "读取已保存的章节" });
      expect(screen.getByRole("alert")).toHaveTextContent(story);
      expect(screen.getByRole("alert")).toHaveTextContent("暂时无法确认当前章节的选项");
      expect(screen.queryByRole("button", { name: /选择 2：回家/ })).toBeNull();
      expect(screen.queryByRole("button", { name: "改写故事" })).toBeNull();
      mode = "expired";
      fireEvent.click(reopen);
      await screen.findByRole("button", { name: /选择 2：回家/ });
      expect(calls.filter(x => x.path === "/rewrite-stream")).toHaveLength(1);
      expect(calls.some(x => /^\/(?:event|regenerate|choice)/.test(x.path))).toBe(false);
    }
  },
);

it.each(["transition", "initialization"])(
  "does not infer a save conflict when %s clears the current event", async action => {
    mode = "expired";
    savedBranch = old;
    useGameStore.getState().setGameId(17);
    render(createElement(PlayPage));
    await screen.findByRole("button", { name: /选择 2：回家/ });
    if (action === "transition") {
      act(() => useGameStore.getState().setCurrentEvent(null));
    } else {
      mode = "expired-missing";
      await act(() => useGameStore.getState().syncState({ gameId: 17 }));
    }
    expect(screen.queryByRole("button", { name: /选择 2：回家/ })).toBeNull();
    expect(screen.queryByRole("button", { name: "读取已保存的章节" })).toBeNull();
  },
);

async function openWeekly() {
  mode = "expired";
  savedBranch = old;
  useGameStore.getState().setGameId(17);
  render(createElement(PlayPage));
  await screen.findByRole("button", { name: /选择 2：回家/ });
  calls.length = 0;
}

async function rewrite() {
  fireEvent.click(screen.getByRole("button", { name: "打开工具" }));
  fireEvent.click(await screen.findByRole("button", { name: "改写当前故事" }));
  fireEvent.change(await screen.findByRole("textbox", { name: "改写要求" }), {
    target: { value: "写得更具体" },
  });
  fireEvent.click(screen.getByRole("button", { name: "改写故事" }));
}

async function askAssistant() {
  fireEvent.click(screen.getByRole("button", { name: "打开工具" }));
  fireEvent.click(await screen.findByRole("button", { name: "打开剧情助手" }));
  fireEvent.change(await screen.findByPlaceholderText("向剧情助手提问..."), {
    target: { value: "接下来去哪儿？" },
  });
  fireEvent.click(screen.getByRole("button", { name: "发送消息" }));
}

it.each(["old", "empty", "reload"] as const)(
  "keeps a committed edit and player state when a pre-edit assistant read arrives late (%s)", async response => {
    await openWeekly();
    const previous = useSessionStore.getState();
    mode = "assistant-edit";
    if (response === "reload") readError = 404;
    const read = pauseNextRead(response === "empty");
    try {
      await askAssistant();
      await read.started;
      fireEvent.click(screen.getByRole("button", { name: "关闭剧情助手" }));
      await rewrite();
      await waitFor(() => expect(useGameStore.getState().currentEvent?.revision).toBe(4));
      read.release();
      await waitFor(() => expect(calls.filter(x => x.path === "/chat")).toHaveLength(2));
      expect(useGameStore.getState().currentEvent).toMatchObject({
        revision: 4, story: revised.event_description, options: revised.options,
      });
      expect(useGameStore.getState().storyText).toBe(revised.event_description);
      for (const state of [useGameStore.getState(), useSessionStore.getState()]) {
        expect(state.playerState).toEqual(previous.playerState);
        expect(state.progress).toEqual(previous.progress);
      }
    } finally {
      read.release();
    }
  },
);

it.each(["ok", "failed"] as const)(
  "does not replay a rewrite from an overtaken read of the same save (%s)", async response => {
    await openWeekly();
    const read = pauseNextRead(false, response === "ok" ? 200 : 409);
    try {
      await rewrite();
      await read.started;
      await act(() => useGameStore.getState().syncState());
      read.release();
      await waitFor(() => expect(screen.getByRole("button", { name: "关闭故事调整" })).toBeEnabled());
      expect(calls.filter(x => x.path === "/rewrite-stream")).toHaveLength(1);
      expect(useSessionStore.getState().playerState?.energy).not.toBe(91);
    } finally {
      read.release();
    }
  },
);

it.each(["expired-one", "expired-blank", "expired-options", "expired-effects"] as const)(
  "never replays a rewrite after the saved options change (%s)", async response => {
    await openWeekly();
    mode = response;
    await rewrite();
    await waitFor(() => expect(calls.some(x => x.path === "")).toBe(true));
    if (response === "expired-blank") {
      await screen.findByRole("button", { name: "读取已保存的章节" });
    } else {
      await waitFor(() => expect(screen.getByRole("button", { name: "关闭故事调整" })).toBeEnabled());
    }
    expect(calls.filter(x => x.path === "/rewrite-stream")).toHaveLength(1);
  },
);

it.each([false, true])("discards an uncommitted weekly continuation on STALE_EVENT_REVISION (custom=%s)", async custom => {
  mode = "weekly-stale";
  useGameStore.getState().setCurrentEvent({ ...event, save_branch: old });
  const { result, ui } = reader();
  await act(() => custom ? result.current.handleCustomChoice(choice) : result.current.handleChoice(0));
  expect(ui.phase).toBe("error");
  expect(useGameStore.getState().storyText).toBe(story);
  expect(calls.map(x => x.path)).toEqual([custom ? "/custom-choice" : "/choice"]);
});

it("does not erase a committed edit or resend chat when the late fallback read fails", async () => {
  await openWeekly();
  readError = 404;
  const read = pauseNextRead(false, 404);
  try {
    await askAssistant();
    await read.started;
    fireEvent.click(screen.getByRole("button", { name: "关闭剧情助手" }));
    mode = "assistant-edit";
    await rewrite();
    await waitFor(() => expect(useGameStore.getState().currentEvent?.revision).toBe(4));
    read.release();
    fireEvent.click(screen.getByRole("button", { name: "关闭故事调整" }));
    fireEvent.click(screen.getByRole("button", { name: "打开工具" }));
    fireEvent.click(await screen.findByRole("button", { name: "打开剧情助手" }));
    await screen.findByText("抱歉，出了点问题，请稍后再试。");
    expect(calls.filter(x => x.path === "/chat")).toHaveLength(1);
    expect(useSessionStore.getState().gameId).toBe(17);
    expect(useGameStore.getState().currentEvent?.revision).toBe(4);
  } finally {
    read.release();
  }
});

it("keeps a single saved choice usable, and permits an identical edit retry", async () => {
  mode = "expired-one";
  savedBranch = old;
  useGameStore.getState().setGameId(17);
  render(createElement(PlayPage));
  await screen.findByRole("button", { name: /选择 1：查看粮道/ });
  expect(screen.queryByRole("button", { name: /选择 2：/ })).toBeNull();
  calls.length = 0;
  await rewrite();
  await waitFor(() => expect(calls.filter(x => x.path === "/rewrite-stream")).toHaveLength(2));
  expect(calls.filter(x => x.path === "/rewrite-stream")[1]).toEqual(calls[0]);
});

it("does not reinstate a blank option when explicitly reading the saved chapter", async () => {
  await openWeekly();
  mode = "expired-blank";
  await rewrite();
  fireEvent.click(await screen.findByRole("button", { name: "读取已保存的章节" }));
  await waitFor(() => expect(calls.filter(x => x.path === "")).toHaveLength(2));
  await screen.findByRole("button", { name: "读取已保存的章节" });
  expect(screen.queryByRole("button", { name: /选择 1：/ })).toBeNull();
  expect(calls.filter(x => x.path === "/rewrite-stream")).toHaveLength(1);
});

it("keeps a newer player update even if its chapter has not changed", async () => {
  await openWeekly();
  const read = pauseNextRead();
  try {
    const first = useGameStore.getState().syncState();
    await read.started;
    act(() => useSessionStore.setState(state => ({ playerState: { ...state.playerState!, energy: 43 } })));
    read.release();
    await act(() => first);
    expect(useSessionStore.getState().playerState?.energy).toBe(43);
    expect(useGameStore.getState().playerState?.energy).toBe(43);
  } finally {
    read.release();
  }
});

const continuation = 'event: story\ndata: "他展开舆图。"\n\n';
const complete = 'event: complete\ndata: {"story_continuation":"他展开舆图。"}\n\n';
it.each([
  ["story and completion", continuation + complete],
  ["completion only", complete],
  ["retry", 'event: status\ndata: {"phase":"retry"}\n\n' + complete],
  ["stale error", continuation + 'event: error\ndata: {"code":"STALE_EVENT_REVISION"}\n\n'],
  ["disconnection", ""],
  ["daily settlement", "event: complete\ndata: " + JSON.stringify({ next_timeline: nextTimeline }) + "\n\n"],
  ["recovery read", undefined],
  ["settlement read", undefined],
] as const)("keeps the replacement chapter when a previous choice returns late (%s)", async (stage, frames) => {
  await openWeekly();
  if (stage === "settlement read") mode = "daily-complete";
  const pending = pauseNextRead(false, 200, frames);
  try {
    fireEvent.click(screen.getByRole("button", { name: /选择 2：回家/ }));
    await pending.started;
    savedBranch = restored;
    mode = "weekly-edit-refresh";
    await act(() => useGameStore.getState().syncState());
    const latest = useGameStore.getState();
    expect(latest.currentEvent).toMatchObject({ save_branch: restored, revision: 4 });
    pending.release();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(revised.event_description);
    expect(alert).not.toHaveTextContent("他展开舆图。");
    expect(useGameStore.getState()).toMatchObject({
      storyText: revised.event_description, currentEvent: latest.currentEvent, playerState: latest.playerState,
    });
    expect(calls.filter(x => x.path === "/choice").map(x => x.branch)).toEqual([old]);
    expect(calls.filter(x => x.path === "")).toHaveLength(frames === undefined ? 2 : 1);
    expect(calls.some(x => /^\/(?:event|regenerate)/.test(x.path))).toBe(false);
  } finally {
    pending.release();
  }
});

it.each(["defaults", "branch", "effects"])(
  "accepts a fresh read of the same event only when its source is intact (%s)", async change => {
    await openWeekly();
    const original = useGameStore.getState().currentEvent;
    const pending = pauseNextRead(false, 200, complete);
    try {
      fireEvent.click(screen.getByRole("button", { name: /选择 2：回家/ }));
      await pending.started;
      if (change === "branch") savedBranch = restored;
      if (change === "effects") mode = "expired-effects";
      if (change === "defaults") mode = "expired-defaults";
      await act(() => useGameStore.getState().syncState());
      const refreshed = useGameStore.getState().currentEvent;
      expect(refreshed).not.toBe(original);
      pending.release();
      if (change === "defaults") {
        await screen.findByTestId("play-result-actions");
        expect(useGameStore.getState().storyText).toContain("他展开舆图。");
      } else {
        await screen.findByRole("alert");
        expect(useGameStore.getState().storyText).toBe(story);
        expect(useGameStore.getState().currentEvent).toBe(refreshed);
      }
    } finally {
      pending.release();
    }
  },
);
