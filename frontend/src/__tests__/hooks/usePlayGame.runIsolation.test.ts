import { act, renderHook, waitFor } from "@testing-library/react";
import type { StreamCallbacks } from "@/lib/sse";
import { jsonResponse } from "@/__tests__/helpers/fetch";
import { useGameStore } from "@/stores/useGameStore";
import { useSessionStore } from "@/stores/useSessionStore";

function createDeferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((resolvePromise) => {
    resolve = resolvePromise;
  });
  return { promise, resolve };
}

const mockEventCallbacks: StreamCallbacks[] = [];
const mockChoiceCallbacks: StreamCallbacks[] = [];
const mockStreamGameEvent = jest.fn((_gameId: number, callbacks: StreamCallbacks) => {
  mockEventCallbacks.push(callbacks);
  return new Promise<void>(() => undefined);
});
const mockStreamChoice = jest.fn((_gameId: number, _option: number, callbacks: StreamCallbacks) => {
  mockChoiceCallbacks.push(callbacks);
  return new Promise<void>(() => undefined);
});

jest.mock("next/navigation", () => ({
  useRouter: () => ({ push: jest.fn(), replace: jest.fn() }),
}));

jest.mock("@/lib/sse", () => ({
  ...jest.requireActual("@/lib/sse"),
  streamGameEvent: (...args: [number, StreamCallbacks]) => mockStreamGameEvent(...args),
  streamChoice: (...args: [number, number, StreamCallbacks]) => mockStreamChoice(...args),
}));

import { usePlayGame } from "@/hooks/usePlayGame";

const realSyncState = useGameStore.getState().syncState;

