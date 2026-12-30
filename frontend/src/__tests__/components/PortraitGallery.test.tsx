import { createServer } from "node:http";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { startLoopback } from "@/__tests__/helpers/loopback";
import CreatePage from "@/app/create/page";
import { CollectionPanel } from "@/components/game/CollectionPanel";
import { useSessionStore as session } from "@/stores/useSessionStore";
import { useCharacterStore } from "@/stores/useCharacterStore";
import { useUIStore } from "@/stores/useUIStore";
import { useImageStore as portraits } from "@/stores/useImageStore";
import { useSceneImageStore as scenes } from "@/stores/useSceneImageStore";
import type { PlayerState } from "@/lib/types";

const game = 17;
const old = { image_id: 41, image_url: "/old.png", entity_key: "player_gallery" };
const archive = { ...old, entity_key: "player_gallery_view_only" };
const current = { image_id: 52, image_url: "/current.png", entity_key: "player_main" };
const open = (branch: string) => session.setState({
  gameId: game, playerState: { save_branch: branch } as PlayerState,
});

let close: () => Promise<void>;

async function serve(batch = false, gallerySlot = false) {
  const state = {
    images: batch ? [old, current] : [old],
    selected: batch ? current.image_id : null,
    reject: false,
    latest: null as null | { game_id: number; job_id: number; status: string; image_id: number },
    writes: [] as unknown[],
    references: [] as Array<[string, number | undefined]>,
    reads: 0,
    collectionReads: 0,
    release: undefined as (() => void) | undefined,
    holdSelection: false,
    finishSelection: undefined as (() => void) | undefined,
  };
  const stop = await startLoopback(createServer(async (req, res) => {
    res.setHeader("content-type", "application/json");
    const path = req.url ?? "";
    if (req.method === "POST" && path.endsWith("/scene/generate")) {
      let body = "";
      for await (const chunk of req) body += chunk;
      state.references.push([path, JSON.parse(body).player_image_id]);
      res.end(JSON.stringify({ scene_id: 61, round_number: 1, image_url: "/scene.png" }));
    } else if (req.method === "PUT") {
      let body = "";
      for await (const chunk of req) body += chunk;
      const data = JSON.parse(body);
      state.writes.push([path, data]);
      if (!state.release) await new Promise<void>(resolve => { state.release = resolve; });
      if (state.reject) {
        res.writeHead(409);
        res.end(JSON.stringify({ detail: "图片不可选择" }));
        return;
      }
      res.end(JSON.stringify(data));
    } else if (path.includes("/images/game/")) {
      state.reads++;
      res.end(JSON.stringify({ images: state.images }));
    } else if (path.includes("/selection")) {
      if (state.holdSelection) await new Promise<void>(resolve => { state.finishSelection = resolve; });
      res.end(JSON.stringify(state.selected ? { game_id: game, image_id: state.selected } : null));
    } else if (path.includes("/candidates") && batch) {
      res.end(JSON.stringify({
        game_id: game, batch_id: 7, job_id: 8, status: "partial_failed", completed_count: 1,
        selected_image_id: current.image_id,
        slots: [{ slot_index: 0, image_id: gallerySlot ? old.image_id : current.image_id, status: "ready" }],
      }));
    } else if (path.includes("/jobs/latest")) {
      res.end(JSON.stringify(state.latest));
    } else if (path.includes("/collection")) {
      state.collectionReads++;
      res.end(JSON.stringify({
        game_id: game, characters: [{ name: "林舟" }, { name: "赵成" }], items: [{ name: "画册" }], landmarks: [],
      }));
    } else {
      res.end("null");
    }
  }), { drainOnClose: true });
  close = async () => {
    state.release?.();
    state.finishSelection?.();
    await stop();
  };
  return state;
}

afterEach(async () => {
  cleanup();
  await close();
  portraits.getState().clearCache();
  scenes.setState(scenes.getInitialState());
  session.getState().resetSession();
  useCharacterStore.getState().resetCreation();
  useUIStore.getState().setLanguage("zh");
});

