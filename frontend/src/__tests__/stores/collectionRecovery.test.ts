import { jsonResponse, errorResponse } from "@/__tests__/helpers/fetch";
import { useCollectionStore as store } from "@/stores/useCollectionStore";

function person(name: string, url: string | null = null) {
  return {
    name, role: "旧友", description: "", affinity: 55, age: null, gender: null, occupation: null,
    personality_traits: [], image_url: url, image_generated: !!url, description_generated: true, can_delete: true,
  };
}

const details = (characters = [person("甲"), person("乙")], extra = {}) =>
  jsonResponse({ game_id: 13, characters, items: [], landmarks: [], ...extra });
const running = { job_id: "draw-13", name: "甲", entity_type: "character", redraw: false, status: "running" };
const success = jsonResponse({ ...running, status: "succeeded", image_id: 5 });
const accepted = jsonResponse({ success: true, data: { job_id: running.job_id } }, 202);
const request = jest.fn();

beforeEach(() => {
  jest.useFakeTimers();
  store.setState(store.getInitialState(), true);
  request.mockReset();
  global.fetch = (url, init) => url === "/api/client-log"
    ? Promise.resolve(jsonResponse({ ok: true }))
    : request(url, init);
});

afterEach(() => { jest.useRealTimers(); });

it("follows the accepted job while another character can be deleted", async () => {
  store.setState({ characters: [person("甲"), person("乙")] });
  request.mockResolvedValueOnce(accepted)
    .mockResolvedValueOnce(jsonResponse(running))
    .mockResolvedValueOnce(jsonResponse({ success: true }))
    .mockResolvedValueOnce(details([person("甲")], { pending_images: [running] }))
    .mockResolvedValueOnce(success)
    .mockResolvedValueOnce(details([person("甲", "/new.jpg")]));
  const image = store.getState().generateCharacterImage(13, "甲");
  await jest.advanceTimersByTimeAsync(0);
  expect(store.getState().generatingImageFor).toBe("甲");
  const duplicate = store.getState().generateCharacterImage(13, "甲");
  expect(await store.getState().deleteCharacter(13, "乙")).toBe(true);
  await jest.advanceTimersByTimeAsync(4000);
  await Promise.all([image, duplicate]);
  expect(request.mock.calls.filter(([, init]) => init.method === "POST")).toHaveLength(1);
  expect(request.mock.calls[0][1].headers.Prefer).toBe("respond-async");
  expect(store.getState().characters).toEqual([person("甲", "/new.jpg")]);
  expect(store.getState().error).toBeNull();
});

it("recovers a lost submission response with the same operation ID and no second POST", async () => {
  request.mockRejectedValueOnce(new TypeError("Load failed"))
    .mockResolvedValueOnce(success)
    .mockResolvedValueOnce(details([person("甲", "/new.jpg")]));
  const image = store.getState().generateCharacterImage(13, "甲");
  await jest.advanceTimersByTimeAsync(4000);
  await image;
  const id = request.mock.calls[0][1].headers["X-Operation-ID"];
  expect(id).toBeTruthy();
  expect(request.mock.calls[1][0]).toBe("/api/collection/13/image-jobs/" + id);
  expect(store.getState().characters[0].image_url).toBe("/new.jpg");
  expect(store.getState().error).toBeNull();
});

it("resumes a pending image when reopening the collection", async () => {
  request.mockResolvedValueOnce(details([person("甲")], { pending_images: [running] }))
    .mockResolvedValueOnce(success)
    .mockResolvedValueOnce(details([person("甲", "/restored.jpg")]));
  await store.getState().fetchCollection(13);
  await jest.advanceTimersByTimeAsync(4000);
  expect(store.getState().characters[0].image_url).toBe("/restored.jpg");
  expect(request.mock.calls.every(([, init]) => !init.method || init.method === "GET")).toBe(true);
});

it.each(["deleteCharacter", "deleteItem", "deleteLandmark"] as const)(
  "%s reconciles an ambiguous result without sending another DELETE", async action => {
    request.mockRejectedValueOnce(new TypeError("Load failed")).mockResolvedValue(details([]));
    const removal = store.getState()[action](13, "乙");
    await jest.advanceTimersByTimeAsync(4000);
    expect(await removal).toBe(true);
    expect(request.mock.calls.map(([, init]) => init.method ?? "GET")).toEqual(["DELETE", "GET"]);
    expect(store.getState().error).toBeNull();
  },
);

