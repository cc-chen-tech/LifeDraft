jest.mock('@/lib/remote-log', () => ({ reportDiagnostic: jest.fn() }));
/**
 * stores/useSceneImageStore.ts Tests
 * Tests for scene image state management
 *
 * ★ 关键测试场景：跨周次同轮次图片不混淆
 */

import { useSessionStore } from '@/stores/useSessionStore';
import { useImageStore } from '@/stores/useImageStore';
import { useSceneImageStore } from '@/stores/useSceneImageStore';
import { jsonResponse, errorResponse } from '@/__tests__/helpers/fetch';

describe('useSceneImageStore', () => {
  beforeEach(() => {
    global.fetch = jest.fn();
    useSceneImageStore.getState().clearImageCache();
    // Reset store to initial state
    useSceneImageStore.setState({
      roundSceneImages: [],
      currentRoundSceneImage: null,
      eventSceneImage: null,
      resultSceneImage: null,
      isLoadingRoundSceneImage: false,
      roundSceneError: null,
      isRegeneratingRoundScene: false,
      roundSceneRegenerateError: null,
      historySceneImage: null,
      isLoadingHistoryImage: false,
      isGeneratingHistoryImage: false,
      isRegeneratingHistoryImage: false,
    });
    jest.clearAllMocks();
  });

  describe('fetchAllRoundSceneImages - 跨周次场景测试', () => {
    /**
     * ★ 关键测试：跨周次同轮次图片不混淆
     * 
     * 场景：第1周第0轮有图片A，第2周第0轮有图片B
     * 当用户处于第2周第0轮时，应该显示图片B，而不是图片A
     */
    it('should not mix up scene images across different weeks with same round', async () => {
      // 准备数据：第1周第0轮和第2周第0轮都有场景图片
      const mockScenes = [
        {
          scene_id: 1,
          week: 0, // 第1周
          round_number: 0,
          stage: 'result',
          image_url: 'http://example.com/week1-round0.png',
          scene_description: '第1周第0轮场景',
          referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        },
        {
          scene_id: 2,
          week: 1, // 第2周
          round_number: 0,
          stage: 'result',
          image_url: 'http://example.com/week2-round0.png',
          scene_description: '第2周第0轮场景',
          referenced_images: [],
          created_at: '2024-01-02T00:00:00Z',
        },
      ];

      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({
        scenes: mockScenes,
        total: 2,
      }));

      // 用户处于第2周（week=1）第0轮
      await useSceneImageStore.getState().fetchAllRoundSceneImages(1, 0, 1);

      const state = useSceneImageStore.getState();

      // 应该返回第2周的图片，而不是第1周的
      expect(state.currentRoundSceneImage).not.toBeNull();
      expect(state.currentRoundSceneImage?.scene_id).toBe(2);
      expect(state.currentRoundSceneImage?.week).toBe(1);
      expect(state.currentRoundSceneImage?.image_url).toBe('http://example.com/week2-round0.png');
      expect(state.currentRoundSceneImage?.scene_description).toBe('第2周第0轮场景');
    });

    /**
     * ★ 关键测试：当前周次没有图片时不应显示其他周次的图片
     */
    it('should return null when current week has no scene image', async () => {
      // 准备数据：只有第1周第0轮有图片
      const mockScenes = [
        {
          scene_id: 1,
          week: 0, // 第1周
          round_number: 0,
          stage: 'result',
          image_url: 'http://example.com/week1-round0.png',
          scene_description: '第1周第0轮场景',
          referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        },
      ];

      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({
        scenes: mockScenes,
        total: 1,
      }));

      // 用户处于第2周（week=1）第0轮，但该周次没有图片
      await useSceneImageStore.getState().fetchAllRoundSceneImages(1, 0, 1);

      const state = useSceneImageStore.getState();

      // 应该返回 null，而不是显示第1周的图片
      expect(state.currentRoundSceneImage).toBeNull();
      expect(state.resultSceneImage).toBeNull();
    });

    /**
     * 测试：正确区分 event 和 result 阶段的图片
     */
    it('should correctly separate event and result stage images', async () => {
      const mockScenes = [
        {
          scene_id: 1,
          week: 0,
          round_number: 0,
          stage: 'event',
          image_url: 'http://example.com/event.png',
          scene_description: '事件场景',
          referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        },
        {
          scene_id: 2,
          week: 0,
          round_number: 0,
          stage: 'result',
          image_url: 'http://example.com/result.png',
          scene_description: '结果场景',
          referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        },
      ];

      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({
        scenes: mockScenes,
        total: 2,
      }));

      await useSceneImageStore.getState().fetchAllRoundSceneImages(1, 0, 0);

      const state = useSceneImageStore.getState();

      expect(state.eventSceneImage?.scene_id).toBe(1);
      expect(state.resultSceneImage?.scene_id).toBe(2);
    });

    /**
     * 测试：多周次多轮次的复杂场景
     */
    it('should handle multiple weeks and rounds correctly', async () => {
      const mockScenes = [
        // 第1周
        { scene_id: 1, week: 0, round_number: 0, stage: 'result', image_url: 'w1r0.png', scene_description: '', referenced_images: [], created_at: '' },
        { scene_id: 2, week: 0, round_number: 1, stage: 'result', image_url: 'w1r1.png', scene_description: '', referenced_images: [], created_at: '' },
        // 第2周
        { scene_id: 3, week: 1, round_number: 0, stage: 'result', image_url: 'w2r0.png', scene_description: '', referenced_images: [], created_at: '' },
        { scene_id: 4, week: 1, round_number: 1, stage: 'result', image_url: 'w2r1.png', scene_description: '', referenced_images: [], created_at: '' },
      ];

      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({
        scenes: mockScenes,
        total: 4,
      }));

      // 测试第2周第1轮
      await useSceneImageStore.getState().fetchAllRoundSceneImages(1, 1, 1);

      const state = useSceneImageStore.getState();
      expect(state.currentRoundSceneImage?.scene_id).toBe(4);
      expect(state.roundSceneImages).toHaveLength(4);
    });
  });

  describe('fetchRoundSceneImage', () => {
    it('should fetch scene image by stage', async () => {
      const mockScene = {
        scene_id: 1,
        week: 0,
        round_number: 0,
        stage: 'event',
        image_url: 'http://example.com/scene.png',
        scene_description: '测试场景',
        referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      };

      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse(mockScene));

      await useSceneImageStore.getState().fetchRoundSceneImage(1, 0, 0, 'event');

      expect(global.fetch).toHaveBeenCalledWith('/api/images/scene/1/0?stage=event&week=0', expect.objectContaining({ credentials: 'include' }));
      
      const state = useSceneImageStore.getState();
      expect(state.eventSceneImage?.scene_id).toBe(1);
      // ★ fetchRoundSceneImage 不设置 currentRoundSceneImage
      expect(state.currentRoundSceneImage).toBeNull();
    });

    it('should handle 404 error gracefully', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(errorResponse(404));

      await useSceneImageStore.getState().fetchRoundSceneImage(1, 0, 0);

      const state = useSceneImageStore.getState();
      expect(state.isLoadingRoundSceneImage).toBe(false);
    });

    it('stops loading and stores a terminal provider failure', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(
        errorResponse(503, {
          code: 'minimax_2056',
          message: '图片生成额度暂时不可用，请稍后再试',
          retryable: false,
        })
      );

      await useSceneImageStore.getState().fetchRoundSceneImage(1, 0, 0, 'event');

      expect(useSceneImageStore.getState()).toMatchObject({
        isLoadingRoundSceneImage: false,
        roundSceneError: '图片生成额度暂时不可用，请稍后再试',
      });
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it('keeps review guidance scoped to the scene and clears it on recovery', async () => {
      const store = useSceneImageStore.getState();
      const message = '场景插画未通过内容审核，请调整场景描述或更换参考图后再生成。';
      (global.fetch as jest.Mock).mockResolvedValueOnce(errorResponse(422, {
        code: 'image_content_rejected', message, retryable: false,
      }));
      await store.fetchRoundSceneImage(9, 2, 0, 'event');
      expect(useSceneImageStore.getState().reviewFailures['9-2-0-event']?.message).toBe(message);
      expect(useSceneImageStore.getState().roundSceneError).toBeNull();

      (global.fetch as jest.Mock).mockResolvedValueOnce(jsonResponse({
        scene_id: 7, week: 0, round_number: 2, stage: 'event', image_url: '/new.png',
        scene_description: '新场景', created_at: '2026-12-12',
      }));
      await store.fetchRoundSceneImage(9, 2, 0, 'event');
      expect(useSceneImageStore.getState().reviewFailures['9-2-0-event']).toBeUndefined();
    });

    it('does not repeat a failed automatic scene fetch until explicit retry', async () => {
      (global.fetch as jest.Mock)
        .mockResolvedValueOnce(errorResponse(503, {
          code: 'minimax_2013',
          message: '图片生成参数无效，请调整后重试',
          retryable: false,
        }))
        .mockResolvedValueOnce(jsonResponse({
          scene_id: 3,
          week: 0,
          round_number: 0,
          stage: 'event',
          image_url: 'http://example.com/recovered.png',
          scene_description: '显式重试后的场景',
          referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        }));

      const store = useSceneImageStore.getState();

      await store.fetchRoundSceneImage(1, 0, 0, 'event');
      await store.fetchRoundSceneImage(1, 0, 0, 'event');

      expect(global.fetch).toHaveBeenCalledTimes(1);
      expect(useSceneImageStore.getState().roundSceneError).toBe('图片生成参数无效，请调整后重试');

      await store.fetchRoundSceneImage(1, 0, 0, 'event', { retry: true });

      expect(global.fetch).toHaveBeenCalledTimes(2);
      expect(global.fetch).toHaveBeenLastCalledWith(
        '/api/images/scene/1/0?stage=event&week=0&retry=true',
        expect.objectContaining({ credentials: 'include' })
      );
      expect(useSceneImageStore.getState().roundSceneError).toBeNull();
      expect(useSceneImageStore.getState().eventSceneImage?.scene_id).toBe(3);
    });

    it('adds retry=true only for an explicit scene retry', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({
        scene_id: 2,
        week: 0,
        round_number: 0,
        stage: 'event',
        image_url: 'http://example.com/retried.png',
        scene_description: '重试后的场景',
        referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      }));

      await useSceneImageStore
        .getState()
        .fetchRoundSceneImage(1, 0, 0, 'event', { retry: true });

      expect(global.fetch).toHaveBeenCalledWith(
        '/api/images/scene/1/0?stage=event&week=0&retry=true',
        expect.objectContaining({ credentials: 'include' })
      );
    });

    it('polls after 202 generation until the generated scene is available', async () => {
      jest.useFakeTimers();
      (global.fetch as jest.Mock)
        .mockResolvedValueOnce(jsonResponse({ detail: 'processing' }, 202))
        .mockResolvedValueOnce(jsonResponse({
          scene_id: 99,
          week: 0,
          round_number: 0,
          stage: 'result',
          image_url: 'http://example.com/generated.png',
          scene_description: '后台生成完成的场景',
          referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        }));

      const promise = useSceneImageStore.getState().fetchRoundSceneImage(1, 0, 0, 'result');

      await Promise.resolve();
      expect(useSceneImageStore.getState().isLoadingRoundSceneImage).toBe(true);

      await jest.advanceTimersByTimeAsync(5000);
      await promise;

      const state = useSceneImageStore.getState();
      expect(state.isLoadingRoundSceneImage).toBe(false);
      expect(state.resultSceneImage?.scene_id).toBe(99);
      expect(global.fetch).toHaveBeenCalledTimes(2);
      jest.useRealTimers();
    });

    it('clears stale event scene and does not relabel an old week-0 image as current week', async () => {
      useSceneImageStore.setState({
        eventSceneImage: {
          scene_id: 10,
          week: 0,
          round_number: 0,
          stage: 'event',
          image_url: 'http://example.com/week1-subway.png',
          scene_description: '第1周地铁站',
          referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        },
        roundSceneImages: [{
          scene_id: 10,
          week: 0,
          round_number: 0,
          stage: 'event',
          image_url: 'http://example.com/week1-subway.png',
          scene_description: '第1周地铁站',
          referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        }],
      });

      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({
        scene_id: 10,
        week: 0,
        round_number: 0,
        stage: 'event',
        image_url: 'http://example.com/week1-subway.png',
        scene_description: '第1周地铁站',
        referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      }));

      await useSceneImageStore.getState().fetchRoundSceneImage(1, 0, 3, 'event');

      expect(global.fetch).toHaveBeenCalledWith(
        '/api/images/scene/1/0?stage=event&week=3',
        expect.objectContaining({ credentials: 'include' })
      );
      const state = useSceneImageStore.getState();
      expect(state.eventSceneImage).toBeNull();
      expect(state.roundSceneImages).toEqual(
        expect.arrayContaining([
          expect.objectContaining({ scene_id: 10, week: 0, round_number: 0, stage: 'event' }),
        ])
      );
      expect(state.roundSceneImages).not.toEqual(
        expect.arrayContaining([
          expect.objectContaining({ scene_id: 10, week: 3, round_number: 0, stage: 'event' }),
        ])
      );
    });

    /**
     * ★ 关键测试：并发请求去重
     * 同一参数并发调用时，只应发一次 API 请求
     */
    it('should deduplicate concurrent requests with same parameters', async () => {
      // Resolve with proper Response so fetchWithRetry can process it
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({
        scene_id: 1, week: 0, round_number: 0, stage: 'result',
        image_url: 'http://example.com/scene.png',
        scene_description: '测试场景', referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      }));

      const store = useSceneImageStore.getState();

      await Promise.all([
        store.fetchRoundSceneImage(1, 0, 0),
        store.fetchRoundSceneImage(1, 0, 0),
        store.fetchRoundSceneImage(1, 0, 0),
      ]);

      expect(global.fetch).toHaveBeenCalledTimes(1);

      // Verify scene images were loaded
      const state = useSceneImageStore.getState();
      expect(state.resultSceneImage).not.toBeNull();
      expect(state.resultSceneImage?.scene_id).toBe(1);
    });

    /**
     * ★ 测试：不同参数的调用不应被去重
     */
    it('should fetch different images for different parameters', async () => {
      (global.fetch as jest.Mock)
        .mockResolvedValueOnce(jsonResponse({
          scene_id: 1, week: 0, round_number: 0, stage: 'result',
          image_url: 'http://example.com/scene1.png',
          scene_description: '场景1', referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        }))
        .mockResolvedValueOnce(jsonResponse({
          scene_id: 2, week: 0, round_number: 1, stage: 'result',
          image_url: 'http://example.com/scene2.png',
          scene_description: '场景2', referenced_images: [],
          created_at: '2024-01-01T00:00:00Z',
        }));

      const store = useSceneImageStore.getState();

      await store.fetchRoundSceneImage(1, 0, 0);
      await store.fetchRoundSceneImage(1, 1, 0);

      // Each call fetches the correct scene
      const state = useSceneImageStore.getState();
      expect(state.roundSceneImages.length).toBeGreaterThanOrEqual(1);
    });
  });

  describe('addRoundSceneImage', () => {
    it('should add new scene image to list', () => {
      const newScene = {
        scene_id: 1,
        week: 0,
        round_number: 0,
        stage: 'result',
        image_url: 'http://example.com/scene.png',
        scene_description: '测试场景',
        referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      };

      useSceneImageStore.getState().addRoundSceneImage(newScene);

      const state = useSceneImageStore.getState();
      expect(state.roundSceneImages).toHaveLength(1);
      expect(state.roundSceneImages[0].scene_id).toBe(1);
    });

    it('should update existing scene image with same week/round/stage', () => {
      const scene1 = {
        scene_id: 1,
        week: 0,
        round_number: 0,
        stage: 'result',
        image_url: 'http://example.com/old.png',
        scene_description: '旧场景',
        referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      };

      const scene2 = {
        scene_id: 2,
        week: 0,
        round_number: 0,
        stage: 'result',
        image_url: 'http://example.com/new.png',
        scene_description: '新场景',
        referenced_images: [],
        created_at: '2024-01-02T00:00:00Z',
      };

      useSceneImageStore.getState().addRoundSceneImage(scene1);
      useSceneImageStore.getState().addRoundSceneImage(scene2);

      const state = useSceneImageStore.getState();
      expect(state.roundSceneImages).toHaveLength(1);
      expect(state.roundSceneImages[0].scene_id).toBe(2);
      expect(state.roundSceneImages[0].image_url).toBe('http://example.com/new.png');
    });

    /**
     * ★ 关键测试：不同周次的同轮次同阶段应该作为不同条目
     */
    it('should treat same round/stage but different week as separate entries', () => {
      const sceneWeek1 = {
        scene_id: 1,
        week: 0, // 第1周
        round_number: 0,
        stage: 'result',
        image_url: 'http://example.com/week1.png',
        scene_description: '第1周场景',
        referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      };

      const sceneWeek2 = {
        scene_id: 2,
        week: 1, // 第2周
        round_number: 0,
        stage: 'result',
        image_url: 'http://example.com/week2.png',
        scene_description: '第2周场景',
        referenced_images: [],
        created_at: '2024-01-02T00:00:00Z',
      };

      useSceneImageStore.getState().addRoundSceneImage(sceneWeek1);
      useSceneImageStore.getState().addRoundSceneImage(sceneWeek2);

      const state = useSceneImageStore.getState();
      // 应该有两个独立的条目
      expect(state.roundSceneImages).toHaveLength(2);
    });
  });

  it('associates a delayed history rejection with the portrait sent to generation', async () => {
    useImageStore.getState().setPlayerImages([
      { image_id: 11, image_url: '/a.png' }, { image_id: 22, image_url: '/b.png' },
    ]);
    let finish!: (response: Response) => void;
    (global.fetch as jest.Mock).mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }));
    const request = useSceneImageStore.getState().generateHistorySceneImage({
      gameId: 9, week: 0, round: 2, storyText: '公园', characterSettings: {},
      playerName: '主角', enableSceneImage: true,
    });
    expect(JSON.parse((global.fetch as jest.Mock).mock.calls[0][1].body).player_image_id).toBe(11);
    useImageStore.getState().setSelectedImageIndex(1);
    finish(jsonResponse({ detail: { code: 'image_content_rejected', message: '调整参考图' } }, 422));
    await expect(request).rejects.toMatchObject({ code: 'image_content_rejected' });
    expect(useSceneImageStore.getState().reviewFailures['history:9-2-0-result']).toMatchObject({
      referenceId: 11, storyText: '公园',
    });
  });

  it('starts a separate read after switching portraits and ignores the older rejection', async () => {
    const store = useSceneImageStore.getState();
    useImageStore.setState({ selectedImageId: 11 });
    let finish!: (response: Response) => void;
    (global.fetch as jest.Mock)
      .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(jsonResponse({ detail: {
        code: 'image_content_rejected', message: '新参考图审核失败',
      } }, 422));
    const earlier = store.fetchRoundSceneImage(9, 2, 0, 'event');
    useImageStore.setState({ selectedImageId: 22 });
    const later = store.fetchRoundSceneImage(9, 2, 0, 'event');
    expect(global.fetch).toHaveBeenCalledTimes(2);
    await later;
    finish(jsonResponse({ detail: { code: 'image_content_rejected', message: '旧参考图审核失败' } }, 422));
    await earlier;
    expect(useSceneImageStore.getState().reviewFailures['9-2-0-event']).toEqual({
      referenceId: 22, message: '新参考图审核失败',
    });
  });

  describe('history image mutations', () => {
    const original = {
      scene_id: 11, week: 1, round_number: 0, stage: 'event', day_index: 7,
      story_date: '2026-08-20', image_url: '/before', scene_description: '旧街',
      referenced_images: [], created_at: '2026-08-20T00:00:00Z',
    };
    const next = { ...original, scene_id: 12, week: 2, image_url: '/next' };
    const args = {
      gameId: 9, week: 1, round: 0, storyText: '旧街', characterSettings: {},
      playerName: '江蓝', sceneId: 11, userPrompt: '更亮一点', enableSceneImage: true,
    };
    const defer = () => {
      let finish!: (response: Response) => void;
      (global.fetch as jest.Mock).mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }));
      return finish;
    };

    it('updates only the saved image when a redraw completes on another week', async () => {
      const store = useSceneImageStore.getState();
      store.setHistorySceneImage(original);
      const finish = defer();
      const request = store.regenerateHistorySceneImage(args);
      store.setHistorySceneImage(next);
      expect(useSceneImageStore.getState().isRegeneratingHistoryImage).toBe(false);
      const saved = { ...original, image_url: '/saved', created_at: '2026-08-21T00:00:00Z' };
      finish(jsonResponse(saved));
      await request;
      expect(useSceneImageStore.getState().historySceneImage).toEqual(next);
      expect(useSceneImageStore.getState().roundSceneImages).toEqual([saved, next]);
    });

    it.each(['before', 'after'])('keeps the replacement if the reopened chapter loads %s the redraw finishes', async order => {
      const store = useSceneImageStore.getState();
      store.setHistorySceneImage(original);
      const finish = defer();
      const request = store.regenerateHistorySceneImage(args);
      store.setHistorySceneImage(next);
      const completeRead = defer();
      const reopen = store.fetchHistorySceneImage(9, 1, 0);
      if (order === 'before') {
        completeRead(jsonResponse(original));
        await reopen;
      }
      const saved = { ...original, image_url: '/saved', created_at: '2026-08-21T00:00:00Z' };
      finish(jsonResponse(saved));
      await request;
      if (order === 'after') {
        completeRead(jsonResponse(original));
        await reopen;
      }
      expect(useSceneImageStore.getState().historySceneImage).toEqual(saved);
      expect(useSceneImageStore.getState().roundSceneImages).toEqual([saved, next]);
    });

    it('never replaces a newer edit or a different save with the same image coordinates', async () => {
      const store = useSceneImageStore.getState();
      const newer = { ...original, image_url: '/newer', created_at: '2026-08-23T00:00:00Z' };
      for (const switchSave of [false, true]) {
        store.clearImageCache();
        store.setHistorySceneImage(original);
        const finish = defer();
        const request = store.regenerateHistorySceneImage(args);
        if (switchSave) store.clearImageCache();
        const expected = switchSave ? original : newer;
        store.setHistorySceneImage(expected);
        finish(jsonResponse({ ...original, image_url: '/late', created_at: '2026-08-21T00:00:00Z' }));
        await request;
        expect(useSceneImageStore.getState().historySceneImage).toEqual(expected);
        expect(useSceneImageStore.getState().roundSceneImages).toEqual([expected]);
      }
    });

    it('does not clear the new request or post a rejection after leaving and reopening a chapter', async () => {
      const store = useSceneImageStore.getState();
      const old = defer();
      const request = store.generateHistorySceneImage(args);
      store.setHistorySceneImage(null);
      const fresh = defer();
      const reopened = store.generateHistorySceneImage(args);
      old(jsonResponse({ detail: { code: 'image_content_rejected', message: '旧请求' } }, 422));
      await request;
      expect(useSceneImageStore.getState()).toMatchObject({
        isGeneratingHistoryImage: true, reviewFailures: {}, historySceneError: null,
      });
      fresh(jsonResponse({ ...original, stage: 'result' }));
      await reopened;
      expect(useSceneImageStore.getState().historySceneImage?.image_url).toBe('/before');
    });

    it.each(['fetch', 'generate', 'regenerate'])('discards pending %s on game change', async kind => {
      useSessionStore.getState().setGameId(9);
      try {
        const store = useSceneImageStore.getState();
        if (kind === 'regenerate') store.setHistorySceneImage(original);
        const finish = defer();
        const request = kind === 'regenerate' ? store.regenerateHistorySceneImage(args)
          : kind === 'generate' ? store.generateHistorySceneImage(args)
          : store.fetchHistorySceneImage(9, 1, 0);
        useSessionStore.getState().setGameId(10);
        useSessionStore.getState().setGameId(9);
        finish(jsonResponse({ ...original, stage: kind === 'generate' ? 'result' : 'event' }));
        await request;
        expect(useSceneImageStore.getState()).toMatchObject({
          roundSceneImages: [], historySceneImage: null, isLoadingHistoryImage: false,
          isGeneratingHistoryImage: false, isRegeneratingHistoryImage: false,
        });
      } finally {
        useSessionStore.getState().resetSession();
      }
    });

    it('reports only the active redraw error and updates shared copies on successful retry', async () => {
      const store = useSceneImageStore.getState();
      store.setHistorySceneImage(original);
      store.setCurrentRoundSceneImage(original);
      store.setEventSceneImage(original);
      store.setResultSceneImage(next);
      (global.fetch as jest.Mock).mockResolvedValueOnce(errorResponse(503, '请稍后再试'));
      await store.regenerateHistorySceneImage(args);
      expect(useSceneImageStore.getState()).toMatchObject({
        historySceneError: { kind: 'regenerate', gameId: 9, week: 1, round: 0, message: '请稍后再试' },
        historySceneImage: original, isRegeneratingHistoryImage: false,
      });
      const finish = defer();
      const retry = store.regenerateHistorySceneImage(args);
      await store.regenerateHistorySceneImage(args);
      expect(global.fetch).toHaveBeenCalledTimes(2);
      expect(useSceneImageStore.getState().historySceneError).toBeNull();
      const updated = { ...original, image_url: '/after' };
      finish(jsonResponse({ ...updated, story_date: undefined, day_index: undefined, stage: undefined }));
      await retry;
      expect(useSceneImageStore.getState()).toMatchObject({
        historySceneImage: updated, currentRoundSceneImage: updated,
        eventSceneImage: updated, resultSceneImage: next, roundSceneImages: [updated],
      });
    });

    it('keeps a successful history redraw when an older gallery snapshot arrives', async () => {
      const store = useSceneImageStore.getState();
      store.setHistorySceneImage(original);
      const finishGallery = defer();
      const gallery = store.fetchAllRoundSceneImages(9, 0, 1);
      const updated = { ...original, image_url: '/after', created_at: '2026-08-21T00:00:00Z' };
      (global.fetch as jest.Mock).mockResolvedValueOnce(jsonResponse(updated));
      await store.regenerateHistorySceneImage(args);
      finishGallery(jsonResponse({ scenes: [original, next] }));
      await gallery;
      expect(useSceneImageStore.getState().roundSceneImages).toEqual([updated, next]);
    });

    it('rejects a mismatched game response and clears generation errors when leaving history', async () => {
      const store = useSceneImageStore.getState();
      (global.fetch as jest.Mock).mockResolvedValueOnce(jsonResponse({ ...original, game_id: 10, stage: 'result' }));
      await store.generateHistorySceneImage(args);
      expect(useSceneImageStore.getState()).toMatchObject({
        historySceneImage: null, roundSceneImages: [], isGeneratingHistoryImage: false,
        historySceneError: { kind: 'generate', gameId: 9, week: 1, round: 0 },
      });
      store.setHistorySceneImage(null);
      expect(useSceneImageStore.getState().historySceneError).toBeNull();
    });
  });

  describe('fetchHistorySceneImage', () => {
    it('should fetch history scene image with correct week and round', async () => {
      const mockScene = {
        scene_id: 1,
        week: 0,
        round_number: 1,
        stage: 'result',
        image_url: 'http://example.com/history.png',
        scene_description: '历史场景',
        referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      };

      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse(mockScene));

      await useSceneImageStore.getState().fetchHistorySceneImage(1, 0, 1);

      expect(global.fetch).toHaveBeenCalledWith('/api/images/scene/1/1?week=0&lookup_only=true', expect.objectContaining({ credentials: 'include' }));
      
      const state = useSceneImageStore.getState();
      expect(state.historySceneImage?.scene_id).toBe(1);
    });

    it('keeps the latest selected history image when an older request finishes last', async () => {
      let resolveFirstRequest!: (response: Response) => void;
      let resolveSecondRequest!: (response: Response) => void;
      const firstResponse = new Promise<Response>((resolve) => {
        resolveFirstRequest = resolve;
      });
      const secondResponse = new Promise<Response>((resolve) => {
        resolveSecondRequest = resolve;
      });

      (global.fetch as jest.Mock)
        .mockReturnValueOnce(firstResponse)
        .mockReturnValueOnce(secondResponse);

      const firstFetch = useSceneImageStore.getState().fetchHistorySceneImage(1, 0, 1);
      const secondFetch = useSceneImageStore.getState().fetchHistorySceneImage(1, 0, 2);

      resolveSecondRequest(jsonResponse({
        scene_id: 2,
        week: 0,
        round_number: 2,
        stage: 'result',
        image_url: 'http://example.com/latest.png',
        scene_description: '最新选择的章节',
        referenced_images: [],
        created_at: '2024-01-02T00:00:00Z',
      }));
      await secondFetch;

      resolveFirstRequest(jsonResponse({
        scene_id: 1,
        week: 0,
        round_number: 1,
        stage: 'result',
        image_url: 'http://example.com/stale.png',
        scene_description: '较早选择的章节',
        referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      }));
      await firstFetch;

      expect(useSceneImageStore.getState().historySceneImage).toMatchObject({
        scene_id: 2,
        round_number: 2,
        image_url: 'http://example.com/latest.png',
      });
    });

    it('does not replace an explicitly selected history image with an older fetch', async () => {
      let resolvePendingRequest!: (response: Response) => void;
      const pendingResponse = new Promise<Response>((resolve) => {
        resolvePendingRequest = resolve;
      });
      (global.fetch as jest.Mock).mockReturnValueOnce(pendingResponse);

      const pendingFetch = useSceneImageStore.getState().fetchHistorySceneImage(1, 0, 1);
      useSceneImageStore.getState().setHistorySceneImage({
        scene_id: 2,
        week: 0,
        round_number: 2,
        stage: 'result',
        image_url: 'http://example.com/embedded-latest.png',
        scene_description: '新章节自带的插画',
        referenced_images: [],
        created_at: '2024-01-02T00:00:00Z',
      });

      resolvePendingRequest(jsonResponse({
        scene_id: 1,
        week: 0,
        round_number: 1,
        stage: 'result',
        image_url: 'http://example.com/stale.png',
        scene_description: '较早选择的章节',
        referenced_images: [],
        created_at: '2024-01-01T00:00:00Z',
      }));
      await pendingFetch;

      expect(useSceneImageStore.getState().historySceneImage).toMatchObject({
        scene_id: 2,
        round_number: 2,
        image_url: 'http://example.com/embedded-latest.png',
      });
    });
  });
});
