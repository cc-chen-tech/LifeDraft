import { createServer } from "node:http";
import { waitFor } from "@testing-library/react";
import { startLoopback } from "@/__tests__/helpers/loopback";
import { useCollectionStore as collection } from "@/stores/useCollectionStore";
import { useSessionStore as session } from "@/stores/useSessionStore";
import type { PlayerState } from "@/lib/types";

const game = 17;
const restored = "a".repeat(32);
const empty = { items: [], landmarks: [], characters: [] };
const selectBranch = (save_branch?: string) => session.setState({
  gameId: game, playerState: { save_branch } as PlayerState,
});
function details(old: boolean) {
  return {
    ...empty, game_id: game,
    items: [{ name: "木盒", description: old ? "新版描述" : "", image_url: old ? "/new.jpg" : null, image_generated: old }],
  };
}

type Call = { url: string; method: string; source?: string; operation?: string; prefer?: string | string[] };
let calls: Call[];
let serve: (call: Call) => unknown;
let stop: () => Promise<void>;
beforeEach(async () => {
  selectBranch();
  collection.setState(collection.getInitialState(), true);
  calls = [];
  stop = await startLoopback(createServer(async (req, res) => {
    req.resume();
    const call = {
      url: decodeURIComponent(req.url ?? ""), method: req.method ?? "",
      source: req.headers["x-story-source-branch"] as string,
      operation: req.headers["x-operation-id"] as string, prefer: req.headers.prefer,
    };
    calls.push(call);
    const body = await serve(call);
    const stale = body && typeof body === "object" && "detail" in body;
    res.writeHead(stale ? 409 : call.url.endsWith("-image") ? 202 : 200, { "Content-Type": "application/json" });
    res.end(JSON.stringify(body));
  }), { drainOnClose: true });
});
afterEach(async () => {
  session.setState(session.getInitialState(), true);
  await stop();
});

function gate() {
  let open!: () => void;
  const wait = new Promise<void>(resolve => { open = resolve; });
  return { wait, open };
}

it("drops cached data, selection and a late refresh on rewind within the same game", async () => {
  const started = gate(), release = gate();
  serve = async () => {
    if (calls.length === 2) { started.open(); await release.wait; }
    return details(true);
  };
  const state = collection.getState;
  await state().fetchCollection(game);
  state().selectItem(state().items[0]);
  await state().fetchCollection(game);
  expect(calls).toHaveLength(1);
  const old = state().fetchCollection(game, true);
  await started.wait;
  selectBranch(restored);
  const cleared = state();
  serve = () => details(false);
  const fresh = state().fetchCollection(game);
  release.open();
  expect(await old).toBe(false);
  expect(await fresh).toBe(true);
  expect(cleared.items).toEqual([]);
  expect(cleared.selectedItem).toBeNull();
  expect(state().items).toEqual(details(false).items);
  expect(calls.map(c => c.source)).toEqual(["original", "original", restored]);
});

it("binds manual edits, recognition, image submission and receipt polling to the restored save", async () => {
  selectBranch(restored);
  serve = ({ url }) => {
    if (url.endsWith("/details")) return details(false);
    if (url.endsWith("/recognize-entities")) return empty;
    if (url.endsWith("-image")) return { success: true, data: { job_id: "draw" } };
    if (url.endsWith("/image-jobs/draw")) return { status: "succeeded", name: "木盒", entity_type: "item" };
    return { success: true };
  };
  const state = collection.getState;
  await state().fetchCollection(game);
  await state().createItem(game, "木盒", false);
  await state().generateItemDescription(game, "木盒");
  await state().recognizeEntities(game);
  await state().generateItemImage(game, "木盒");
  await state().deleteItem(game, "木盒");
  expect(calls.filter(c => !c.url.endsWith("/details")).map(c => c.url.split("/").pop())).toEqual([
    "create", "generate-description", "recognize-entities", "generate-image", "draw", "木盒",
  ]);
  expect(calls.find(c => c.url.endsWith("-image"))).toMatchObject({
    operation: expect.any(String), prefer: "respond-async",
  });
  expect(calls.every(c => c.source === restored)).toBe(true);
});

it("retires a pending image poll without a second submission or cross-save refresh", async () => {
  const started = gate(), release = gate();
  serve = async ({ url }) => {
    if (url.endsWith("-image")) return { success: true, data: { job_id: "draw" } };
    if (url.endsWith("/image-jobs/draw")) {
      started.open();
      await release.wait;
      return { status: "succeeded", name: "木盒", entity_type: "item" };
    }
    return details(true);
  };
  const old = collection.getState().generateItemImage(game, "木盒");
  await started.wait;
  selectBranch(restored);
  serve = () => details(false);
  await collection.getState().fetchCollection(game);
  release.open();
  await old;
  expect(calls.map(c => c.source)).toEqual(["original", "original", restored]);
  expect(collection.getState().items).toEqual(details(false).items);
  expect(collection.getState().imageTasks).toEqual([]);
});

