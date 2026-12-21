import { createServer } from "node:http";
import { act, renderHook } from "@testing-library/react";
import { startLoopback } from "@/__tests__/helpers/loopback";
import { storySourceDigest } from "@/lib/storySource";
import { useGameState } from "@/hooks/game/useGameState";
import { useSessionStore, prepareGameSnapshot } from "@/stores/useSessionStore";
import type { GameStateResponse } from "@/lib/types";
import { useEventGenerator } from "@/hooks/game/useEventGenerator";
import { INITIAL_DAILY_GENERATION_COMMAND, type DailyGenerationCommandState } from "@/hooks/game/dailyGenerationCommand";
import { useGameStore } from "@/stores/useGameStore";
import type { Phase } from "@/hooks/game/usePhaseManager";
import type { EventOption } from "@/lib/types";

const urls: string[] = [];
const sources: Array<string | string[] | undefined> = [];
const cursors: Array<string | string[] | undefined> = [];
const operations: Array<string | string[] | undefined> = [];
const old = "于谦在旧桥上等了一夜。";
const body = "  于谦从别院出发，天亮时抵达城门。\r\n书信已到。  ";
const version = { event_id: "letter", revision: 4, story_date: "1421-11-21" };
const options = [{ text: "读信" }, { text: "等天亮" }];
const saved = { ...version, event_description: body, options };
let persisted: Pick<typeof saved, "event_description" | "options"> & Partial<typeof version>;
let stop: () => Promise<void>;
let retryBody: string | null;
let failReplacement = false;
let savedBranch: string | undefined;
let interruption: "missed" | "saved" | "expired" | "stale" | "stream" | "repeat" | "weekly" | "gone" | null;
let afterRequest: (() => void) | undefined;
const server = createServer((req, res) => {
  urls.push(req.url || "");
  if (req.url?.endsWith("/regenerate-stream")) {
    sources.push(req.headers["x-story-source-sha256"]);
    cursors.push(req.headers["last-event-id"]);
    operations.push(req.headers["x-operation-id"]);
  }
  afterRequest?.();
  if (req.url === "/api/games/17/event") {
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.write("event: status\ndata: {\"phase\":\"preparing\"}\n\n");
    res.write('id: 0\nevent: story\ndata: ' + JSON.stringify(old) + "\n\n");
    if (retryBody !== null) {
      res.write('event: status\ndata: {"phase":"retry","attempt":2,"max_attempts":3}\n\n');
      res.write('id: 1\nevent: story\ndata: ' + JSON.stringify(retryBody) + "\n\n");
    }
    res.end("event: complete\ndata: " + JSON.stringify(persisted) + "\n\n");
  } else if (req.url === "/api/games/17/regenerate-stream") {
    if (interruption === "gone") return void res.writeHead(404).end();
    if (interruption && !["stream", "repeat", "weekly"].includes(interruption) && cursors.length === 1) {
      res.writeHead(502).end();
      return;
    }
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    if (interruption === "repeat" || (["stream", "weekly"].includes(interruption || "") && cursors.length === 1)) {
      res.end('id: 0\nevent: story\ndata: "private replacement"\n\n');
      return;
    }
    if (interruption === "stale") {
      res.end('event: error\ndata: {"code":"STALE_EVENT_REVISION","error":"版本变化"}\n\n');
      return;
    }
    if (failReplacement) {
      res.write('id: 0\nevent: story\ndata: "被拒绝的候选稿"\n\n');
      res.end("event: error\ndata: " + JSON.stringify({
        error: "故事角色一致性检查连续未通过", code: "REQUIRED_CAST_MISSING",
        summary: "故事角色一致性检查连续未通过", detail: "当天需要登场的人物没有出现。",
        retryable: true, attempts_used: 3, quality_level: "expert", operation_id: "op-123",
      }) + "\n\n");
      return;
    }
    res.write('event: story\ndata: "unverified preview"\n\n');
    res.end("event: complete\ndata: " + JSON.stringify(persisted) + "\n\n");
  } else if (req.url === "/api/games/17") {
    if (interruption === "expired") return void res.writeHead(404).end();
    res.writeHead(200, { "Content-Type": "application/json" });
    const current = interruption && interruption !== "saved"
      ? { ...persisted, revision: 3, event_description: old, story_date: interruption === "weekly" ? "" : saved.story_date }
      : persisted;
    res.end(JSON.stringify({
      current_event: current,
      ...(savedBranch ? { player_state: { save_branch: savedBranch } } : {}),
    }));
  } else {
    res.writeHead(404).end();
  }
});

