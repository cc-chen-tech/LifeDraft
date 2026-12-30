import { EventEmitter, once } from "node:events";
import { createServer } from "node:http";
import { startLoopback } from "@/__tests__/helpers/loopback";
import { useImageStore } from "@/stores/useImageStore";

const old = { game_id: 7, image_id: 1, image_url: "/old.png", entity_key: "player_gallery" };
const current = { game_id: 7, image_id: 2, image_url: "/new.png", entity_key: "player_main" };

afterEach(() => useImageStore.getState().clearCache());

it("keeps the gallery out of first-image defaults, including the last remaining portrait", () => {
  useImageStore.getState().setPlayerImages([old, current]);
  expect(useImageStore.getState().playerImages).toEqual([current]);
  expect(useImageStore.getState().playerImage).toEqual(current);
  useImageStore.getState().setPlayerImages([old]);
  expect(useImageStore.getState().playerImages).toEqual([]);
  expect(useImageStore.getState().playerImage).not.toEqual(old);
});

it("does not restore an earlier selection when the same ID now has gallery access only", () => {
  const earlier = { ...old, entity_key: "player_main" };
  useImageStore.getState().setPlayerImage(earlier);
  useImageStore.getState().setPlayerImages([old]);
  expect(useImageStore.getState().selectedImageId).toBeNull();
  expect(useImageStore.getState().playerImage).toBeNull();
});

it.each(["older first", "newer first", "delayed choice"])("keeps the last confirmed portrait with %s", async order => {
  const store = useImageStore.getState;
  const writes: number[] = [];
  let selection: number | null = order === "delayed choice" ? current.image_id : null;
  let images = selection ? [old, current] : [{ ...old, entity_key: "player_main" }];
  const hold = new EventEmitter();
  const server = createServer(async (req, res) => {
    res.setHeader("content-type", "application/json");
    if (req.url?.includes("/selection")) {
      if (req.method === "PUT") {
        let body = "";
        for await (const chunk of req) body += chunk;
        const key = JSON.parse(body).image_id;
        selection = key;
        writes.push(key);
      }
      const answer = JSON.stringify(selection ? { game_id: 7, image_id: selection } : null);
      if (!hold.emit("reading", () => res.end(answer))) res.end(answer);
    } else {
      res.end(JSON.stringify(req.url?.includes("/candidates") ? null : { images }));
    }
  });
  const stop = await startLoopback(server);
  async function pending(task: () => Promise<void>) {
    const reading = once(hold, "reading");
    const request = task();
    const [release] = await reading;
    return async () => { release(); await request; };
  }
  const load = () => store().loadPlayerImages(7);
  try {
    if (order === "delayed choice") {
      await load();
      const finish = await pending(() => store().selectPlayerImage(old.image_id));
      await store().selectPlayerImage(current.image_id);
      await finish();
      expect(writes).toEqual([old.image_id, current.image_id]);
      expect(store().selectedImageId).toBe(current.image_id);
    } else {
      const first = await pending(load);
      images = [old];
      const second = await pending(load);
      const [early, late] = order === "older first" ? [first, second] : [second, first];
      await early();
      await late();
      expect(store().selectedImageId).toBeNull();
      expect(store().playerImage).toBeNull();
    }
    expect(store().galleryPortraits.map(image => image.image_id)).toEqual([old.image_id]);
    expect(store().playerImages.some(image => image.image_id === old.image_id)).toBe(false);
  } finally {
    await stop();
  }
});

it("never makes a view-only row a default, even through legacy setters", () => {
  const archive = { ...old, entity_key: "player_gallery_view_only" };
  const store = useImageStore.getState;
  store().setPlayerImage(archive);
  expect(store().playerImage).toBeNull();
  expect(store().selectedImageId).toBeNull();
  // Even a conflicting duplicate must not expose a second, selectable copy.
  store().setPlayerImages([archive, old, current]);
  expect(store().galleryPortraits).toEqual([archive]);
  expect(store().playerImages).toEqual([current]);
  expect(store().playerImage).toEqual(current);
});
