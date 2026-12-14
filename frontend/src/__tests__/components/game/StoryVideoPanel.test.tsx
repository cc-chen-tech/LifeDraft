import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { StoryVideoPanel } from "@/components/game/StoryVideoPanel";
import { storyVideoApi } from "@/lib/api";
import type { components } from "@/types/api-generated";

jest.mock("@/lib/api", () => ({
  storyVideoApi: { get: jest.fn(), create: jest.fn() },
}));

type VideoState = components["schemas"]["StoryVideoResponse"];
const get = jest.mocked(storyVideoApi.get);
const create = jest.mocked(storyVideoApi.create);
const beforeMidnight = new Date("2026-12-13T15:59:50Z");
const available: VideoState = { member: true, enabled: true, daily_limit_reached: false };
const exhausted: VideoState = {
  ...available,
  daily_limit_reached: true,
  job: { event_id: "old-scene", revision: 1, story_date: "1900-01-01", status: "ready" },
};
const panel = (eventId = "new-scene", revision = 2, gameId = 1) => (
  <StoryVideoPanel gameId={gameId} eventId={eventId} revision={revision} />
);
const button = () => screen.queryByRole("button", { name: "生成故事短片" });
const settle = async () => { await act(async () => {}); };
const advance = async (ms: number) => {
  await act(async () => { await jest.advanceTimersByTimeAsync(ms); });
};