beforeAll(async () => { stop = await startLoopback(server); });
afterAll(async () => { await stop(); });
beforeEach(() => {
  urls.length = 0;
  cursors.length = 0;
  sources.length = 0;
  operations.length = 0;
  interruption = null;
  persisted = saved;
  savedBranch = undefined;
  retryBody = null;
  failReplacement = false;
  afterRequest = undefined;
  sessionStorage.clear();
  useGameStore.getState().clearCurrentEvent();
});
afterEach(() => useGameStore.getState().clearCurrentEvent());

function reader() {
  const store = useGameStore.getState();
  const ui: { options: EventOption[]; command: DailyGenerationCommandState } = {
    options: [], command: INITIAL_DAILY_GENERATION_COMMAND,
  };
  const params: Parameters<typeof useEventGenerator>[0] = {
    gameId: 17, phaseRef: { current: "loading" as Phase }, abortRef: { current: null },
    generatingRef: { current: false }, prefetchAbortRef: { current: null },
    pollingRef: { current: false }, prefetchResultRef: { current: null },
    prefetchingRef: { current: false }, isRetryingRef: { current: false },
    runTokenRef: { current: 0 },
    setDailyGenerationCommand: update => {
      ui.command = typeof update === "function" ? update(ui.command) : update;
    },
    setPhase: phase => {
      params.phaseRef.current = typeof phase === "function" ? phase(params.phaseRef.current) : phase;
    },
    setStoryText: store.setStoryText, appendStoryText: store.appendStoryText,
    setCurrentEvent: store.setCurrentEvent,
    setOptions: value => { ui.options = value; },
    setGameOver: store.setGameOver,
    setIsPrefetching: () => {}, setProcessing: () => {}, setRoundSummary: () => {},
    setConnectionStatus: () => {}, setTransport: () => {}, setLoadingIdentity: () => {},
    setLoadingOperation: () => {}, setReconnectAttempt: () => {},
  };
  const { result } = renderHook(() => useEventGenerator(params));
  return { result, params, ui };
}

it("keeps visible prose on conflict until an explicit read-only refresh of the whole event", async () => {
  const { result, params, ui } = reader();
  await act(() => result.current.generateEvent());
  expect(params.phaseRef.current).toBe("error");
  expect(ui.command.failure?.code).toBe("STORY_VERSION_CONFLICT");
  expect(sessionStorage.getItem("story101:event-story:17")).toBeNull();
  expect(sessionStorage.getItem("story101:event-cursor:17")).toBeNull();
  expect(useGameStore.getState().storyText).toBe(old);
  expect(ui.options).toEqual([]);
  await act(() => result.current.generateEvent({ restoreOnly: true }));
  expect(urls).toEqual(["/api/games/17/event", "/api/games/17"]);
  expect(params.phaseRef.current).toBe("options");
  expect(useGameStore.getState().currentEvent).toMatchObject({ ...version, options, story: body });
  expect(useGameStore.getState().storyText).toBe(body);
  expect(ui.options).toEqual(options);
});

it("never splices saved options onto retained text when the stored body is absent", async () => {
  const { result, params, ui } = reader();
  persisted = { ...saved, event_description: "  " };
  useGameStore.getState().setStoryText(old);
  await act(() => result.current.generateEvent({ restoreOnly: true }));
  expect(urls).toEqual(["/api/games/17"]);
  expect(params.phaseRef.current).toBe("error");
  expect(useGameStore.getState().storyText).toBe(old);
  expect(ui.options).toEqual([]);
  expect(ui.command.failure?.code).toBe("STORY_VERSION_CONFLICT");
});

it("only prefetches the complete server version and never exposes private chunks", async () => {
  const { result, params } = reader();
  await act(() => result.current.prefetchNextEvent());
  expect(params.prefetchResultRef.current).toEqual({
    story: body, options, event: { ...version, story: body, options },
  });
  expect(useGameStore.getState().storyText).toBe("");
});

it("does not attach versioned options to a previous chapter on initial load", () => {
  const snapshot = prepareGameSnapshot({
    current_event: { ...saved, event_description: "" },
    player_state: { last_round_full_story: old },
  } as unknown as GameStateResponse);
  expect(snapshot.event?.options || []).toEqual([]);
  expect(snapshot.storyText).toBe("");
});