it.each(["none", "new", "gallery", "archive"])("offers old portraits separately on the creation page, batch = %s", async mode => {
  const batch = mode !== "none";
  const state = await serve(batch, mode === "gallery" || mode === "archive");
  if (mode === "archive") state.images = [archive, current];
  const user = userEvent.setup();
  open("a".repeat(32));
  useCharacterStore.setState({
    creationStep: 3, playerName: "林舟", characterSettings: {
      story_origin: { revision: 1 }, gender: "male", world: { world_description: "老街" },
      family: { family_description: "家庭" }, relationships: { relationships_description: "旧友" },
      traits: { personality: "谨慎" },
    },
  });
  render(<CreatePage />);
  await user.click(screen.getByRole("button", { name: "选择人物形象" }));
  await waitFor(() => {
    // The create flow checks the latest job, then refreshes a restored batch.
    expect(state.reads).toBeGreaterThanOrEqual(batch ? 2 : 1);
    expect(portraits.getState().isLoadingPlayerImages).toBe(false);
    expect(portraits.getState().galleryPortraits).toHaveLength(1);
  });
  if (mode === "archive") {
    expect(screen.getByText("仅供查看")).toBeVisible();
    expect(screen.getByRole("button", { name: "选择人物形象 1" })).toBeDisabled();
    expect(screen.queryByRole("button", { name: /使用旧形象/ })).toBeNull();
    expect(portraits.getState().selectedImageId).toBe(current.image_id);
    return;
  }
  const choose = await screen.findByRole("button", { name: "使用旧形象 1" });
  expect(screen.queryAllByRole("button", { name: /选择人物形象 \d/ })).toHaveLength(batch ? 3 : 0);
  if (!batch) expect(screen.queryByText("正在准备生成...")).toBeNull();
  if (mode === "gallery") {
    const slot = screen.getByRole("button", { name: "选择人物形象 1" });
    expect(slot).toBeDisabled();
    expect(slot).toHaveAccessibleDescription("见上方旧形象");
  }
  expect(state.writes).toEqual([]);
  await user.click(choose);
  await waitFor(() => expect(state.release).toBeDefined());
  expect(choose).toBeDisabled();
  expect(portraits.getState().selectedImageId).toBe(state.selected);
  expect(portraits.getState().playerImages.map(row => row.image_id)).toEqual(batch ? [current.image_id] : []);
  expect(state.writes).toEqual([["/api/images/character/selection", { game_id: game, image_id: old.image_id }]]);
  state.release?.();
  await waitFor(() => expect(screen.getByRole("img", { name: "林舟" })).toHaveAttribute("src", old.image_url));
  expect(screen.queryByRole("button", { name: "使用旧形象 1" })).toBeNull();
  expect(portraits.getState().selectedImageId).toBe(old.image_id);
});

it("loads the restored gallery for a cold play session and leaves a rejected choice unselected", async () => {
  const state = await serve();
  const user = userEvent.setup();
  state.reject = true;
  open("b".repeat(32));
  useUIStore.getState().setLanguage("en");
  render(<CollectionPanel gameId={game} />);
  await user.click(await screen.findByRole("button", { name: "Use previous portrait 1" }));
  await waitFor(() => expect(state.release).toBeDefined());
  state.release?.();
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(portraits.getState().playerImage).toBeNull();
  expect(state.writes).toHaveLength(1);
  expect(state.reads).toBe(1);
});

it("rejects a late receipt and discards old thumbnails on a same-game rewind", async () => {
  const state = await serve();
  const user = userEvent.setup();
  open("c".repeat(32));
  await portraits.getState().loadPlayerImages(game);
  render(<CollectionPanel gameId={game} />);
  await user.click(await screen.findByRole("button", { name: "使用旧形象 1" }));
  await waitFor(() => expect(state.release).toBeDefined());
  expect(state.reads).toBe(1);
  state.images = [];
  act(() => open("d".repeat(32)));
  expect(screen.queryByRole("button", { name: "使用旧形象 1" })).toBeNull();
  state.release?.();
  await waitFor(() => expect(state.reads).toBe(2));
  expect(portraits.getState().galleryPortraits).toHaveLength(0);
  expect(portraits.getState().selectedImageId).toBeNull();
  expect(state.writes).toHaveLength(1);
});

it("uses one explicit choice after rewind and refreshes the character list on confirmation", async () => {
  const state = await serve(true);
  const user = userEvent.setup();
  open("e".repeat(32));
  render(<CollectionPanel gameId={game} />);
  await user.click(await screen.findByRole("button", { name: "使用旧形象 1" }));
  await waitFor(() => expect(state.release).toBeDefined());
  expect(portraits.getState().selectedImageId).toBe(current.image_id);
  state.release?.();
  await waitFor(() => expect(state.collectionReads).toBe(2));
  expect(screen.getByText("主角形象已更新。")).toBeVisible();
  expect(portraits.getState().selectedImageId).toBe(old.image_id);
  expect(screen.queryByRole("button", { name: "使用旧形象 1" })).toBeNull();
  expect(state.writes).toHaveLength(1);
  cleanup();
  // Even with the collection closed, a confirmed portrait belongs to its original save only.
  open("a".repeat(32));
  expect(portraits.getState().selectedImageId).toBeNull();
  expect(portraits.getState().playerImages).toEqual([]);
});

it("does not fetch portraits when opening a collection before any rewind", async () => {
  const state = await serve();
  open("original");
  render(<CollectionPanel gameId={game} />);
  await screen.findByRole("button", { name: "查看人物：林舟" });
  expect(state.reads).toBe(0);
  expect(state.writes).toEqual([]);
});

