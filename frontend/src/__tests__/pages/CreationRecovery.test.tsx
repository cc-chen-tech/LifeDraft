import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import CreatePage from "@/app/create/page";
import api from "@/lib/api";
import { useGameStore } from "@/stores/useGameStore";
import { useImageStore } from "@/stores/useImageStore";

const mockPush = jest.fn();
jest.mock("next/navigation", () => ({ useRouter: () => ({ push: mockPush }) }));

const origin = {
  revision: 1, start_date: "2026-08-13", starting_age: 28,
  era_description: "江南小镇", life_stage_description: "辞职回乡", world_context: "老街",
};
const gender = { gender: "男", gender_description: "钟表修理师" };
const world = { world_description: "河边的修表铺" };
const details = {
  family: { family_description: "父亲开过修表铺" },
  relationships: { relationships_description: "老朋友" },
  traits: { personality: "谨慎" },
};

function openStep(step: number, settings: Record<string, unknown>, gameId?: number) {
  const store = useGameStore.getState();
  store.resetCreation();
  store.setPlayerName("陈澄");
  store.replaceCharacterSettings({ story_origin: origin, ...settings });
  if (gameId) store.setGameSession(gameId, String(gameId));
  store.setCreationStep(step);
  render(<CreatePage />);
}

function click(name: string) {
  fireEvent.click(screen.getByRole("button", { name }));
}

beforeEach(() => {
  mockPush.mockReset();
  useImageStore.getState().clearCache();
  jest.spyOn(useImageStore.getState(), "loadPlayerImages").mockResolvedValue();
  jest.spyOn(useImageStore.getState(), "refreshPortraitImageJob").mockResolvedValue();
});

afterEach(() => {
  jest.restoreAllMocks();
  jest.useRealTimers();
});

it("keeps the world draft separate from the accepted gender after a header jump", async () => {
  const request = jest.spyOn(api.character, "generateSetting").mockResolvedValue(world);
  openStep(2, { gender });
  expect(await screen.findByText(world.world_description)).toBeVisible();
  fireEvent.change(screen.getByLabelText("世界观修改意见"), { target: { value: "老街" } });
  click("前往性别");
  expect(screen.getByText(gender.gender_description)).toBeVisible();
  expect(screen.getByLabelText("性别修改意见")).toHaveValue("");
  expect(screen.queryByText("刚刚生成")).not.toBeInTheDocument();
  click("下一步");
  expect(screen.getByText(world.world_description)).toBeVisible();
  expect(useGameStore.getState().characterSettings.gender).toEqual(gender);
  expect(request).toHaveBeenCalledTimes(1);
});

it("accepts a direct gender choice while the model is pending and ignores its late reply", async () => {
  let finish!: (data: Record<string, unknown>) => void;
  const request = jest.spyOn(api.character, "generateSetting")
    .mockImplementationOnce(() => new Promise(resolve => { finish = resolve; }))
    .mockResolvedValue(world);
  openStep(1, {});
  click("女");
  click("下一步");
  expect(await screen.findByText(world.world_description)).toBeVisible();
  await act(async () => finish(gender));
  expect(request).toHaveBeenCalledTimes(2);
  expect(request.mock.calls[1][0].previous_settings?.gender).toMatchObject({ gender: "女" });
  expect(screen.getByText(world.world_description)).toBeVisible();
});

it("invalidates the old world when the player changes gender", async () => {
  const request = jest.spyOn(api.character, "generateSetting").mockResolvedValue(world);
  openStep(2, { gender, world: { world_description: "旧世界" } });
  click("上一步");
  click("女");
  click("下一步");
  expect(await screen.findByText(world.world_description)).toBeVisible();
  expect(request.mock.calls[0][0].previous_settings).not.toHaveProperty("world");
});

