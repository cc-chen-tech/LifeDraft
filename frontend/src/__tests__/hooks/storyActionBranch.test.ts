import { createServer } from "node:http";
import { act, renderHook } from "@testing-library/react";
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
let mode: "expired" | "empty" | "conflict" | "sync";
let savedBranch: string;
const server = createServer(async (req, res) => {
  const path = req.url?.replace("/api/games/17", "") ?? "";
  if (!req.url?.startsWith("/api/games/17")) return void res.writeHead(204).end();
  let body = "";
  for await (const chunk of req) body += chunk;
  calls.push({ path, body, branch: req.headers["x-story-source-branch"], cursor: req.headers["last-event-id"] });
  if (req.method === "GET") {
    const continuation = "他展开舆图。";
    const result = { story_continuation: continuation, summary: "巡查粮道" };
    const record = {
      ...version, ...result, event_description: story, choice, choice_option_index: 0,
      choice_result: result, week: 1, round: 2,
    };
    return void res.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify({
      current_event: mode === "expired" ? { ...version, event_description: story, options } : null,
      player_state: {
        save_branch: savedBranch,
        round_history: [record],
        resume_view: { phase: "result", completed_week: 1, completed_round: 2, story_text: story + "\n\n" + continuation },
      },
    }));
  }
  if (mode === "sync") return void res.writeHead(200, { "Content-Type": "application/json" }).end("{}");
  if (mode === "empty") return void res.writeHead(200, { "Content-Type": "text/event-stream" }).end();
  res.writeHead(mode === "expired" && calls.length === 1 ? 404 : 409).end();
});

let stop: () => Promise<void>;
beforeAll(async () => { stop = await startLoopback(server); });
afterAll(async () => { await stop(); });
beforeEach(() => {
  calls.length = 0;
  savedBranch = restored;
  useGameStore.setState({
    gameId: 17, storyText: story, currentEvent: { ...event, save_branch: old },
    playerState: { ...useGameStore.getState().playerState!, save_branch: restored },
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

it.each([false, true])("after a 404 only replays a matching branch, including before frame zero (custom=%s)", async custom => {
  mode = "expired";
  savedBranch = old;
  const { result } = reader();
  await act(() => custom ? result.current.handleCustomChoice(choice) : result.current.handleChoice(0));
  const posts = calls.filter(x => x.path);
  expect(posts.map(x => [x.branch, x.cursor])).toEqual([[old, undefined], [old, "-1"]]);
  expect(posts[0].body).toEqual(posts[1].body);
});

it("does not repost an expired choice against a rewound copy of its event", async () => {
  mode = "expired";
  const { result } = reader();
  await act(() => result.current.handleChoice(0));
  expect(calls.map(x => x.path)).toEqual(["/choice", ""]);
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