it("does not claim success if the list still contains the character", async () => {
  request.mockRejectedValueOnce(new TypeError("Load failed")).mockResolvedValue(details());
  const deletion = store.getState().deleteCharacter(13, "甲");
  await jest.advanceTimersByTimeAsync(4000);
  expect(await deletion).toBe(false);
  expect(store.getState().error).toMatch(/确认.*删除|删除.*确认/);
  expect(store.getState().characters[0].name).toBe("甲");
});

it("ignores stale lists and does not reopen a detail closed during refresh", async () => {
  let complete!: (response: Response) => void;
  store.setState({ characters: [person("甲"), person("乙")], selectedCharacter: person("甲") });
  request.mockReturnValueOnce(new Promise(resolve => { complete = resolve; }))
    .mockResolvedValueOnce(details([person("甲", "/new.jpg")]));
  const old = store.getState().fetchCollection(13, true);
  store.getState().clearSelection();
  await store.getState().fetchCollection(13, true);
  complete(details());
  await old;
  expect(store.getState().characters).toEqual([person("甲", "/new.jpg")]);
  expect(store.getState().selectedCharacter).toBeNull();
});

it("does not merge a previous game's portrait or apply its late response", async () => {
  let complete!: (response: Response) => void;
  request.mockResolvedValueOnce(details([person("甲", "/old.jpg")]))
    .mockReturnValueOnce(new Promise(resolve => { complete = resolve; }))
    .mockResolvedValueOnce(details([person("甲")], { game_id: 14 }));
  await store.getState().fetchCollection(13, true);
  const old = store.getState().fetchCollection(13, true);
  await store.getState().fetchCollection(14, true);
  complete(details([person("乙")]));
  await old;
  expect(store.getState().characters).toEqual([person("甲")]);
});

it("preserves the failed batch reason after refreshing partial results", async () => {
  request.mockResolvedValueOnce(errorResponse(400, "图片未通过审核")).mockResolvedValueOnce(details());
  store.setState({ landmarks: [{
    name: "旧桥", image_generated: false, image_url: null, description: "", category: "other",
    importance: "normal", first_appear_week: 1, last_appear_week: 1, appear_count: 1,
    context: "", is_key_location: false, metadata: {},
  }] });
  await store.getState().batchGenerateLandmarkImages(13);
  expect(store.getState().error).toContain("图片未通过审核");
});

it.each(["createCharacter", "generateCharacterDescription", "recognizeEntities"] as const)(
  "%s cannot switch the reader back to an earlier save", async action => {
    let complete!: (response: Response) => void;
    request.mockReturnValueOnce(new Promise(resolve => { complete = resolve; }))
      .mockResolvedValueOnce(details([person("新存档")], { game_id: 14 }))
      .mockResolvedValue(details([person("旧存档")]));
    const before = action === "recognizeEntities" ? store.getState()[action](13) :
      store.getState()[action](13, "甲");
    await store.getState().fetchCollection(14, true);
    complete(jsonResponse({ success: true, characters: [person("旧存档")], items: [], landmarks: [] }));
    await before;
    expect(store.getState().gameId).toBe(14);
    expect(store.getState().characters).toEqual([person("新存档")]);
    expect(store.getState().recognizedEntities).toBeNull();
    expect(request).toHaveBeenCalledTimes(2);
  },
);

it("does not confirm deletion from a malformed list", async () => {
  request.mockRejectedValueOnce(new TypeError("Load failed")).mockResolvedValueOnce(jsonResponse({}));
  const deletion = store.getState().deleteCharacter(13, "甲");
  await jest.advanceTimersByTimeAsync(4000);
  expect(await deletion).toBe(false);
  expect(store.getState().error).toContain("确认删除");
});

it("only shows entities that the server accepted, once, before the list arrives", async () => {
  const recognized = (name: string) => ({
    name, description: "人物", category: "person", importance: "normal" as const,
    appear_count: 1, appear_contexts: [],
  });
  request.mockResolvedValueOnce(jsonResponse({ added_characters: ["甲"], added_items: [], added_landmarks: [] }))
    .mockReturnValueOnce(new Promise(() => {}));
  await store.getState().addRecognizedEntities(13, {
    characters: [recognized("甲"), recognized("甲"), recognized("乙")], items: [], landmarks: [],
  });
  expect(store.getState().characters.map(person => person.name)).toEqual(["甲"]);
});

it("marks automatic imports separately so they cannot undo a deletion", async () => {
  request.mockResolvedValueOnce(jsonResponse({ characters: [{ name: "甲", appear_contexts: [] }], items: [], landmarks: [] }))
    .mockResolvedValueOnce(jsonResponse({ added_characters: [], added_items: [], added_landmarks: [] }))
    .mockResolvedValueOnce(details([]));
  await store.getState().autoCollectRecognizedEntities(13);
  expect(JSON.parse(request.mock.calls[1][1].body).automatic).toBe(true);
});