it("clears visible data on a stale-source rejection from a rewind in another tab", async () => {
  const state = collection.getState;
  serve = () => details(true);
  await state().fetchCollection(game);
  state().selectItem(state().items[0]);
  serve = () => ({ detail: { code: "stale_collection_source", message: "存档已更新" } });
  expect(await state().deleteItem(game, "木盒")).toBe(false);
  expect(state().items).toHaveLength(0);
  expect(state().selectedItem).toBeNull();
  expect(state().error).toMatch(/存档已更新/);
  expect(calls.filter(c => c.method === "DELETE")).toHaveLength(1);
});

it("invalidates the collection when a draft rebase changes only its story origin", async () => {
  serve = () => details(true);
  await collection.getState().fetchCollection(game);
  session.setState({ playerState: { character_settings: { story_origin: { revision: 2 } } } as PlayerState });
  expect(collection.getState().items).toEqual([]);
});

it("resumes a 202 receipt from the new branch without another image request", async () => {
  selectBranch(restored);
  const refreshed = gate();
  const job = { job_id: "resume", name: "木盒", entity_type: "item", status: "running", redraw: false };
  serve = ({ url }) => {
    if (calls.length === 1) return { ...details(false), pending_images: [job] };
    if (url.endsWith("/image-jobs/resume")) return { ...job, status: "succeeded" };
    refreshed.open();
    return details(true);
  };
  await collection.getState().fetchCollection(game);
  await refreshed.wait;
  expect(calls.map(c => c.method)).toEqual(["GET", "GET", "GET"]);
  expect(calls.every(c => c.source === restored)).toBe(true);
});

it("retires every entry point after a stale response until a new source is confirmed", async () => {
  const state = collection.getState;
  serve = () => ({ detail: { code: "stale_collection_source", message: "存档已更新" } });
  expect(await state().deleteItem(game, "木盒")).toBe(false);
  // A mixed deployment may still have a worker that ignores the branch.
  serve = c => c.method === "GET" ? details(false) : { success: true };
  session.setState({ playerState: { week: 2 } as PlayerState });
  expect(await state().deleteItem(game, "木盒")).toBe(false);
  expect(await state().fetchCollection(game, true)).toBe(false);
  expect(await state().createItem(game, "木盒")).toBe(false);
  await state().generateItemDescription(game, "木盒");
  await state().generateItemImage(game, "木盒");
  await state().autoCollectRecognizedEntities(game);
  expect(await state().addRecognizedEntities(game, empty)).toBe(false);
  expect(calls.filter(c => c.url.includes("/collection/"))).toHaveLength(1);
  selectBranch(restored);
  expect(await state().fetchCollection(game)).toBe(true);
  expect(calls.at(-1)?.source).toBe(restored);
});

it("does not let a stale game entry take over the current save as original", async () => {
  const state = collection.getState;
  selectBranch(restored);
  serve = c => c.method === "DELETE" ? { success: true } : details(true);
  await state().fetchCollection(game);
  expect(await state().deleteItem(game + 1, "木盒")).toBe(false);
  expect(await state().fetchCollection(game + 1)).toBe(false);
  expect(calls).toHaveLength(1);
  expect(state().gameId).toBe(game);
  expect(state().items).toEqual(details(true).items);
});

it("unlocks the same source only after a successful fresh game load", async () => {
  const start = gate(), release = gate();
  const state = collection.getState;
  const saved = { game_id: game, player_state: { week: 2 }, current_event: null };
  serve = async c => {
    if (c.url.endsWith("/games/17")) { start.open(); await release.wait; return saved; }
    return { detail: { code: "stale_collection_source", message: "存档已更新" } };
  };
  const earlier = session.getState().loadGameState(game);
  await start.wait;
  expect(await state().fetchCollection(game)).toBe(false);
  release.open();
  await earlier;
  serve = c => c.url.endsWith("/games/17") ? saved : details(false);
  expect(await state().fetchCollection(game)).toBe(false);
  await session.getState().loadGameState(game);
  expect(await state().fetchCollection(game)).toBe(true);
  expect(calls.filter(c => c.url.endsWith("/details"))).toHaveLength(2);
});