it("prevents accepting a stale origin after a name change", async () => {
  jest.spyOn(api.character, "generateStoryOrigin").mockResolvedValue({ ...origin, world_context: "新城" });
  openStep(0, { gender, world });
  fireEvent.change(screen.getByPlaceholderText("输入你的角色名"), { target: { value: "沈知夏" } });
  expect(screen.getByRole("button", { name: "下一步" })).toBeDisabled();
  expect(await screen.findByText("新城")).toBeVisible();
  click("下一步");
  expect(useGameStore.getState().characterSettings).not.toHaveProperty("world");
});

it("never marks a pending character complete on a timer and retains completed work on retry", async () => {
  jest.useFakeTimers();
  let reject!: (error: Error) => void;
  const request = jest.spyOn(api.character, "generateSetting")
    .mockImplementationOnce(() => new Promise((_, fail) => { reject = fail; }))
    .mockResolvedValue(details.traits);
  openStep(3, { gender, world, family: details.family, relationships: details.relationships }, 88);
  click("继续生成角色");
  expect(screen.getByText("已完成 2/3 项设定")).toBeVisible();
  click("返回查看形象，继续后台生成");
  click("继续生成角色");
  expect(request).toHaveBeenCalledTimes(1);
  await act(async () => { jest.advanceTimersByTime(61000); });
  expect(screen.queryByRole("button", { name: "开始游戏" })).not.toBeInTheDocument();
  await act(async () => reject(Object.assign(new Error("invalid"), { status: 422 })));
  click("重试生成缺失设定");
  expect(await screen.findByRole("button", { name: "开始游戏" })).toBeEnabled();
  expect(request.mock.calls.map(([input]) => input.setting_type)).toEqual(["traits", "traits"]);
});

it("blocks a failed patch, retains the character and allows retry", async () => {
  const patch = jest.spyOn(api.games, "patchCharacterSettings")
    .mockRejectedValueOnce(new Error("save failed"))
    .mockResolvedValue({ success: true, message: "ok" });
  const load = jest.spyOn(api.games, "load").mockResolvedValue({} as never);
  jest.spyOn(api.presets, "create").mockResolvedValue({} as never);
  openStep(3, { gender, world, ...details }, 88);
  click("开始游戏");
  expect(await screen.findByText(/角色设定保存失败/)).toBeVisible();
  expect(load).not.toHaveBeenCalled();
  expect(mockPush).not.toHaveBeenCalled();
  click("开始游戏");
  await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/play"));
  expect(patch).toHaveBeenCalledTimes(2);
});

it("discards old background responses and resets the saved portrait after a changed gender", async () => {
  let finishOld!: (data: Record<string, unknown>) => void;
  const newOrigin = { ...origin, revision: 2 };
  const rebase = jest.spyOn(api.games, "replaceStoryOrigin").mockResolvedValue({
    success: true,
    story_origin: newOrigin,
    character_settings: { story_origin: newOrigin, gender },
    timeline: {} as never,
  });
  const patch = jest.spyOn(api.games, "patchCharacterSettings").mockResolvedValue({ success: true, message: "ok" });
  const enqueue = jest.spyOn(useImageStore.getState(), "enqueuePortraitCandidates").mockResolvedValue();
  const request = jest.spyOn(api.character, "generateSetting")
    .mockImplementationOnce(() => new Promise(resolve => { finishOld = resolve; }))
    .mockResolvedValueOnce({ world_description: "新铺面" })
    .mockImplementation(() => new Promise(() => {}));
  openStep(3, { gender, world }, 88);
  expect(request.mock.calls[0][0].setting_type).toBe("family");
  click("前往性别");
  click("女");
  click("下一步");
  expect(await screen.findByText("新铺面")).toBeVisible();
  expect(rebase).toHaveBeenCalledWith(88, { expected_revision: 1, story_origin: origin });
  click("下一步");
  await waitFor(() => expect(enqueue).toHaveBeenCalledWith(88, "initial"));
  expect(patch).toHaveBeenCalledWith(88, expect.objectContaining({
    gender: expect.objectContaining({ gender: "女" }),
    world: { world_description: "新铺面" },
    story_origin: newOrigin,
  }), expect.objectContaining({ player_name: "陈澄" }));
  await act(async () => finishOld({ family_description: "旧家庭" }));
  expect(useGameStore.getState().characterSettings).not.toHaveProperty("family");
  expect(request).toHaveBeenCalledTimes(3);
});