it("does not reuse unsaved browser text when a later sync has options but no story", async () => {
  const store = useGameStore.getState();
  store.setGameSession(17, "local");
  store.setStoryText(old);
  persisted = { ...saved, event_description: "" };
  await act(() => store.syncState({ gameId: 17 }));
  expect(urls).toEqual(["/api/games/17"]);
  expect(useGameStore.getState().currentEvent?.options || []).toEqual([]);
  expect(useGameStore.getState().storyText).toBe(old);
  useSessionStore.getState().resetSession();
});

it.each(["body", "choices"])("preserves the old revision if a replacement has no %s", async missing => {
  const { params, ui } = reader();
  const original = { ...version, revision: 3, story: old, options: [{ text: "留守" }, { text: "过桥" }] };
  useGameStore.getState().setCurrentEvent(original);
  persisted = missing === "body" ? { ...saved, event_description: "" } : { ...saved, options: [] };
  const { result } = renderHook(() => useGameState({
    ...params,
    isGameOver: false,
    generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
    syncPlayerState: async () => {},
  }));
  await act(() => result.current.handleDailyStoryAction());
  expect(urls).toEqual(["/api/games/17/regenerate-stream"]);
  expect(useGameStore.getState().currentEvent).toEqual(original);
  expect(useGameStore.getState().storyText).toBe(old);
  expect(ui.options).toEqual(original.options);
  expect(params.phaseRef.current).toBe("options");
  expect(ui.command.status).toBe("failed");
});


it.each([true, false])("does not clear or replace an exposed draft on a server retry (compatible %s)", async compatible => {
  const { result, params, ui } = reader();
  retryBody = compatible ? old + "一骑从南面过来。" : body;
  persisted = { ...saved, event_description: retryBody };
  const seen: string[] = [];
  const unsubscribe = useGameStore.subscribe(state => {
    if (seen.length || state.storyText) seen.push(state.storyText);
  });
  try {
    await act(() => result.current.generateEvent());
  } finally {
    unsubscribe();
  }
  expect(seen.length).toBeGreaterThan(0);
  expect(seen.every(value => value.startsWith(old))).toBe(true);
  expect(params.phaseRef.current).toBe(compatible ? "options" : "error");
  expect(useGameStore.getState().storyText).toBe(compatible ? retryBody : old);
  expect(ui.options).toEqual(compatible ? options : []);
  expect(ui.command.failure?.code).toBe(compatible ? undefined : "STORY_VERSION_CONFLICT");
});

it.each(["event", "revision", "date", "newer", "reordered"])("refuses a stale replacement on %s mismatch", async mode => {
  const { params, ui } = reader();
  const original = { ...version, revision: 3, story: old, options: [{ text: "留守" }, { text: "过桥" }] };
  const newer = mode === "reordered"
    ? { ...original, options: [...original.options].reverse() }
    : { ...original, revision: 5, story: "天亮时守军终于赶到。" };
  const store = useGameStore.getState();
  store.setCurrentEvent(original);
  if (mode === "event") persisted = { ...saved, event_id: "other" };
  if (mode === "date") persisted = { ...saved, story_date: "1421-11-22" };
  if (mode === "revision") persisted = { ...saved, revision: 2 };
  if (mode === "newer" || mode === "reordered") afterRequest = () => store.setCurrentEvent(newer);
  const { result } = renderHook(() => useGameState({
    ...params,
    isGameOver: false,
    generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
    syncPlayerState: async () => {},
  }));
  await act(() => result.current.handleDailyStoryAction());
  const expected = mode === "newer" || mode === "reordered" ? newer : original;
  expect(useGameStore.getState().currentEvent).toEqual(expected);
  expect(useGameStore.getState().storyText).toBe(expected.story);
  if (expected === original) {
    expect(ui.command.failure?.code).toBe("STORY_VERSION_CONFLICT");
    expect(ui.options).toEqual([]);
  } else {
    expect(ui.options).toEqual(expected.options);
  }
  expect(ui.command.status).toBe("failed");
  expect(urls).toEqual(["/api/games/17/regenerate-stream"]);
});


it.each(["unmount", "switch"])("ignores a completed old game request after %s", async action => {
  const { params, ui } = reader();
  const original = { ...version, revision: 3, story: old, options };
  const elsewhere = { ...original, story: "另一局的城头已经换了旗号。", event_id: "elsewhere" };
  const store = useGameStore.getState();
  store.setGameSession(17, "local");
  store.setCurrentEvent(original);
  const { result, unmount } = renderHook(() => useGameState({
    ...params,
    isGameOver: false,
    generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
    syncPlayerState: async () => {},
  }));
  afterRequest = () => {
    if (action === "unmount") {
      unmount();
    } else {
      store.setGameSession(18, "local");
      store.setCurrentEvent(elsewhere);
    }
  };
  try {
    await act(() => result.current.handleDailyStoryAction());
    expect(useGameStore.getState().currentEvent).toEqual(action === "switch" ? elsewhere : original);
    expect(ui.options).toEqual([]);
    expect(ui.command.status).toBe("starting");
  } finally {
    useSessionStore.getState().resetSession();
  }
});