it.each(["before", "after"])("keeps a pre-conflict load out when it returns %s the valid reload", async order => {
  const start = gate(), release = gate();
  const state = collection.getState;
  const newer = "c".repeat(32);
  let loads = 0;
  serve = async c => {
    if (c.url.endsWith("/games/17")) {
      const early = ++loads === 1;
      if (early) {
        start.open();
        await release.wait;
      }
      return { game_id: game, player_state: { week: 2, save_branch: early ? restored : newer } };
    }
    if (loads < 2) return { detail: { code: "stale_collection_source", message: "存档已更新" } };
    return details(false);
  };
  const earlier = session.getState().loadGameState(game);
  await start.wait;
  try {
    expect(await state().fetchCollection(game)).toBe(false);
    if (order === "after") await session.getState().loadGameState(game);
    release.open();
    await earlier;
    if (order === "before") {
      expect(await state().fetchCollection(game)).toBe(false);
      expect(calls.filter(c => c.url.endsWith("/details"))).toHaveLength(1);
      await session.getState().loadGameState(game);
    }
    expect(await state().fetchCollection(game)).toBe(true);
    expect(calls.at(-1)?.source).toBe(newer);
    expect(session.getState().playerState?.save_branch).toBe(newer);
  } finally {
    release.open();
  }
});

function portrait(version: string, pending?: string) {
  return {
    ...empty, game_id: game,
    characters: [{ name: "陆明", image_url: "/portrait", image_generated: true, image_fingerprint: version }],
    pending_images: pending
      ? [{ job_id: pending, name: "陆明", entity_type: "character", status: "running", redraw: true }]
      : [],
  };
}

it("refreshes the selected portrait on cancellation without restarting the cancelled job", async () => {
  const state = collection.getState;
  serve = ({ url }) => {
    if (url.endsWith("-image")) return { success: true, data: { job_id: "old" } };
    if (url.endsWith("/image-jobs/old")) return { job_id: "old", status: "cancelled" };
    // A pending list can have been read just before the cancellation.
    return calls.length === 1 ? portrait("a") : portrait("b", "old");
  };
  await state().fetchCollection(game);
  state().selectCharacter(state().characters[0]);
  expect(await state().regenerateCharacterImage(game, "陆明", "换衣服", undefined, "a")).toBe(false);
  expect(state().selectedCharacter?.image_fingerprint).toBe("b");
  await state().fetchCollection(game);
  expect(state().characters).toEqual(portrait("b").characters);
  expect(state().imageTasks).toEqual([]);
  expect(calls.map(c => c.url.split("/").pop())).toEqual(["details", "regenerate-image", "old", "details"]);
});

it.each(["new selection", "different feedback", "overlapping refresh", "branch switch"])(
  "follows the other tab's pending receipt after a conflict with %s", async mode => {
    const state = collection.getState;
    const submitted = gate(), respond = gate(), finish = gate();
    const version = mode === "different feedback" ? "a" : "b";
    let completed = false;
    serve = async ({ url, source }) => {
      if (source === restored) return portrait("restored");
      if (url.endsWith("-image")) {
        submitted.open();
        await respond.wait;
        return { detail: "原图片已变更，请刷新后重试。" };
      }
      if (url.endsWith("/image-jobs/peer")) {
        await finish.wait;
        completed = true;
        return { job_id: "peer", status: "succeeded", image_fingerprint: "c" };
      }
      if (calls.length === 1) return portrait("a");
      return completed ? portrait("c") : portrait(version, "peer");
    };
    await state().fetchCollection(game);
    state().selectCharacter(state().characters[0]);
    const edit = state().regenerateCharacterImage(game, "陆明", "换衣服", undefined, "a");
    try {
      await submitted.wait;
      if (mode === "overlapping refresh") await state().fetchCollection(game, true);
      respond.open();
      expect(await edit).toBe(false);
      expect(state().selectedCharacter?.image_fingerprint).toBe(version);
      expect(state().imageTasks).toHaveLength(1);
      await waitFor(() => expect(calls.some(c => c.url.endsWith("/image-jobs/peer"))).toBe(true));
      if (mode === "branch switch") {
        selectBranch(restored);
        await state().fetchCollection(game);
      }
      finish.open();
      await waitFor(() => expect(completed && state().imageTasks.length === 0).toBe(true));
      const expected = mode === "branch switch" ? "restored" : "c";
      expect(state().characters).toEqual(portrait(expected).characters);
      expect(calls.filter(c => c.method === "POST" && c.url.includes("/collection/"))).toHaveLength(1);
      expect(calls.filter(c => c.url.includes("/image-jobs/"))).toHaveLength(1);
    } finally {
      respond.open();
      finish.open();
    }
  },
);