describe("usePlayGame shared gameplay run", () => {
  beforeEach(() => {
    jest.clearAllMocks();
    mockEventCallbacks.length = 0;
    mockChoiceCallbacks.length = 0;
    useGameStore.getState().resetGame();
    useSessionStore.setState({ gameId: 9 });
    useGameStore.setState({
      gameId: 9,
      storyText: "event base",
      currentEvent: null,
      roundInfo: { current_round: 1 },
      syncState: jest.fn(() => new Promise<void>(() => undefined)),
      generateRoundSceneImage: jest.fn().mockResolvedValue(undefined),
      syncPlayerState: jest.fn().mockResolvedValue(undefined),
      fetchRoundSceneImage: jest.fn().mockResolvedValue(undefined),
      fetchAllRoundSceneImages: jest.fn().mockResolvedValue(undefined),
    } as never);
  });

  it("restores a failed third day with details and retries only the story", async () => {
    const failure = {
      code: "RETRY_EXHAUSTED", attempts_used: 2, operation_id: "op-third",
      summary: "故事生成未能完成", detail: "当天人物没有出现。", retryable: true,
    };
    useSessionStore.setState({ playerState: {
      timeline: { version: 2, day_index: 2, current_date: "2026-08-15" },
      day_history: [{ day_index: 1, choice: "去店铺" }],
      resume_view: { phase: "failed", error: "provider secret", failure },
    } } as never);
    useGameStore.setState({ syncState: jest.fn().mockResolvedValue(undefined) });
    const { result } = renderHook(() => usePlayGame());
    await waitFor(() => expect(result.current.phase).toBe("error"));
    expect(result.current.dailyGenerationCommand).toMatchObject({
      status: "failed", mode: "generate_missing", failure, attempt: 2, operationId: "op-third",
    });
    expect(mockStreamGameEvent).not.toHaveBeenCalled();
    act(() => { void result.current.handleDailyStoryAction(); });
    expect(result.current.dailyGenerationCommand.failure).toBeNull();
    expect(mockStreamGameEvent).toHaveBeenCalledTimes(1);
    expect(mockStreamChoice).not.toHaveBeenCalled();
    act(() => {
      mockEventCallbacks[0].onComplete?.({
        event_description: "第三天正文", event_id: "day:2", revision: 1, story_date: "2026-08-15",
        options: [{ text: "留下" }, { text: "出门" }],
      });
    });
    expect(result.current.phase).toBe("options");
    expect(result.current.dailyGenerationCommand.status).toBe("succeeded");
    expect(result.current.regenerationFailure).toBeNull();
  });

  it("leaves the previous success behind while syncing a saved choice after a retry", async () => {
    const sync = createDeferred<Response>();
    const today = { version: 2, day_index: 0, current_date: "2026-08-13" };
    const tomorrow = { version: 2, day_index: 1, current_date: "2026-08-14" };
    (global.fetch as jest.Mock).mockReturnValueOnce(sync.promise);
    useSessionStore.setState({ playerState: { timeline: today } } as never);
    const { result } = renderHook(() => usePlayGame());
    act(() => { void result.current.generateEvent(); });
    act(() => {
      mockEventCallbacks[0].onStatus?.({ phase: "retry" });
      mockEventCallbacks[0].onComplete?.({
        event_description: "第一天正文", event_id: "day:0", revision: 2, story_date: today.current_date,
        options: [{ text: "去菜场" }, { text: "去店铺" }],
      });
    });
    expect(result.current.dailyGenerationCommand.status).toBe("succeeded");
    act(() => { void result.current.handleChoice(1); });
    act(() => { mockChoiceCallbacks[0].onComplete?.({ next_timeline: tomorrow }); });
    expect(result.current.dailyGenerationCommand.status).toBe("starting");
    expect(result.current.playerState?.timeline).toEqual(tomorrow);
    expect(mockEventCallbacks).toHaveLength(1);
    await act(async () => {
      // A stale response may still describe the previous day.
      sync.resolve(jsonResponse({ player_state: { timeline: today } }));
    });
    expect(mockEventCallbacks).toHaveLength(2);
    act(() => {
      mockEventCallbacks[1].onComplete?.({
        event_description: "次日正文", event_id: "day:1", revision: 1, story_date: tomorrow.current_date,
        options: [{ text: "出门" }, { text: "留下" }],
      });
    });
    expect(result.current.phase).toBe("options");
    expect(result.current.storyText).toBe("次日正文");
    expect(result.current.playerState?.timeline).toEqual(tomorrow);
    expect(mockStreamChoice).toHaveBeenCalledTimes(1);
  });

  it("makes a new choice stale every callback owned by the pending event run", async () => {
    const { result, unmount } = renderHook(() => usePlayGame());
    await waitFor(() => expect(result.current.gameId).toBe(9));

    act(() => {
      void result.current.generateEvent();
    });
    await waitFor(() => expect(mockEventCallbacks).toHaveLength(1));

    act(() => {
      useGameStore.getState().setStoryText("choice base");
      useGameStore.getState().setCurrentEvent({
        story: "choice base",
        options: [{ text: "choose B" }],
      });
      result.current.setPhase("options");
    });
    // Submit from the render that actually displayed this option. The
    // previous render still belongs to the pending event with no choices.
    expect(result.current.currentEvent?.options?.[0]?.text).toBe("choose B");
    act(() => {
      void result.current.handleChoice(0);
    });
    await waitFor(() => expect(mockChoiceCallbacks).toHaveLength(1));
    const storyBeforeOldCallbacks = useGameStore.getState().storyText;

    await act(async () => {
      mockEventCallbacks[0].onStory?.("OLD event story");
      mockEventCallbacks[0].onStatus?.({ phase: "OLD status" });
      mockEventCallbacks[0].onEventId?.(99);
      mockEventCallbacks[0].onComplete?.({
        event_description: "OLD event complete",
        options: [{ text: "OLD option" }],
      });
      mockEventCallbacks[0].onError?.(new Error("network error"));
      await Promise.resolve();
    });

    expect(useGameStore.getState().storyText).toBe(storyBeforeOldCallbacks);
    expect(result.current.phase).toBe("choosing");
    expect(result.current.transport).toBe("active");

    act(() => {
      mockChoiceCallbacks[0].onStory?.("B continuation");
      mockChoiceCallbacks[0].onComplete?.({
        story_continuation: "B continuation",
        options: [{ text: "next" }],
        need_weekly_summary: false,
        game_over: false,
      });
    });

    expect(useGameStore.getState().storyText).toContain("B continuation");
    expect(result.current.phase).toBe("result");
    expect(result.current.transport).toBe("active");
    unmount();
  });

  it("does not let an initialization response overwrite stores after a gameplay run starts", async () => {
    const initialState = createDeferred<Response>();
    (global.fetch as jest.Mock).mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/games/9")) return initialState.promise;
      throw new Error(`Unexpected fetch: ${url}`);
    });
    useGameStore.setState({ syncState: realSyncState } as never);

    const { result, unmount } = renderHook(() => usePlayGame());
    await waitFor(() => expect(global.fetch).toHaveBeenCalledWith(
      expect.stringMatching(/\/games\/9$/),
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    ));

    act(() => {
      void result.current.generateEvent();
    });
    await waitFor(() => expect(mockStreamGameEvent).toHaveBeenCalledTimes(1));

    act(() => {
      useSessionStore.setState({
        gameId: 9,
        playerState: { player_name: "B player" },
        progress: { week: 8 },
        roundInfo: { week: 8, current_round: 2 },
      } as never);
      useGameStore.setState({
        gameId: 9,
        playerState: { player_name: "B player" },
        progress: { week: 8 },
        roundInfo: { week: 8, current_round: 2 },
        storyText: "B live story",
        currentEvent: null,
      } as never);
    });

    initialState.resolve(jsonResponse({
      player_state: { player_name: "STALE A player" },
      progress: { week: 1 },
      round_info: { week: 1, current_round: 0 },
      current_event: {
        event_description: "STALE A story",
        options: [{ text: "STALE A option" }],
      },
      constraint_level: "expert",
    }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(useSessionStore.getState().playerState).toEqual({ player_name: "B player" });
    expect(useGameStore.getState()).toEqual(expect.objectContaining({
      playerState: { player_name: "B player" },
      progress: { week: 8 },
      roundInfo: { week: 8, current_round: 2 },
      storyText: "B live story",
      currentEvent: null,
    }));
    expect(result.current.phase).toBe("generating");
    unmount();
  });
});