it.each(["same", "saved", "restored", "branch", "legacy", "different-text", "different-choices"])("only resumes an interrupted replacement for its original source (%s)", async mode => {
  const { params, ui } = reader();
  const original = { ...version, revision: 3, story: old, options };
  const store = useGameStore.getState();
  store.setCurrentEvent(original);
  const mount = () => renderHook(() => useGameState({
    ...params,
    isGameOver: false,
    generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
    syncPlayerState: async () => {},
  }));
  const interrupted = mount();
  afterRequest = () => interrupted.unmount();
  await act(() => interrupted.result.current.handleDailyStoryAction());
  afterRequest = undefined;
  expect(sources[0]).toMatch(/^[0-9a-f]{64}$/);
  expect(sessionStorage.getItem("story101:regenerate-active:17")).toEqual(sources[0]);
  expect(sessionStorage.getItem("story101:regenerate-active:17")).not.toContain(old);
  if (mode === "saved") {
    store.setCurrentEvent({ ...version, story: body, options });
    persisted = { ...saved, revision: 5, event_description: "新的回信到了。" };
  } else if (mode === "restored") {
    persisted = { ...saved, revision: 3, event_description: "回档后城门仍在。" };
    const { result: restored } = reader();
    await act(() => restored.current.generateEvent({ restoreOnly: true }));
    expect(urls.at(-1)).toBe("/api/games/17");
    persisted = saved;
  } else if (mode === "branch") {
    const restored = { ...original, save_branch: "b".repeat(32) };
    store.setCurrentEvent(restored);
  } else if (mode === "different-text") {
    store.setCurrentEvent({ ...original, story: old + " " });
  } else if (mode === "different-choices") {
    store.setCurrentEvent({ ...original, options: [...options].reverse() });
  } else if (mode === "legacy") {
    sessionStorage.setItem("story101:regenerate-active:17", "1");
    sessionStorage.setItem("story101:regenerate-cursor:17", "0");
  }
  if (mode === "same") interruption = "missed";
  const resumed = mount();
  await act(() => resumed.result.current.handleDailyStoryAction());
  expect(cursors).toEqual([undefined, mode === "same" ? "-1" : undefined]);
  expect(operations[1] === operations[0]).toBe(mode === "same");
  expect(ui.command.status).toBe("succeeded");
  expect(sessionStorage.getItem("story101:regenerate-active:17")).toBeNull();
  expect(sessionStorage.getItem("story101:regenerate-operation:17")).toBeNull();
  expect(sessionStorage.getItem("story101:regenerate-cursor:17")).toBeNull();
});

it("does not restore a failed replacement's late GET over a newer visit to the same game", async () => {
  const { params } = reader();
  const store = useGameStore.getState();
  store.setGameSession(17, "local");
  store.setCurrentEvent({ ...version, story: body, options });
  const newer = { ...version, revision: 5, story: "于谦已经抵达城外。", options: [{ text: "出城" }, { text: "回家" }] };
  const { result, unmount } = renderHook(() => useGameState({
    ...params,
    isGameOver: false,
    generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
    syncPlayerState: async () => {},
  }));
  failReplacement = true;
  afterRequest = () => {
    if (urls.at(-1) !== "/api/games/17") return;
    unmount();
    store.setCurrentEvent(newer);
  };
  try {
    await act(() => result.current.handleDailyStoryAction());
    expect(urls.filter(url => url.startsWith("/api/games"))).toEqual(["/api/games/17/regenerate-stream", "/api/games/17"]);
    // Read back the new visit after the old response has had a chance to arrive.
    afterRequest = undefined;
    persisted = { ...saved, revision: newer.revision, event_description: newer.story, options: newer.options };
    const readBack = await fetch("/api/games/17").then(response => response.json());
    expect(readBack.current_event.revision).toBe(newer.revision);
    expect(useGameStore.getState().currentEvent).toEqual(newer);
    expect(useGameStore.getState().storyText).toBe(newer.story);
  } finally {
    useSessionStore.getState().resetSession();
  }
});