it("stops polling malformed receipts and never retries the paid request", async () => {
  request.mockResolvedValueOnce(accepted)
    .mockResolvedValueOnce(jsonResponse({})).mockResolvedValueOnce(jsonResponse({}))
    .mockResolvedValueOnce(jsonResponse({})).mockResolvedValue(details());
  void store.getState().generateCharacterImage(13, "甲");
  await jest.advanceTimersByTimeAsync(9000);
  expect(store.getState().generatingImageFor).toBeNull();
  expect(store.getState().error).toContain("确认图片进度");
  expect(request.mock.calls.filter(([, init]) => init.method === "POST")).toHaveLength(1);
});

it("recovers a lost creation response without adding a person twice", async () => {
  request.mockRejectedValueOnce(new TypeError("Load failed")).mockResolvedValueOnce(details());
  const create = store.getState().createCharacter(13, "甲");
  await jest.advanceTimersByTimeAsync(4000);
  expect(await create).toBe(true);
  expect(request.mock.calls.map(([, init]) => init.method ?? "GET")).toEqual(["POST", "GET"]);
  expect(store.getState().characters[0].name).toBe("甲");
});

it("finds the existing job when a deduplicated submission loses its response", async () => {
  request.mockRejectedValueOnce(new TypeError("Load failed"))
    .mockResolvedValueOnce(errorResponse(404)).mockResolvedValueOnce(errorResponse(404))
    .mockResolvedValueOnce(errorResponse(404))
    .mockResolvedValueOnce(details([person("甲")], { pending_images: [running] }))
    .mockResolvedValueOnce(success)
    .mockResolvedValueOnce(details([person("甲", "/restored.jpg")]));
  const image = store.getState().generateCharacterImage(13, "甲");
  await jest.advanceTimersByTimeAsync(12000);
  await image;
  expect(request.mock.calls.filter(([, init]) => init.method === "POST")).toHaveLength(1);
  expect(request.mock.calls[5]?.[0]).toBe("/api/collection/13/image-jobs/draw-13");
  expect(store.getState().characters[0].image_url).toBe("/restored.jpg");
  expect(store.getState().error).toBeNull();
});

it("does not hide a portrait failure when deleting a different character", async () => {
  let finishDelete!: (response: Response) => void;
  request.mockResolvedValueOnce(accepted)
    .mockResolvedValueOnce(jsonResponse(running))
    .mockReturnValueOnce(new Promise(resolve => { finishDelete = resolve; }))
    .mockResolvedValueOnce(jsonResponse({ ...running, status: "failed", error_message: "图片未通过审核" }))
    .mockResolvedValueOnce(details([person("甲")]));
  const image = store.getState().generateCharacterImage(13, "甲");
  await jest.advanceTimersByTimeAsync(0);
  const remove = store.getState().deleteCharacter(13, "乙");
  await jest.advanceTimersByTimeAsync(3000);
  await image;
  finishDelete(jsonResponse({ success: true }));
  expect(await remove).toBe(true);
  expect(store.getState()).toMatchObject({
    errorTarget: { type: "character", name: "甲" }, error: "图片未通过审核",
  });
});

it.each(["save_branch_superseded", "story_origin_superseded"])(
  "drops old progress and cached images after %s, then accepts a fresh render", async code => {
    request.mockResolvedValueOnce(details([person("甲", "/old.jpg")]))
      .mockResolvedValueOnce(accepted)
      .mockResolvedValueOnce(jsonResponse({ ...running, redraw: true, status: "cancelled", error_code: code }))
      .mockResolvedValueOnce(details([person("甲")]))
      .mockResolvedValueOnce(jsonResponse({ success: true, data: { job_id: "fresh" } }, 202))
      .mockResolvedValueOnce(jsonResponse({ ...running, job_id: "fresh", status: "succeeded" }))
      .mockResolvedValueOnce(details([person("甲", "/fresh.jpg")]));
    await store.getState().fetchCollection(13);
    store.getState().selectCharacter(store.getState().characters[0]);
    expect(await store.getState().regenerateCharacterImage(13, "甲", "戴帽子")).toBe(false);
    expect(store.getState().characters).toEqual([person("甲")]);
    expect(store.getState().selectedCharacter).toBeNull();
    expect(store.getState().imageTasks).toEqual([]);
    expect(store.getState().error).toBeNull();
    await store.getState().generateCharacterImage(13, "甲");
    expect(store.getState().characters[0].image_url).toBe("/fresh.jpg");
  },
);