it("finishes polling a delivered gallery image without installing it as a scene reference", async () => {
  const state = await serve();
  open("f".repeat(32));
  state.latest = { game_id: game, job_id: 13, status: "succeeded", image_id: old.image_id };
  await portraits.getState().refreshPortraitImageJob(game);
  expect(portraits.getState().galleryPortraits).toHaveLength(1);
  expect(portraits.getState().isGeneratingImage).toBe(false);
  expect(portraits.getState().playerImages).toEqual([]);
  expect(portraits.getState().selectedImageId).toBeNull();
  expect(state.writes).toEqual([]);
});

it.each(["zh", "en"] as const)("displays a view-only portrait without a selection action in %s", async language => {
  const state = await serve();
  state.images = [archive];
  state.selected = archive.image_id;
  open("a".repeat(32));
  useUIStore.getState().setLanguage(language);
  render(<CollectionPanel gameId={game} />);
  const caption = language === "en" ? "View only" : "仅供查看";
  const name = language === "en" ? "Previous portrait 1 (view only)" : "旧形象 1（仅供查看）";
  const image = await screen.findByRole("img", { name });
  expect(image).toHaveAttribute("src", archive.image_url);
  expect(image.closest("button")).toBeNull();
  expect(screen.getByText(caption)).toBeVisible();
  expect(screen.queryByRole("button", { name: /使用旧形象|Use previous portrait/ })).toBeNull();
  await userEvent.setup().click(image);
  expect(state.writes).toEqual([]);
  expect(portraits.getState().playerImages).toEqual([]);
  expect(portraits.getState().selectedImageId).toBeNull();
});

it("keeps the current portrait and still permits a different eligible old portrait", async () => {
  const state = await serve(true);
  const eligible = { ...old, image_id: 42, image_url: "/eligible.png" };
  state.images = [archive, eligible, current];
  open("b".repeat(32));
  render(<CollectionPanel gameId={game} />);
  expect(await screen.findByText("仅供查看")).toBeVisible();
  const choose = screen.getByRole("button", { name: /使用旧形象/ });
  expect(portraits.getState().selectedImageId).toBe(current.image_id);
  await userEvent.setup().click(choose);
  await waitFor(() => expect(state.release).toBeDefined());
  state.release?.();
  await waitFor(() => expect(portraits.getState().selectedImageId).toBe(eligible.image_id));
  expect(state.writes).toEqual([["/api/images/character/selection", { game_id: game, image_id: eligible.image_id }]]);
  expect(screen.getByText("仅供查看")).toBeVisible();
});

it.each(["player_gallery", "player_main"])("a delayed %s choice cannot promote a view-only image", async key => {
  const state = await serve();
  state.images = [{ ...old, entity_key: key }];
  open("c".repeat(32));
  await portraits.getState().loadPlayerImages(game);
  const pending = portraits.getState().selectPlayerImage(old.image_id);
  await waitFor(() => expect(state.release).toBeDefined());
  state.images = [archive];
  state.selected = old.image_id;
  await portraits.getState().loadPlayerImages(game);
  state.release?.();
  await pending;
  expect(portraits.getState().galleryPortraits).toHaveLength(1);
  expect(portraits.getState().playerImages).toEqual([]);
  expect(portraits.getState().playerImage).toBeNull();
  expect(portraits.getState().selectedImageId).toBeNull();
  await portraits.getState().selectPlayerImage(old.image_id);
  expect(state.writes).toHaveLength(1);
  expect(state.reads).toBe(2);
  await scenes.getState().generateRoundSceneImage({
    gameId: game, roundNumber: 1, storyText: "灯亮了。", characterSettings: {},
    playerName: "林舟", enableSceneImage: true, week: 1,
  });
  expect(state.references).toEqual([["/api/images/scene/generate", undefined]]);
});

it.each(["player_gallery", "player_main"])("revokes an earlier %s as soon as the list arrives", async key => {
  const state = await serve();
  state.images = [{ ...old, entity_key: key }, current];
  if (key === "player_main") state.selected = old.image_id;
  open("d".repeat(32));
  await portraits.getState().loadPlayerImages(game);
  const pending = portraits.getState().selectPlayerImage(old.image_id);
  await waitFor(() => expect(state.release).toBeDefined());
  state.images = [archive, current];
  state.holdSelection = true;
  state.selected = archive.image_id;
  const read = portraits.getState().loadPlayerImages(game);
  await waitFor(() => expect(state.finishSelection).toBeDefined());
  state.release?.();
  await pending;
  expect(portraits.getState().playerImages.map(row => row.image_id)).toEqual([current.image_id]);
  expect(portraits.getState().selectedImageId).toBe(key === "player_main" ? null : current.image_id);
  state.finishSelection?.();
  await read;
  expect(portraits.getState().selectedImageId).toBe(current.image_id);
  expect(state.writes).toHaveLength(1);
});