describe("StoryVideoPanel Beijing daily quota", () => {
  beforeEach(() => {
    jest.useFakeTimers();
    jest.setSystemTime(beforeMidnight);
    jest.resetAllMocks();
  });

  afterEach(() => {
    cleanup();
    jest.useRealTimers();
  });

  it("refreshes exactly at Beijing midnight and allows a new scene without reload", async () => {
    get.mockResolvedValueOnce(exhausted).mockResolvedValueOnce({ ...exhausted, daily_limit_reached: false });
    render(panel());
    await settle();
    expect(screen.getByText(/今日生成额度已用完/)).toBeInTheDocument();
    expect(button()).not.toBeInTheDocument();
    await advance(9_999);
    expect(get).toHaveBeenCalledTimes(1);
    await advance(1);
    expect(get).toHaveBeenCalledTimes(2);
    expect(button()).toBeEnabled();
    expect(screen.queryByText(/今日生成额度已用完/)).not.toBeInTheDocument();
    expect(create).not.toHaveBeenCalled();
    await advance(24 * 60 * 60 * 1000);
    expect(get).toHaveBeenCalledTimes(2);
  });

  it("checks again once if a fast device clock reaches midnight before the server", async () => {
    const serverReset = beforeMidnight.getTime() + 10_000;
    get.mockImplementation(async () => (Date.now() - 1_000 < serverReset ? exhausted : available));
    render(panel());
    await settle();
    await advance(10_000);
    expect(get).toHaveBeenCalledTimes(2);
    expect(button()).not.toBeInTheDocument();
    await advance(29_999);
    expect(get).toHaveBeenCalledTimes(2);
    await advance(1);
    expect(button()).toBeEnabled();
    expect(get).toHaveBeenCalledTimes(3);
    expect(create).not.toHaveBeenCalled();
  });

  it("keeps the limit if the new day's quota was already used and stops retrying", async () => {
    get.mockResolvedValue(exhausted);
    render(panel());
    await settle();
    await advance(10_000);
    await advance(30_000);
    expect(get).toHaveBeenCalledTimes(3);
    await advance(12 * 60 * 60 * 1000);
    expect(get).toHaveBeenCalledTimes(3);
    expect(button()).not.toBeInTheDocument();
  });

  it("catches up when a suspended tab becomes visible without a window focus event", async () => {
    get.mockResolvedValueOnce(exhausted).mockResolvedValueOnce(available);
    render(panel());
    await settle();
    jest.setSystemTime(new Date("2026-12-13T16:01:00Z"));
    await act(async () => { fireEvent(document, new Event("visibilitychange")); });
    expect(button()).toBeEnabled();
    await advance(10_000);
    expect(get).toHaveBeenCalledTimes(2);
  });

  it("keeps a previously generated scene blocked after the quota resets", async () => {
    get.mockResolvedValueOnce(exhausted).mockResolvedValueOnce({ ...exhausted, daily_limit_reached: false });
    const view = render(panel("old-scene", 1));
    await settle();
    await advance(10_000);
    expect(get).toHaveBeenCalledTimes(2);
    expect(button()).not.toBeInTheDocument();
    view.rerender(panel());
    expect(button()).toBeEnabled();
  });

  it("revalidates an overdue quota when the page regains focus without duplicate requests", async () => {
    get.mockResolvedValueOnce(exhausted).mockResolvedValueOnce(available);
    render(panel());
    await settle();
    // Move wall time without firing timers, as after a suspended tab.
    jest.setSystemTime(new Date("2026-12-13T16:01:00Z"));
    await act(async () => {
      fireEvent.focus(window);
      fireEvent.focus(window);
    });
    expect(button()).toBeEnabled();
    await advance(10_000);
    expect(get).toHaveBeenCalledTimes(2);
  });

  it("does not skip midnight when a pre-midnight GET completes after midnight", async () => {
    let resolve!: (state: VideoState) => void;
    get.mockImplementationOnce(() => new Promise<VideoState>((done) => { resolve = done; }))
      .mockResolvedValueOnce(available);
    render(panel());
    await advance(10_000);
    await act(async () => { resolve(exhausted); });
    await advance(1);
    expect(get).toHaveBeenCalledTimes(2);
    expect(button()).toBeEnabled();
  });

  it("does not poll on a failed midnight request and retries on return", async () => {
    get.mockResolvedValueOnce(exhausted).mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(available);
    render(panel());
    await settle();
    await advance(10_000);
    await advance(60_000);
    expect(get).toHaveBeenCalledTimes(2);
    expect(button()).not.toBeInTheDocument();
    await act(async () => { fireEvent.focus(window); });
    expect(get).toHaveBeenCalledTimes(3);
    expect(button()).toBeEnabled();
  });

  it.each([
    { ...exhausted, member: false, enabled: false, job: null },
    { ...exhausted, enabled: false, job: null },
  ])("does not schedule quota checks for inaccessible video state (%j)", async (state) => {
    get.mockResolvedValue(state);
    render(panel());
    await settle();
    await advance(24 * 60 * 60 * 1000);
    expect(get).toHaveBeenCalledTimes(1);
    expect(button()).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "故事短片" })).not.toBeInTheDocument();
    expect(create).not.toHaveBeenCalled();
  });

  it("honors a feature flag or membership change in the midnight response", async () => {
    get.mockResolvedValueOnce(exhausted).mockResolvedValueOnce({
      member: false, enabled: false, daily_limit_reached: false,
    });
    render(panel());
    await settle();
    await advance(10_000);
    expect(button()).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "故事短片" })).not.toBeInTheDocument();
  });

  it("preserves active job polling without an extra midnight request", async () => {
    get.mockResolvedValueOnce({
      ...exhausted,
      job: { ...exhausted.job!, status: "processing" },
    }).mockResolvedValueOnce({ ...exhausted, daily_limit_reached: false });
    render(panel());
    await settle();
    await advance(10_000);
    expect(get).toHaveBeenCalledTimes(1);
    await advance(6_000);
    expect(get).toHaveBeenCalledTimes(2);
    expect(button()).toBeEnabled();
  });

  it("cancels the quota timer and aborts the old request on game change or unmount", async () => {
    get.mockResolvedValue(exhausted);
    const view = render(panel());
    await settle();
    const firstSignal = get.mock.calls[0][1];
    view.rerender(panel("new-scene", 2, 2));
    await settle();
    expect(firstSignal?.aborted).toBe(true);
    const secondSignal = get.mock.calls[1][1];
    view.unmount();
    expect(secondSignal?.aborted).toBe(true);
    await advance(10_000);
    await act(async () => { fireEvent.focus(window); });
    expect(get).toHaveBeenCalledTimes(2);
  });
});
