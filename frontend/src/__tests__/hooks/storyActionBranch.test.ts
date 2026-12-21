import { createServer } from "node:http";
import { createElement } from "react";
import PlayPage from "@/app/play/page";
import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { startLoopback } from "@/__tests__/helpers/loopback";
import { useChoiceHandler } from "@/hooks/game/useChoiceHandler";
import type { Phase } from "@/hooks/game/usePhaseManager";
import api from "@/lib/api";
import { useGameStore } from "@/stores/useGameStore";

const old = "a".repeat(32);
const restored = "b".repeat(32);
const version = { event_id: "tower", revision: 3 };
const choice = "查看粮道";
const story = "于谦登上城楼。";
const options = [{ text: choice }, { text: "回家" }];
const event = { ...version, story, options };
const calls: Array<{ path: string; branch?: string | string[]; cursor?: string | string[]; body: string }> = [];
const nextTimeline = { version: 2, day_index: 2, current_date: "1449-10-12" };
let mode: "weekly-ending" | "daily-rewind" | "daily-rewind-pending" | "daily-rewind-ending" | "expired-unavailable" | "daily-complete" | "weekly-complete" | "expired" | "expired-receipt" | "expired-ending" | "expired-invalid" |
  "expired-missing" | "expired-options" | "expired-story" | "empty" | "conflict" | "sync";
let savedBranch: string;
let readError: number | undefined;
const server = createServer(async (req, res) => {
  const path = req.url?.replace("/api/games/17", "") ?? "";
  if (!req.url?.startsWith("/api/games/17")) {
    return void res.writeHead(200, { "Content-Type": "application/json" })
      .end(JSON.stringify({ images: [], voices: [], settings: {}, scenes: [] }));
  }
  let body = "";
  for await (const chunk of req) body += chunk;
  calls.push({ path, body, branch: req.headers["x-story-source-branch"], cursor: req.headers["last-event-id"] });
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
    const continuation = "他展开舆图。";
    const result = { story_continuation: continuation, summary: "巡查粮道" };
    const custom = calls[0].path === "/custom-choice";
    const pending = ["expired", "expired-options", "expired-story"].includes(mode);
    const record = {
      ...version, ...result, event_description: story, choice: mode === "expired-invalid" ? "别的选择" : choice,
      is_custom: custom, choice_option_index: custom ? null : 0,
      choice_result: result, week: 1, round: 2,
    };
    return void res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({
      current_event: pending ? {
        ...version, event_description: mode === "expired-story" ? "另一段正文。" : story,
        options: mode === "expired-options" ? [options[0], { text: "去驿站" }] : options,
      } : null,
      player_state: {
        save_branch: savedBranch,
        ...(mode === "daily-complete" ? { timeline: nextTimeline } : {}),
        round_history: mode === "expired-missing" || pending ? [] : [record],
        resume_view: mode === "expired-missing" || pending ? null : {
          phase: mode === "expired-ending" ? "ending" : "result", completed_week: 1, completed_round: 2, story_text: story + "\n\n" + continuation,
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
  if (mode === "empty") return void res.writeHead(200, { "Content-Type": "text/event-stream" }).end();
  res.writeHead(mode.startsWith("expired") && calls.length === 1 ? 404 : 409).end();
});

let stop: () => Promise<void>;
beforeAll(async () => { stop = await startLoopback(server, { drainOnClose: true }); });
afterAll(async () => { await stop(); });
beforeEach(() => {
  calls.length = 0;
  readError = undefined;
  savedBranch = restored;
  useGameStore.setState({
    gameId: 17, storyText: story, currentEvent: { ...event, save_branch: old },
    playerState: { ...useGameStore.getState().playerState!, save_branch: restored, timeline: undefined },
  });
});

function reader() {
  const store = useGameStore.getState();
  const ui: { phase: Phase } = { phase: "options" };
  const params: Parameters<typeof useChoiceHandler>[0] = {
    gameId: 17, visibleEvent: store.currentEvent, runTokenRef: { current: 0 }, abortRef: { current: null }, generatingRef: { current: false },
    setPhase: next => { ui.phase = typeof next === "function" ? next(ui.phase) : next; },
    setStoryText: store.setStoryText, appendStoryText: store.appendStoryText,
    setCurrentEvent: store.setCurrentEvent, setGameOver: store.setGameOver,
    setConnectionStatus: () => {}, setReconnectAttempt: () => {}, setTransport: () => {},
    setLoadingOperation: () => {}, setLoadingIdentity: () => {}, setSummaryText: () => {},
    setOptions: () => {}, setProcessing: () => {}, setRoundSummary: () => {},
  };
  const { result } = renderHook(() => useChoiceHandler(params));
  return { result, ui };
}

it("never borrows a new branch for an older rendered choice callback", async () => {
  mode = "conflict";
  useGameStore.setState({ currentEvent: event });
  const { result } = reader();
  const choose = result.current.handleChoice;
  act(() => useGameStore.setState({ currentEvent: { ...event, save_branch: restored } }));
  await act(() => choose(0));
  expect(calls.map(x => [x.path, x.branch])).toEqual([["/choice", "original"]]);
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
  await api.story.rewrite(17, { ...source, full_story: story, user_instruction: "写得更具体" });
  await api.gameplay.makeChoiceSync(17, { ...version, option_index: 0 });
  expect(calls.map(x => x.branch)).toEqual([old, old, old, "original"]);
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
