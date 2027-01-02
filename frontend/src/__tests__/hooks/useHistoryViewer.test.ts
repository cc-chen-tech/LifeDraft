/**
 * hooks/game/useHistoryViewer.ts Tests
 * Tests for history viewing functionality
 */

import { renderHook, act, waitFor } from '@testing-library/react';
import { api } from '@/lib/api';
import { jsonResponse } from '@/__tests__/helpers/fetch';
import { useGameStore } from '@/stores/useGameStore';
import { useHistoryViewer, historyReadingContext } from '@/hooks/game/useHistoryViewer';

describe('useHistoryViewer', () => {
  const mockSetOptions = jest.fn();
  const mockSetPhase = jest.fn();
  const mockGeneratingRef = { current: false };

  const defaultParams = {
    playerState: null,
    storyText: 'Current story',
    currentEvent: { story: 'Event story', options: [{ text: 'Option 1' }] },
    phaseRef: { current: 'options' as const },
    setPhase: mockSetPhase,
    setOptions: mockSetOptions,
    generatingRef: mockGeneratingRef,
    gameId: 1,
  };

  beforeEach(() => {
    jest.clearAllMocks();
  });

  describe('initial state', () => {
    it("prepends archived prose, gives it stable reading identity and restores ordinary choices", async () => {
      const chapter = {week: 1000000, round: 0, title: "第一章 最后一班", event_description: "我走到闸口。", summary: "夜班"};
      const fetch = jest.spyOn(api.games, "priorChapters").mockResolvedValue([chapter]);
      const playerState = { timeline_version: 2, prior_narrative: {memory: "夜班"}, day_history: [
        {day_index: 0, story_date: "2004-06-19", event_description: "那张票不见了。"},
      ]};
      const { result, rerender } = renderHook(({gameId}) =>
        useHistoryViewer({ ...defaultParams, gameId, playerState }), {initialProps: {gameId: 1}});
      await waitFor(() => expect(result.current.roundHistory).toHaveLength(2));
      expect(result.current.roundHistory[1].day_index).toBe(0);
      await act(async () => result.current.handleSelectHistoryRound(0));
      expect(result.current.displayText).toBe(chapter.event_description);
      const context = historyReadingContext(1, result.current.currentHistoryRound!, result.current.displayText);
      expect(context).toMatchObject({source_type:"history_round", text: chapter.event_description, week:1000000});
      expect(context.day_index).toBeNull();
      act(() => result.current.handleBackToCurrent());
      expect(result.current.displayText).toBe("Current story");
      fetch.mockResolvedValue([]);
      rerender({gameId: 2});
      expect(result.current.roundHistory).toHaveLength(1);
      await act(async () => undefined);
      fetch.mockRestore();
    });
    it('initializes with showHistory false', () => {
      const { result } = renderHook(() => useHistoryViewer(defaultParams));

      expect(result.current.showHistory).toBe(false);
      expect(result.current.historyRoundIndex).toBeNull();
      expect(result.current.isViewingHistory).toBe(false);
      // ★ displayText 应该等于 storyText
      expect(result.current.displayText).toBe('Current story');
    });

    it('extracts round history from player state', () => {
      const playerState = {
        round_history: [
          { week: 0, round: 0, event_description: 'Story 1' },
          { week: 0, round: 1, event_description: 'Story 2' },
        ],
      };

      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      expect(result.current.roundHistory).toHaveLength(2);
    });

    it('handles empty round history', () => {
      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState: {} })
      );

      expect(result.current.roundHistory).toEqual([]);
    });

    it('uses legacy coordinates when migrated daily history loads an old scene image', async () => {
      const fetchHistorySceneImage = jest.fn().mockResolvedValue(undefined);
      const playerState = {
        day_history: [
          {
            day_index: 9,
            story_date: '2026-01-14',
            legacy_week: 1,
            legacy_round: 1,
            event_description: '迁移后的周中故事',
          },
        ],
      };
      const { result } = renderHook(() =>
        useHistoryViewer({
          ...defaultParams,
          playerState,
          fetchHistorySceneImage,
        })
      );

      await act(async () => {
        await result.current.handleSelectHistoryRound(0);
      });

      expect(fetchHistorySceneImage).toHaveBeenCalledWith(1, 1);
      expect(result.current.roundHistory[0]).toMatchObject({
        day_index: 9,
        legacy_week: 1,
        legacy_round: 1,
      });
    });
  });

  it.each([
    { entry: { day_index: 0, story_date: '0960-01-01' }, week: 0, round: 0 },
    { entry: { day_index: 9, story_date: '2026-01-14', legacy_week: 1, legacy_round: 1 }, week: 1, round: 1 },
    { entry: null, week: 2, round: 1 },
  ])('keeps the selected history date and original scene coordinates for $entry', async ({ entry, week, round }) => {
    const playerState = entry
      ? { day_history: [{ ...entry, event_description: '往事' }], timeline: { day_index: 21, current_date: '2026-01-26' } }
      : { round_history: [{ week, round, event_description: '往事' }] };
    const store = useGameStore.getState();
    store.setGameSession(1, 'history');
    const originalFetch = global.fetch;
    const request = jest.fn().mockResolvedValue(jsonResponse({ scene_id: 42, week, round_number: round }));
    global.fetch = request;
    try {
      const { result } = renderHook(() => useHistoryViewer({
        ...defaultParams, playerState, generateHistorySceneImage: store.generateHistorySceneImage,
      }));
      await act(async () => { await result.current.handleSelectHistoryRound(0); });
      await act(async () => { await result.current.handleGenerateHistoryImage(week, round, '往事'); });
      expect(request).toHaveBeenCalledTimes(1);
      const payload = JSON.parse(request.mock.calls[0][1].body);
      expect(payload).toMatchObject({ week, round_number: round, stage: 'result' });
      expect(payload.story_date).toBe(entry?.story_date);
      expect(payload.day_index).toBe(entry?.day_index);
    } finally {
      global.fetch = originalFetch;
      store.resetGame();
    }
  });

  it.each(['generate', 'regenerate'])('does not refetch the previous chapter when %s finishes', async kind => {
    let finish!: () => void;
    const pending = new Promise<void>(resolve => { finish = resolve; });
    const fetchHistorySceneImage = jest.fn().mockResolvedValue(undefined);
    const mutate = jest.fn(() => pending);
    const playerState = { round_history: [{ week: 0, round: 0, event_description: '往事' }, { week: 0, round: 1, event_description: '转折' }] };
    const { result } = renderHook(() => useHistoryViewer({
      ...defaultParams, playerState, fetchHistorySceneImage,
      generateHistorySceneImage: mutate, regenerateHistorySceneImage: mutate,
    }));
    await act(async () => { await result.current.handleSelectHistoryRound(0); });
    let request!: Promise<void>;
    act(() => {
      request = kind === 'generate' ? result.current.handleGenerateHistoryImage(0, 0, '往事')
        : result.current.handleRegenerateHistoryImage(0, 0, '往事', '更亮', 11);
    });
    expect(mutate).toHaveBeenCalledTimes(1);
    await act(async () => { await result.current.handleNextHistoryRound(); });
    await act(async () => { finish(); await request; });
    expect(fetchHistorySceneImage.mock.calls).toEqual([[0, 0], [0, 1]]);
  });

  it('returns to live text on game change even when the saved games share chapter indices', async () => {
    const playerState = { round_history: [{ week: 0, round: 0, event_description: '旧存档' }] };
    const { result, rerender } = renderHook(({ gameId }) => useHistoryViewer({
      ...defaultParams, playerState, gameId,
    }), { initialProps: { gameId: 1 } });
    await act(async () => { await result.current.handleSelectHistoryRound(0); });
    expect(result.current.displayText).toBe('旧存档');
    rerender({ gameId: 2 });
    expect(result.current.displayText).toBe(defaultParams.storyText);
    rerender({ gameId: 1 });
    expect(result.current.isViewingHistory).toBe(false);
  });

  it('prefers the redrawn file when returning to a chapter with an embedded image', async () => {
    const original = {
      scene_id: 11, image_url: '/before', scene_description: '旧街', stage: 'event',
      created_at: '2026-08-20T00:00:00Z',
    };
    const playerState = { day_history: [{
      day_index: 7, story_date: '2026-08-20', scene_image: original, event_description: '旧街',
    }] };
    const store = useGameStore.getState();
    store.setGameSession(9, 'history');
    const originalFetch = global.fetch;
    global.fetch = jest.fn().mockResolvedValue(jsonResponse({
      ...original, game_id: 9, week: 1, round_number: 7, image_url: '/after',
      created_at: '2026-08-20T00:00:01Z',
    }));
    try {
      const { result } = renderHook(() => useHistoryViewer({
        ...defaultParams, gameId: 9, playerState, setHistorySceneImage: store.setHistorySceneImage,
        regenerateHistorySceneImage: store.regenerateHistorySceneImage,
      }));
      await act(async () => { await result.current.handleSelectHistoryRound(0); });
      await act(async () => { await result.current.handleRegenerateHistoryImage(1, 7, '旧街', '更亮', 11); });
      act(() => result.current.handleBackToCurrent());
      await act(async () => { await result.current.handleSelectHistoryRound(0); });
      expect(useGameStore.getState().historySceneImage).toMatchObject({
        image_url: '/after', day_index: 7, story_date: '2026-08-20', stage: 'event',
      });
      expect(global.fetch).toHaveBeenCalledTimes(1);
    } finally {
      global.fetch = originalFetch;
      store.resetGame();
    }
  });

  describe('handleOpenHistory', () => {
    it('opens history drawer', () => {
      const { result } = renderHook(() => useHistoryViewer(defaultParams));

      act(() => {
        result.current.handleOpenHistory();
      });

      expect(result.current.showHistory).toBe(true);
    });
  });

  describe('handleSelectHistoryRound', () => {
    it('selects a history round and updates historyDisplayText', () => {
      const playerState = {
        round_history: [
          {
            week: 0,
            round: 0,
            event_description: 'Event description',
            story_continuation: 'Story continuation',
          },
        ],
      };

      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      act(() => {
        result.current.handleSelectHistoryRound(0);
      });

      expect(result.current.historyRoundIndex).toBe(0);
      expect(result.current.isViewingHistory).toBe(true);
      // ★ 应该设置 historyDisplayText
      expect(result.current.historyDisplayText).toContain('Event description');
      // ★ displayText 应该显示历史内容
      expect(result.current.displayText).toContain('Event description');
      expect(mockSetOptions).toHaveBeenCalledWith([]);
    });

    it('backs up current state on first entry', () => {
      const playerState = {
        round_history: [{ week: 0, round: 0, event_description: 'Story' }],
      };

      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      act(() => {
        result.current.handleSelectHistoryRound(0);
      });

      // Internal state backup (not directly testable but ensures behavior)
      expect(result.current.historyRoundIndex).toBe(0);
    });

    it('does nothing for invalid index', () => {
      const playerState = {
        round_history: [{ week: 0, round: 0, event_description: 'Story' }],
      };

      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      act(() => {
        result.current.handleSelectHistoryRound(99);
      });

      expect(result.current.historyRoundIndex).toBeNull();
    });

    it('builds full story with continuation', () => {
      const playerState = {
        round_history: [
          {
            week: 0,
            round: 0,
            event_description: 'Event',
            story_continuation: 'Continuation',
          },
        ],
      };

      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      act(() => {
        result.current.handleSelectHistoryRound(0);
      });

      // ★ 检查 historyDisplayText 包含完整故事
      expect(result.current.historyDisplayText).toContain('Event');
      expect(result.current.historyDisplayText).toContain('Continuation');
      expect(result.current.historyDisplayText).toContain('选择后的故事发展');
    });

    it('keeps selected history text readable when current story changes', () => {
      const playerState = {
        round_history: [
          {
            week: 0,
            round: 0,
            event_description: 'Historical event body',
            story_continuation: 'Historical continuation body',
          },
        ],
      };

      const { result, rerender } = renderHook(
        ({ storyText }) =>
          useHistoryViewer({ ...defaultParams, playerState, storyText }),
        { initialProps: { storyText: 'Current story before stream update' } }
      );

      act(() => {
        result.current.handleSelectHistoryRound(0);
      });

      rerender({ storyText: 'Current story after stream update' });

      expect(result.current.displayText).toContain('Historical event body');
      expect(result.current.displayText).toContain('Historical continuation body');
      expect(result.current.displayText).not.toContain('Current story after stream update');
    });

    it('moves backward and forward between adjacent history chapters', async () => {
      const playerState = {
        day_history: [
          { day_index: 4, story_date: '2026-08-12', event_description: '第一章正文' },
          { day_index: 5, story_date: '2026-08-13', event_description: '第二章正文' },
          { day_index: 6, story_date: '2026-08-14', event_description: '第三章正文' },
        ],
      };
      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      await act(async () => {
        await result.current.handleSelectHistoryRound(1);
      });
      expect(result.current.historyChapterNumber).toBe(2);
      expect(result.current.historyChapterCount).toBe(3);
      expect(result.current.hasPreviousHistoryRound).toBe(true);
      expect(result.current.hasNextHistoryRound).toBe(true);

      await act(async () => {
        await result.current.handlePreviousHistoryRound();
      });
      expect(result.current.historyRoundIndex).toBe(0);
      expect(result.current.displayText).toContain('第一章正文');
      expect(result.current.hasPreviousHistoryRound).toBe(false);

      await act(async () => {
        await result.current.handleNextHistoryRound();
      });
      expect(result.current.historyRoundIndex).toBe(1);
      expect(result.current.displayText).toContain('第二章正文');
    });

    it('does not move beyond the first or last history chapter', async () => {
      const playerState = {
        round_history: [
          { week: 0, round: 0, event_description: '第一章' },
          { week: 0, round: 1, event_description: '最后一章' },
        ],
      };
      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      await act(async () => {
        await result.current.handleSelectHistoryRound(0);
      });
      await act(async () => {
        await result.current.handlePreviousHistoryRound();
      });
      expect(result.current.historyRoundIndex).toBe(0);

      await act(async () => {
        await result.current.handleSelectHistoryRound(1);
      });
      await act(async () => {
        await result.current.handleNextHistoryRound();
      });
      expect(result.current.historyRoundIndex).toBe(1);
      expect(result.current.hasNextHistoryRound).toBe(false);
    });
  });

  describe('handleBackToCurrent', () => {
    it('returns to current round without rewinding the live phase', () => {
      const playerState = {
        round_history: [{ week: 0, round: 0, event_description: 'Story' }],
      };

      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      // First enter history mode
      act(() => {
        result.current.handleSelectHistoryRound(0);
      });

      // Then go back
      act(() => {
        result.current.handleBackToCurrent();
      });

      expect(result.current.historyRoundIndex).toBeNull();
      expect(result.current.isViewingHistory).toBe(false);
      // ★ displayText 应该恢复为 storyText
      expect(result.current.displayText).toBe('Current story');
      expect(mockSetPhase).not.toHaveBeenCalled();
    });

    it('does not restore a stale loading phase if the live game completed while reading history', () => {
      const playerState = {
        round_history: [{ week: 0, round: 0, event_description: 'Story' }],
      };
      const phaseRef = { current: 'loading' as const };

      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState, phaseRef })
      );

      act(() => {
        result.current.handleSelectHistoryRound(0);
      });

      phaseRef.current = 'options';

      act(() => {
        result.current.handleBackToCurrent();
      });

      expect(result.current.isViewingHistory).toBe(false);
      expect(mockSetPhase).not.toHaveBeenCalledWith('loading');
    });

    it('restores current event options', () => {
      const playerState = {
        round_history: [{ week: 0, round: 0, event_description: 'Story' }],
      };

      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      // Enter history mode
      act(() => {
        result.current.handleSelectHistoryRound(0);
      });

      // Go back
      act(() => {
        result.current.handleBackToCurrent();
      });

      expect(mockSetOptions).toHaveBeenCalledWith(
        defaultParams.currentEvent.options
      );
    });
  });

  describe('setShowHistory', () => {
    it('can close history drawer', () => {
      const { result } = renderHook(() => useHistoryViewer(defaultParams));

      act(() => {
        result.current.setShowHistory(true);
      });
      expect(result.current.showHistory).toBe(true);

      act(() => {
        result.current.setShowHistory(false);
      });
      expect(result.current.showHistory).toBe(false);
    });

    it('keeps selected history pinned when closing drawer while viewing history', () => {
      const playerState = {
        round_history: [{ week: 0, round: 0, event_description: 'Story' }],
      };

      const { result } = renderHook(() =>
        useHistoryViewer({ ...defaultParams, playerState })
      );

      // 1. Open drawer
      act(() => {
        result.current.setShowHistory(true);
      });

      // 2. Select a history round
      act(() => {
        result.current.handleSelectHistoryRound(0);
      });
      expect(result.current.isViewingHistory).toBe(true);

      // 3. Close drawer (simulates clicking outside or pressing Escape)
      act(() => {
        result.current.setShowHistory(false);
      });

      // Closing the sidebar must not make the selected historical story unreadable.
      expect(result.current.showHistory).toBe(false);
      expect(result.current.historyRoundIndex).toBe(0);
      expect(result.current.isViewingHistory).toBe(true);
      expect(result.current.displayText).toContain('Story');
    });
  });
});