it.each(["missed", "saved", "expired", "stale", "stream", "reordered", "effect", "key-order"] as const)(
  "checks the saved source before a replacement transport retry (%s)", async mode => {
    const { params, ui } = reader();
    const original = {
      ...version, revision: 3, story: old,
      options: mode === "reordered" ? [...options].reverse()
        : mode === "effect" ? [{ ...options[0], effects: { mood: 1 } }, options[1]]
        : mode === "key-order" ? [{ effects: { energy: 2, mood: 1 }, ...options[0] }, options[1]] : options,
    };
    useGameStore.getState().setCurrentEvent(original);
    if (mode === "key-order") {
      const keyed = [{ ...options[0], effects: { mood: 1, energy: 2 } }, options[1]];
      persisted = { ...saved, options: keyed };
    }
    interruption = mode === "reordered" || mode === "effect" || mode === "key-order" ? "missed" : mode;
    const { result } = renderHook(() => useGameState({
      ...params,
      isGameOver: false,
      generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
      syncPlayerState: async () => {},
    }));
    await act(() => result.current.handleDailyStoryAction());
    const retry = ["missed", "stale", "stream", "key-order"].includes(mode);
    expect(cursors).toEqual(retry ? [undefined, mode === "stream" ? "0" : "-1"] : [undefined]);
    expect(new Set(operations).size).toBe(1);
    expect(sources[0]).toMatch(/^[0-9a-f]{64}$/);
    expect(new Set(sources).size).toBe(1);
    expect(urls.filter(url => url === "/api/games/17")).toHaveLength(1);
    if (mode === "missed" || mode === "stream" || mode === "key-order") {
      expect(ui.command.status).toBe("succeeded");
      expect(useGameStore.getState().storyText).toBe(body);
      expect(ui.options).toEqual(persisted.options);
    } else {
      expect(ui.command.failure?.code).toBe("STORY_VERSION_CONFLICT");
      expect(useGameStore.getState().storyText).toBe(old);
      expect(ui.options).toEqual([]);
    }
  },
);

it.each(["initial", "changed", "same"] as const)(
  "pins the replacement to the visible save across a player-only sync and a retry (%s)", async mode => {
    const { params, ui } = reader();
    const store = useGameStore.getState();
    store.setGameSession(17, "local");
    const visible = mode === "initial" ? undefined : "a".repeat(32);
    const snapshot = prepareGameSnapshot({
      current_event: { ...saved, revision: 3, event_description: old },
      player_state: { save_branch: visible },
    } as GameStateResponse);
    store.setCurrentEvent(snapshot.event);
    savedBranch = mode === "same" ? visible : "b".repeat(32);
    interruption = "missed";
    try {
      await store.syncPlayerState();
      const { result } = renderHook(() => useGameState({
        ...params,
        isGameOver: false,
        generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
        syncPlayerState: store.syncPlayerState,
      }));
      await act(() => result.current.handleDailyStoryAction());
      const source = { ...version, revision: 3, story: old, options, save_branch: visible };
      expect(sources[0]).toBe(storySourceDigest(source));
      if (mode === "same") {
        expect(cursors).toEqual([undefined, "-1"]);
        expect(ui.command.status).toBe("succeeded");
        expect(useGameStore.getState().currentEvent).toMatchObject({ story: body, save_branch: visible });
      } else {
        expect(cursors).toEqual([undefined]);
        expect(ui.command.failure?.code).toBe("STORY_VERSION_CONFLICT");
        expect(useGameStore.getState().currentEvent).toEqual(snapshot.event);
        expect(sessionStorage.getItem("story101:regenerate-operation:17")).toBeNull();
      }
    } finally {
      useSessionStore.getState().resetSession();
    }
  },
);

it("keeps the branch from an explicit read and from the next streamed chapter", async () => {
  savedBranch = "b".repeat(32);
  const { result, params } = reader();
  try {
    await act(() => result.current.generateEvent({ restoreOnly: true }));
    expect(useGameStore.getState().currentEvent).toMatchObject({ story: body, save_branch: savedBranch });
    useGameStore.getState().clearCurrentEvent();
    params.phaseRef.current = "loading";
    persisted = { ...saved, event_description: old };
    await act(() => result.current.generateEvent());
    expect(useGameStore.getState().currentEvent).toMatchObject({ story: old, save_branch: savedBranch });
  } finally {
    useSessionStore.getState().resetSession();
  }
});