it("keeps a failed world save available for retry without creating another draft", async () => {
  const request = jest.spyOn(api.character, "generateSetting").mockResolvedValue(world);
  const create = jest.spyOn(api.games, "create")
    .mockRejectedValueOnce(new Error("offline"))
    .mockResolvedValueOnce({ game_id: 89 } as never);
  const enqueue = jest.spyOn(useImageStore.getState(), "enqueuePortraitCandidates").mockResolvedValue();
  openStep(2, { gender });
  expect(await screen.findByText(world.world_description)).toBeVisible();
  click("下一步");
  expect(await screen.findByText("创建游戏失败，请重试")).toBeVisible();
  expect(screen.getByText(world.world_description)).toBeVisible();
  expect(request).toHaveBeenCalledTimes(1);
  click("下一步");
  await waitFor(() => expect(enqueue).toHaveBeenCalledWith(89, "initial"));
  expect(create).toHaveBeenCalledTimes(2);
  expect(useGameStore.getState().characterSettings.world).toEqual(world);
});

it.each(["missing", "late", "played"])("starts an independent game for a %s previous draft", async (mode) => {
  let finish!: (value: null) => void;
  const lookup = jest.spyOn(api.images, "getPortraitCandidates");
  if (mode === "late") lookup.mockImplementation(() => new Promise(resolve => { finish = resolve; }));
  else lookup.mockResolvedValue(mode === "missing" ? null : { game_id: 72, origin_revision: 1 } as never);
  jest.spyOn(api.games, "load").mockResolvedValue({
    game_id: 72,
    player_state: {
      player_name: "旧角色",
      character_settings: { story_origin: origin, gender, world, ...details },
      timeline: { day_index: 1 },
    },
  } as never);
  const patch = jest.spyOn(api.games, "patchCharacterSettings");
  const rebase = jest.spyOn(api.games, "replaceStoryOrigin");
  const create = jest.spyOn(api.games, "create").mockResolvedValue({ game_id: 90 } as never);
  jest.spyOn(useImageStore.getState(), "enqueuePortraitCandidates").mockResolvedValue();
  jest.spyOn(api.character, "generateStoryOrigin").mockResolvedValue(origin);
  jest.spyOn(api.character, "generateSetting")
    .mockResolvedValueOnce(gender).mockResolvedValueOnce(world)
    .mockImplementation(() => new Promise(() => {}));

  const store = useGameStore.getState();
  store.resetCreation();
  store.setGameSession(72, "72");
  render(<CreatePage />);
  await act(async () => {});
  fireEvent.change(screen.getByPlaceholderText("描述你希望的人生方向..."), { target: { value: "独立开店" } });
  fireEvent.change(screen.getByPlaceholderText("输入你的角色名"), { target: { value: "陈澄" } });
  if (mode === "late") await act(async () => finish(null));
  expect(useGameStore.getState().gameId).toBeNull();
  expect(await screen.findByText(origin.world_context)).toBeVisible();
  click("下一步");
  expect(await screen.findByText(gender.gender_description)).toBeVisible();
  click("下一步");
  expect(await screen.findByText(world.world_description)).toBeVisible();
  click("下一步");
  await waitFor(() => expect(useGameStore.getState().gameId).toBe(90));
  expect(create).toHaveBeenCalledWith(expect.objectContaining({ player_name: "陈澄", life_vision: "独立开店" }));
  expect(rebase).not.toHaveBeenCalled();
  expect(patch).not.toHaveBeenCalled();
});