it.each(["repeat", "weekly", "gone", "switched"] as const)(
  "does not submit another replacement when recovery is unsafe (%s)", async mode => {
    const { params, ui } = reader();
    const store = useGameStore.getState();
    store.setGameSession(17, "local");
    const original = { ...version, revision: 3, story: old, options, story_date: mode === "weekly" ? "" : version.story_date };
    store.setCurrentEvent(original);
    interruption = mode === "switched" ? "stream" : mode;
    if (mode === "switched") afterRequest = () => {
      if (urls.at(-1) !== "/api/games/17") return;
      store.setGameSession(18, "next");
      store.setCurrentEvent({ ...original, event_id: "next", story: "另一局的开场。" });
    };
    const { result } = renderHook(() => useGameState({
      ...params, isGameOver: false,
      generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
      syncPlayerState: async () => {},
    }));
    try {
      await act(() => result.current.handleDailyStoryAction());
      expect(cursors).toEqual(mode === "repeat" ? [undefined, "0"] : [undefined]);
      if (mode !== "switched") expect(ui.command.failure?.code).toBe("STORY_VERSION_CONFLICT");
      expect(ui.options).toEqual([]);
      expect(useGameStore.getState().storyText).toBe(mode === "switched" ? "另一局的开场。" : old);
    } finally {
      useSessionStore.getState().resetSession();
    }
  },
);

it.each(["same", "another-tab", "missing"])(
  "checks the saved source before restoring a failed replacement (%s)", async mode => {
    const { params, ui } = reader();
    const store = useGameStore.getState();
    const original = { ...version, story: body, options };
    store.setGameSession(17, "local");
    store.setCurrentEvent(original);
    failReplacement = true;
    if (mode === "another-tab") persisted = {
      ...saved, revision: 5, event_description: "另一封信刚刚送到。",
      options: [{ text: "拆开来信" }, { text: "追问来人" }],
    };
    if (mode === "missing") persisted = { ...saved, event_description: "" };
    const { result } = renderHook(() => useGameState({
      ...params, isGameOver: false,
      generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
      syncPlayerState: async () => {},
    }));
    try {
      await act(() => result.current.handleDailyStoryAction());
      expect(urls.filter(url => url.startsWith("/api/games"))).toEqual(["/api/games/17/regenerate-stream", "/api/games/17"]);
      expect(useGameStore.getState().storyText).toBe(body);
      expect(useGameStore.getState().currentEvent).toEqual(original);
      if (mode === "same") {
        expect(ui.options).toEqual(options);
        expect(params.phaseRef.current).toBe("options");
        expect(result.current.regenerationFailure).toMatchObject({
          code: "REQUIRED_CAST_MISSING", attempts_used: 3, operation_id: "op-123",
          detail: "当天需要登场的人物没有出现。",
        });
      } else {
        expect(ui.command.failure?.code).toBe("STORY_VERSION_CONFLICT");
        expect(result.current.regenerationFailure).toBeNull();
        expect(ui.options).toEqual([]);
      }
    } finally {
      useSessionStore.getState().resetSession();
    }
  },
);


it.each(["event", "revision", "date", "partial", "matching", "legacy"])(
  "checks explicit version fields when replacing a weekly chapter (%s)", async mode => {
    const { params, ui } = reader();
    const store = useGameStore.getState();
    const original = { ...version, revision: 3, story_date: "", story: old, options };
    store.setCurrentEvent(original);
    persisted = {
      ...saved,
      story_date: mode === "date" ? saved.story_date : "",
      revision: mode === "revision" ? 5 : 4,
      event_id: mode === "event" ? "different" : original.event_id,
    };
    if (mode === "partial") delete persisted.revision;
    if (mode === "legacy") persisted = { event_description: body, options };
    const { result } = renderHook(() => useGameState({
      ...params, isGameOver: false,
      generateEventRef: { current: async () => { throw new Error("unexpected extra generation"); } },
      syncPlayerState: async () => {},
    }));
    await act(() => result.current.handleDailyStoryAction());
    expect(urls).toEqual(["/api/games/17/regenerate-stream"]);
    const accepted = mode === "matching" || mode === "legacy";
    expect(useGameStore.getState().storyText).toBe(accepted ? body : old);
    if (accepted) {
      expect(ui.command.status).toBe("succeeded");
      expect(useGameStore.getState().currentEvent?.revision).toBe(persisted.revision);
    } else {
      expect(useGameStore.getState().currentEvent).toEqual(original);
      expect(ui.command.failure?.code).toBe("STORY_VERSION_CONFLICT");
      expect(ui.options).toEqual([]);
    }
  },
);
