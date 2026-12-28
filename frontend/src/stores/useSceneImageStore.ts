/**
 * useSceneImageStore — 场景插画状态管理
 *
 * 管理游戏中的场景插画，包括当前轮次插画和历史插画
 *
 * ★ 场景插画类型：
 * - event: 事件发生时的插画
 * - result: 选择结果后的插画
 */
import { create } from "zustand";
import api from "@/lib/api";
import { useSessionStore } from "./useSessionStore";
import { useImageStore, type RoundSceneImage } from "./useImageStore";
import type { CharacterSettings } from "@/lib/types";

// 重导出 RoundSceneImage 类型
export type { RoundSceneImage };

// SSE 事件类型
interface SceneImageSSEEvent {
  type: "scene_image_ready" | "scene_image_failed" | "heartbeat";
  game_id: number;
  round_number: number;
  week: number;
  stage: string;
  image_url?: string;
  scene_description?: string;
  scene_id?: number;
  code?: string;
  message?: string;
  retryable?: boolean;
  provider_trace_id?: string;
  player_image_id?: number | null;
  timestamp: string;
}

export function sceneKey(gameId: number, round: number, week: number, stage = 'result') {
  return `${gameId}-${round}-${week}-${stage}`;
}

export function historySceneKey(gameId: number, round: number, week: number, stage = 'result') {
  return `history:${sceneKey(gameId, round, week, stage)}`;
}

interface SceneReviewFailure {
  storyText?: string;
  message: string;
  referenceId: number | null;
}

interface HistorySceneError {
  kind: 'lookup' | 'generate' | 'regenerate';
  gameId: number;
  week: number;
  round: number;
  message: string;
}

const idleHistory = {
  historySceneError: null,
  isLoadingHistoryImage: false,
  isGeneratingHistoryImage: false,
  isRegeneratingHistoryImage: false,
};

interface SceneImageState {
  // ★ 当前轮次场景插画
  roundSceneImages: RoundSceneImage[];
  currentRoundSceneImage: RoundSceneImage | null;
  eventSceneImage: RoundSceneImage | null;
  resultSceneImage: RoundSceneImage | null;
  isLoadingRoundSceneImage: boolean;
  roundSceneError: string | null;
  reviewFailures: Record<string, SceneReviewFailure>;
  isRegeneratingRoundScene: boolean;
  roundSceneRegenerateError: string | null;

  // ★ 历史场景插画状态
  historySceneImage: RoundSceneImage | null;
  historySceneError: HistorySceneError | null;
  isLoadingHistoryImage: boolean;
  isGeneratingHistoryImage: boolean;
  isRegeneratingHistoryImage: boolean;

  // ★ SSE 连接
  sseConnection: EventSource | null;

  // Actions — Current Round Scene
  setCurrentRoundSceneImage: (image: RoundSceneImage | null) => void;
  setEventSceneImage: (image: RoundSceneImage | null) => void;
  setResultSceneImage: (image: RoundSceneImage | null) => void;
  addRoundSceneImage: (image: RoundSceneImage) => void;
  generateRoundSceneImage: (params: {
    gameId: number;
    roundNumber: number;
    storyText: string;
    characterSettings: CharacterSettings;
    playerName: string;
    enableSceneImage: boolean;
    week: number;
    stage?: string;
    storyDate?: string;
    dayIndex?: number;
  }) => Promise<void>;
  fetchRoundSceneImage: (
    gameId: number,
    roundNumber: number,
    week: number,
    stage?: string,
    options?: { retry?: boolean }
  ) => Promise<void>;
  fetchAllRoundSceneImages: (gameId: number, currentRound: number, currentWeek: number) => Promise<void>;
  regenerateRoundSceneImage: (params: {
    gameId: number;
    sceneId?: number;
    roundNumber: number;
    storyText: string;
    characterSettings: CharacterSettings;
    playerName: string;
    userPrompt: string;
  }) => Promise<void>;

  // Actions — History Scene
  fetchHistorySceneImage: (gameId: number, week: number, round: number, stage?: string) => Promise<void>;
  generateHistorySceneImage: (params: {
    gameId: number;
    week: number;
    round: number;
    storyText: string;
    characterSettings: CharacterSettings;
    playerName: string;
    enableSceneImage: boolean;
    stage?: string;
    storyDate?: string;
    dayIndex?: number;
  }) => Promise<void>;
  regenerateHistorySceneImage: (params: {
    gameId: number;
    week: number;
    round: number;
    storyText: string;
    characterSettings: CharacterSettings;
    playerName: string;
    userPrompt: string;
    sceneId: number;
  }) => Promise<void>;
  setHistorySceneImage: (image: RoundSceneImage | null) => void;

  // Actions — SSE
  subscribeToSceneImageEvents: (gameId: number, notify?: (event: SceneImageSSEEvent) => void) => void;
  cancelSceneRead: () => void;
  unsubscribeFromSceneImageEvents: () => void;

  // Actions — Cache
  clearImageCache: () => void;
  clearCurrentRoundImages: () => void;
  invalidateSceneImage: (week: number, roundNumber: number, stage: string) => void;
}

export const useSceneImageStore = create<SceneImageState>()(
  (set, get) => {
    // Only one chapter owns the visible loading indicator and notification stream.
    type SceneRead = { key: string; done?: Promise<void>; cancel: () => void };
    let activeRead: SceneRead | undefined;
    let galleryVersion = 0;
    let sceneReadVersion = 0;
    let redrawVersion = 0;
    function cancelRedraw() {
      redrawVersion++;
      if (get().isRegeneratingRoundScene || get().roundSceneRegenerateError) {
        set({ isRegeneratingRoundScene: false, roundSceneRegenerateError: null });
      }
    }
    const failedSceneRequests = new Set<string>();
    // Reads, new illustrations and redraws share one history selection. A new
    // selection invalidates even a pending write to the same chapter.
    let latestHistoryImageRequestId = 0;
    let cacheVersion = 0;

    const makeRequestKey = (
      gameId: number,
      roundNumber: number,
      week: number,
      referenceId: number | null,
      stage?: string,
      retry = false
    ) => `${gameId}-${roundNumber}-${week}-${stage || 'default'}-${referenceId}-${retry ? 'retry' : 'read'}`;

    function recordReviewFailure(
      key: string,
      referenceId: number | null,
      error: { code?: string; message?: string },
      storyText?: string,
    ) {
      if (error?.code !== 'image_content_rejected') return false;
      // A delayed response for an old portrait must not replace a newer rejection.
      const currentId = useImageStore.getState().selectedImageId;
      if (referenceId !== currentId && get().reviewFailures[key]?.referenceId === currentId) return true;
      failedSceneRequests.delete(key);
      const failure = {
        message: error.message || '场景插画未通过内容审核，请调整场景描述或更换参考图后再生成。',
        referenceId,
        storyText,
      };
      set(state => ({ reviewFailures: { ...state.reviewFailures, [key]: failure } }));
      return true;
    }

    function clearReviewFailure(key: string) {
      if (!get().reviewFailures[key]) return;
      set(state => {
        const reviewFailures = { ...state.reviewFailures };
        delete reviewFailures[key];
        return { reviewFailures };
      });
    }

    const matchesSceneKey = (
      image: RoundSceneImage | null | undefined,
      roundNumber: number,
      week: number,
      stage?: string
    ) => Boolean(
      image &&
      image.week === week &&
      image.round_number === roundNumber &&
      (!stage || image.stage === stage)
    );

    function historyImage(
      result: Omit<RoundSceneImage, 'referenced_images'> & { game_id?: number; referenced_images?: number[] },
      gameId: number, week: number, round: number, stage?: string, previous?: RoundSceneImage,
    ): RoundSceneImage {
      if ((result.game_id != null && result.game_id !== gameId) ||
          (result.week != null && result.week !== week) || result.round_number !== round ||
          (stage && result.stage && result.stage !== stage) ||
          (previous && result.scene_id !== previous.scene_id)) {
        throw new Error("插画与当前章节不符，请重新打开章节");
      }
      return {
        scene_id: result.scene_id, week, round_number: round, stage: result.stage || stage || 'result',
        story_date: result.story_date ?? previous?.story_date,
        day_index: result.day_index ?? previous?.day_index,
        image_url: result.image_url,
        scene_description: result.scene_description,
        referenced_images: result.referenced_images || [],
        created_at: result.created_at,
      };
    }

    // An embedded history entry or a GET started before a redraw can still
    // reference the deleted file. Always prefer the latest known revision.
    function latestRevision(image: RoundSceneImage) {
      const cached = get().roundSceneImages.find(item => item.scene_id === image.scene_id &&
        matchesSceneKey(item, image.round_number, image.week, image.stage));
      return cached?.created_at && (!image.created_at ||
        Date.parse(cached.created_at) >= Date.parse(image.created_at)) ? cached : image;
    }

    // The server committed this edit even if the reader has since navigated.
    // Only patch copies still pointing at its input file. Keep the active
    // chapter's loading state, errors and any more recent edit untouched.
    function replaceOldCopies(previous: RoundSceneImage, saved: RoundSceneImage) {
      sceneReadVersion++;
      const replace = <T extends RoundSceneImage | null>(item: T) =>
        item?.scene_id === previous.scene_id && item.image_url === previous.image_url ? saved : item;
      set(state => ({
        historySceneImage: replace(state.historySceneImage),
        currentRoundSceneImage: replace(state.currentRoundSceneImage),
        eventSceneImage: replace(state.eventSceneImage),
        resultSceneImage: replace(state.resultSceneImage),
        roundSceneImages: state.roundSceneImages.map(replace),
      }));
    }

    function publishHistoryImage(image: RoundSceneImage, mutated = false) {
      if (mutated) sceneReadVersion++; // A pending gallery snapshot predates this write.
      const matches = (item: RoundSceneImage) => matchesSceneKey(item, image.round_number, image.week, image.stage);
      const replace = (item: RoundSceneImage | null) =>
        mutated && item?.scene_id === image.scene_id ? image : item;
      set(state => ({
        ...idleHistory,
        historySceneImage: image,
        currentRoundSceneImage: replace(state.currentRoundSceneImage),
        eventSceneImage: replace(state.eventSceneImage),
        resultSceneImage: replace(state.resultSceneImage),
        roundSceneImages: state.roundSceneImages.some(matches)
          ? state.roundSceneImages.map(item => matches(item) ? image : item)
          : [...state.roundSceneImages, image],
      }));
    }

    return {
    // Initial State
    roundSceneImages: [],
    currentRoundSceneImage: null,
    eventSceneImage: null,
    resultSceneImage: null,
    isLoadingRoundSceneImage: false,
    roundSceneError: null,
    reviewFailures: {},
    isRegeneratingRoundScene: false,
    roundSceneRegenerateError: null,

    // History
    historySceneImage: null,
    ...idleHistory,

    // SSE
    sseConnection: null,

    // ==================== Current Round Scene Actions ====================
    setCurrentRoundSceneImage: (image) => set({
      currentRoundSceneImage: image,
      roundSceneError: image ? null : get().roundSceneError,
    }),
    setEventSceneImage: (image) => set({
      eventSceneImage: image,
      roundSceneError: image ? null : get().roundSceneError,
    }),
    setResultSceneImage: (image) => set({
      resultSceneImage: image,
      roundSceneError: image ? null : get().roundSceneError,
    }),
    addRoundSceneImage: (image) => set((state) => ({
      // ★ 如果存在相同 week/round/stage 的图片，更新它；否则添加新条目
      roundSceneImages: state.roundSceneImages.some(
        s => s.week === image.week && s.round_number === image.round_number && s.stage === image.stage
      )
        ? state.roundSceneImages.map(
            s => s.week === image.week && s.round_number === image.round_number && s.stage === image.stage
              ? image
              : s
          )
        : [...state.roundSceneImages, image],
    })),

    generateRoundSceneImage: async ({ gameId, roundNumber, storyText, characterSettings, playerName, enableSceneImage, week, stage = 'result', storyDate, dayIndex }) => {
      const { playerImages, selectedImageIndex } = useImageStore.getState();

      if (!gameId || !storyText) {
        console.error("[generateRoundSceneImage] Missing gameId or storyText");
        return;
      }

      if (!enableSceneImage) {
        console.log("[generateRoundSceneImage] Scene image generation disabled");
        return;
      }

      console.log(`[generateRoundSceneImage] Generating scene for week ${week}, round ${roundNumber}, stage=${stage}...`);

      const playerImageId = (playerImages[selectedImageIndex] || playerImages[0])?.image_id;
      try {
        const result = await api.images.generateRoundSceneImage({
          game_id: gameId,
          round_number: roundNumber,
          story_text: storyText,
          character_settings: characterSettings,
          player_name: playerName,
          player_image_id: playerImageId,
          stage,
          week,
          story_date: storyDate,
          day_index: dayIndex,
        });

        const newScene: RoundSceneImage = {
          scene_id: result.scene_id,
          week: result.week ?? week,
          round_number: result.round_number,
          story_date: result.story_date,
          day_index: result.day_index,
          stage: result.stage || stage,
          image_url: result.image_url,
          scene_description: result.scene_description,
          referenced_images: [],
          created_at: result.created_at,
        };

        set((state) => ({
          currentRoundSceneImage: newScene,
          eventSceneImage: newScene.stage === 'event' ? newScene : state.eventSceneImage,
          resultSceneImage: newScene.stage === 'result' ? newScene : state.resultSceneImage,
          roundSceneImages: state.roundSceneImages.some(s => s.week === newScene.week && s.round_number === roundNumber && s.stage === newScene.stage)
            ? state.roundSceneImages.map(s => s.week === newScene.week && s.round_number === roundNumber && s.stage === newScene.stage ? newScene : s)
            : [...state.roundSceneImages, newScene],
        }));

        clearReviewFailure(sceneKey(gameId, roundNumber, week, stage));
        console.log(`[generateRoundSceneImage] Scene generated: scene_id=${result.scene_id}`);
      } catch (err) {
        recordReviewFailure(sceneKey(gameId, roundNumber, week, stage), playerImageId ?? null, err as Error);
        console.error(`[generateRoundSceneImage] Failed:`, err);
      }
    },

    cancelSceneRead: () => {
      cancelRedraw();
      galleryVersion++;
      if (!activeRead && !get().isLoadingRoundSceneImage) return;
      activeRead?.cancel();
      activeRead = undefined;
      set({ isLoadingRoundSceneImage: false });
    },

    fetchRoundSceneImage: async (gameId, roundNumber, week, stage, options) => {
      if (!gameId) return;

      const referenceId = useImageStore.getState().selectedImageId;
      const key = makeRequestKey(gameId, roundNumber, week, referenceId, stage, options?.retry);
      const failureKey = sceneKey(gameId, roundNumber, week, stage);
      if (activeRead?.key === key) return activeRead.done;
      cancelRedraw();
      activeRead?.cancel();
      activeRead = undefined;
      if (options?.retry) {
        failedSceneRequests.delete(failureKey);
      } else if (failedSceneRequests.has(failureKey)) {
        set({ isLoadingRoundSceneImage: false });
        return;
      }

      const controller = new AbortController();
      sceneReadVersion++;
      let wake: (() => void) | undefined;
      let checkRequested = false;
      let stream: EventSource | null = null;
      const checkNow = () => {
        if (wake) wake();
        else checkRequested = true;
      };
      const onVisible = () => {
        if (!document.hidden) checkNow();
      };
      const read: SceneRead = {
        key,
        cancel: () => {
          controller.abort();
          wake?.();
          if (stream && stream === get().sseConnection) get().unsubscribeFromSceneImageEvents();
          document.removeEventListener('visibilitychange', onVisible);
          window.removeEventListener('online', checkNow);
        },
      };
      const isCurrent = () => activeRead === read && useImageStore.getState().selectedImageId === referenceId;
      activeRead = read;
      read.done = (async () => {
        const applyRoundScene = (scene: { scene_id: number; week?: number; round_number?: number; story_date?: string; day_index?: number; stage?: string | null; image_url: string; scene_description: string; created_at: string; referenced_images?: number[] }) => {
          const sceneWeek = scene.week ?? week;
          const sceneRound = scene.round_number ?? roundNumber;
          const sceneStage = scene.stage || stage || 'result';

          if (sceneWeek !== week || sceneRound !== roundNumber || (stage && sceneStage !== stage)) {
            console.warn("[fetchRoundSceneImage] Ignoring mismatched scene image response:", {
              requested: { week, roundNumber, stage },
              received: { week: sceneWeek, roundNumber: sceneRound, stage: sceneStage },
            });
            set({ isLoadingRoundSceneImage: false });
            return;
          }

          const sceneWithStage = latestRevision({
            scene_id: scene.scene_id,
            week: sceneWeek,
            round_number: sceneRound,
            story_date: scene.story_date,
            day_index: scene.day_index,
            stage: sceneStage,
            image_url: scene.image_url,
            scene_description: scene.scene_description,
            referenced_images: scene.referenced_images || [],
            created_at: scene.created_at,
          });

          set((state) => ({
            // ★ 只更新对应 stage 的图片，不更新 currentRoundSceneImage
            // currentRoundSceneImage 由 fetchAllRoundSceneImages 统一管理
            eventSceneImage: sceneWithStage.stage === 'event' ? sceneWithStage : state.eventSceneImage,
            resultSceneImage: sceneWithStage.stage === 'result' ? sceneWithStage : state.resultSceneImage,
            roundSceneImages: state.roundSceneImages.some(s => s.week === sceneWithStage.week && s.round_number === roundNumber && s.stage === sceneWithStage.stage)
              ? state.roundSceneImages.map(s => s.week === sceneWithStage.week && s.round_number === roundNumber && s.stage === sceneWithStage.stage ? sceneWithStage : s)
              : [...state.roundSceneImages, sceneWithStage],
            isLoadingRoundSceneImage: false,
            roundSceneError: null,
          }));
          clearReviewFailure(failureKey);
          failedSceneRequests.delete(sceneKey(gameId, sceneRound, sceneWeek, sceneStage));
        };

        const fetchRoundSceneOnce = (retry = false) => {
          const request = { retry, signal: controller.signal };
          return stage
            ? api.images.getRoundSceneImageByStage(gameId, roundNumber, stage, week, request)
            : api.images.getRoundSceneImage(gameId, roundNumber, week, request);
        };

        const startWatching = () => {
          // A stream may replay an obsolete attempt. Fetch the canonical scene
          // on notification instead of displaying an unverified replay.
          get().subscribeToSceneImageEvents(gameId, event => {
            if (event.week === week && event.round_number === roundNumber &&
                event.stage === (stage || 'result')) checkNow();
          });
          stream = get().sseConnection;
          document.addEventListener('visibilitychange', onVisible);
          window.addEventListener('online', checkNow);
        };

        const waitForCheck = (delay: number) => new Promise<void>(resolve => {
          if (checkRequested) {
            checkRequested = false;
            resolve();
            return;
          }
          const timer = setTimeout(checkNow, delay);
          wake = () => {
            clearTimeout(timer);
            wake = undefined;
            resolve();
          };
        });

        set((state) => ({
          isLoadingRoundSceneImage: true,
          roundSceneError: options?.retry ? null : state.roundSceneError,
          eventSceneImage: stage === 'event' && !matchesSceneKey(state.eventSceneImage, roundNumber, week, stage)
            ? null
            : state.eventSceneImage,
          resultSceneImage: stage === 'result' && !matchesSceneKey(state.resultSceneImage, roundNumber, week, stage)
            ? null
            : state.resultSceneImage,
          currentRoundSceneImage: !matchesSceneKey(state.currentRoundSceneImage, roundNumber, week, stage)
            ? null
            : state.currentRoundSceneImage,
        }));

        try {
          let missingReads = 0;
          for (let attempt = 0; isCurrent(); attempt++) {
            if (attempt > 0) {
              if (attempt === 1) startWatching();
              // Stay subscribed until delivery, a terminal error, or departure.
              // Slow down fallback reads after the first minute.
              await waitForCheck(attempt <= 12 ? 5000 : 10000);
              if (!isCurrent()) return;
            }
            try {
              const scene = await fetchRoundSceneOnce(attempt === 0 && options?.retry);
              if (!isCurrent()) return;
              if (scene && 'scene_id' in scene) {
                applyRoundScene(scene);
                return;
              }
              if (!scene || !('detail' in scene)) throw new Error("插画响应不完整");
              missingReads = 0;
              clearReviewFailure(failureKey);
            } catch (err) {
              if (!isCurrent()) return;
              const { status } = err as { status?: number };
              if (status === 202) continue;
              if (attempt > 0 && status === 404 && ++missingReads <= 3) continue;
              // Recover interrupted reads without retrying a generation failure.
              if (err instanceof TypeError || (err instanceof Error && err.name === 'AbortError')) continue;
              throw err;
            }
          }
        } catch (err) {
          if (!isCurrent()) return;
          const error = err as { status?: number; code?: string; message?: string };
          if (recordReviewFailure(failureKey, referenceId, error)) {
            set({ isLoadingRoundSceneImage: false, roundSceneError: null });
          } else if (error.status !== 404) {
            console.error(`[fetchRoundSceneImage] Failed:`, err);
            clearReviewFailure(failureKey);
            failedSceneRequests.add(failureKey);
            set({
              isLoadingRoundSceneImage: false,
              roundSceneError: error.message || "场景插画生成失败，请稍后重试",
            });
          } else {
            // 404 - 未找到且无法生成，停止加载
            set({ isLoadingRoundSceneImage: false });
          }
        } finally {
          if (activeRead === read) {
            read.cancel();
            activeRead = undefined;
            if (get().isLoadingRoundSceneImage) set({ isLoadingRoundSceneImage: false });
          }
        }
      })();

      return read.done;
    },

    fetchAllRoundSceneImages: async (gameId, currentRound, currentWeek) => {
      if (!gameId) return;

      const version = ++galleryVersion;
      const readVersion = sceneReadVersion;
      const duringRead = Boolean(activeRead);
      set({ isLoadingRoundSceneImage: true });

      try {
        const result = await api.images.getAllRoundSceneImages(gameId);
        if (version !== galleryVersion) return;
        const scenes: RoundSceneImage[] = (result.scenes || []).map(s => ({
          ...s,
          stage: s.stage || 'result',
          referenced_images: s.referenced_images || [],
        }));

        // A late gallery snapshot must not clear a pending or just-delivered scene.
        if (duringRead || activeRead || sceneReadVersion !== readVersion) {
          const latest = get().roundSceneImages;
          const missing = scenes.filter(scene => !latest.some(item =>
            matchesSceneKey(item, scene.round_number, scene.week, scene.stage)));
          set({ roundSceneImages: [...latest, ...missing], isLoadingRoundSceneImage: Boolean(activeRead) });
          return;
        }

        scenes.forEach(scene => {
          clearReviewFailure(sceneKey(gameId, scene.round_number, scene.week, scene.stage));
          failedSceneRequests.delete(sceneKey(gameId, scene.round_number, scene.week, scene.stage));
        });

        const currentEventScene = scenes.find(
          s => s.week === currentWeek && s.round_number === currentRound && s.stage === 'event'
        ) || null;
        const currentResultScene = scenes.find(
          s => s.week === currentWeek && s.round_number === currentRound && s.stage === 'result'
        ) || null;
        // ★ 只返回当前周次当前轮次的场景，不跨周次查找
        const currentScene = currentEventScene || currentResultScene || null;

        set({
          roundSceneImages: scenes,
          currentRoundSceneImage: currentScene,
          eventSceneImage: currentEventScene,
          resultSceneImage: currentResultScene,
          isLoadingRoundSceneImage: false,
          roundSceneError: null,
        });
      } catch (err) {
        console.error("[fetchAllRoundSceneImages] Failed:", err);
        if (!activeRead && version === galleryVersion) set({ isLoadingRoundSceneImage: false });
      }
    },

    regenerateRoundSceneImage: async ({ gameId, roundNumber, sceneId, storyText, characterSettings, playerName, userPrompt }) => {
      const { currentRoundSceneImage, eventSceneImage, resultSceneImage, isRegeneratingRoundScene } = get();
      // A stage-specific read does not populate the gallery's current image.
      // The server resolves the week and stage from the displayed scene ID.
      const scene = [currentRoundSceneImage, eventSceneImage, resultSceneImage].find(
        image => image?.round_number === roundNumber && (sceneId == null || image.scene_id === sceneId)
      );
      if (!gameId || !scene || isRegeneratingRoundScene) return;

      const version = ++redrawVersion;
      const cache = cacheVersion;
      const { playerImages, selectedImageIndex } = useImageStore.getState();
      set({ isRegeneratingRoundScene: true, roundSceneRegenerateError: null });

      try {
        const result = await api.images.regenerateRoundSceneImage({
          game_id: gameId,
          round_number: scene.round_number,
          story_text: storyText,
          character_settings: characterSettings,
          player_name: playerName,
          user_prompt: userPrompt,
          current_scene_id: scene.scene_id,
          player_image_id: (playerImages[selectedImageIndex] || playerImages[0])?.image_id,
        });
        if (cache !== cacheVersion) return;
        if (result.scene_id !== scene.scene_id || result.round_number !== scene.round_number ||
            (result.stage && result.stage !== scene.stage) ||
            (result.week != null && result.week !== scene.week)) {
          throw new Error("插画与当前场景不符，请刷新后重试");
        }

        const updatedScene: RoundSceneImage = {
          ...scene,
          scene_id: result.scene_id,
          image_url: result.image_url,
          scene_description: result.scene_description,
          referenced_images: [],
          created_at: result.created_at || new Date().toISOString(),
        };
        replaceOldCopies(scene, updatedScene);
        if (version === redrawVersion) set({ isRegeneratingRoundScene: false });
      } catch (err) {
        if (version !== redrawVersion) return;
        const errorMsg = err instanceof Error ? err.message : "场景插画重新生成失败";
        set({ isRegeneratingRoundScene: false, roundSceneRegenerateError: errorMsg });
      }
    },

    // ==================== History Scene Actions ====================
    fetchHistorySceneImage: async (gameId, week, round, stage) => {
      if (!gameId) return;

      const requestId = ++latestHistoryImageRequestId;
      set({ ...idleHistory, isLoadingHistoryImage: true, historySceneImage: null });

      try {
        const scene = stage
          ? await api.images.getRoundSceneImageByStage(gameId, round, stage, week, { lookupOnly: true })
          : await api.images.getRoundSceneImage(gameId, round, week, { lookupOnly: true });

        if (requestId !== latestHistoryImageRequestId) return;

        if (scene && scene.scene_id) {
          const image = historyImage(scene, gameId, week, round, stage);
          clearReviewFailure(historySceneKey(gameId, round, week, stage));
          publishHistoryImage(latestRevision(image));
        } else {
          set({ historySceneImage: null, isLoadingHistoryImage: false });
        }
      } catch (err) {
        if (requestId !== latestHistoryImageRequestId) return;

        const error = err as { status?: number };
        set({
          ...idleHistory,
          historySceneImage: null,
          historySceneError: error.status === 404 ? null : {
            kind: 'lookup', gameId, week, round, message: "暂时无法获取历史插画，请重试",
          },
        });
      }
    },

    generateHistorySceneImage: async ({ gameId, week, round, storyText, characterSettings, playerName, enableSceneImage, stage = 'result', storyDate, dayIndex }) => {
      const { playerImages, selectedImageIndex } = useImageStore.getState();

      if (!gameId || !storyText) {
        console.error("[generateHistorySceneImage] Missing gameId or storyText");
        return;
      }

      if (!enableSceneImage) {
        console.log("[generateHistorySceneImage] Scene image generation disabled");
        return;
      }

      if (get().isGeneratingHistoryImage || get().isRegeneratingHistoryImage) return;
      const requestId = ++latestHistoryImageRequestId;
      set({ ...idleHistory, isGeneratingHistoryImage: true });

      const playerImageId = (playerImages[selectedImageIndex] || playerImages[0])?.image_id;
      try {
        const result = await api.images.generateRoundSceneImage({
          game_id: gameId,
          round_number: round,
          story_text: storyText,
          character_settings: characterSettings,
          player_name: playerName,
          player_image_id: playerImageId,
          stage,
          week,
          story_date: storyDate,
          day_index: dayIndex,
        });

        if (requestId !== latestHistoryImageRequestId) return;
        const image = historyImage(result, gameId, week, round, stage);
        publishHistoryImage(image, true);
        clearReviewFailure(historySceneKey(gameId, round, week, stage));
      } catch (err) {
        if (requestId !== latestHistoryImageRequestId) return;
        const key = historySceneKey(gameId, round, week, stage);
        if (recordReviewFailure(key, playerImageId ?? null, err as Error, storyText)) {
          set({ isGeneratingHistoryImage: false });
          throw err;
        }
        const message = err instanceof Error ? err.message : "历史场景插画生成失败";
        set({ ...idleHistory, historySceneError: { kind: 'generate', gameId, week, round, message } });
      }
    },

    regenerateHistorySceneImage: async ({ gameId, week, round, storyText, characterSettings, playerName, userPrompt, sceneId }) => {
      const { playerImages, selectedImageIndex } = useImageStore.getState();

      const { historySceneImage: scene, isRegeneratingHistoryImage, isGeneratingHistoryImage } = get();
      if (!gameId || isRegeneratingHistoryImage || isGeneratingHistoryImage ||
          !scene || scene.scene_id !== sceneId || !matchesSceneKey(scene, round, week)) return;

      const requestId = ++latestHistoryImageRequestId;
      const cache = cacheVersion;
      set({ ...idleHistory, isRegeneratingHistoryImage: true });

      try {
        const selectedImage = playerImages[selectedImageIndex] || playerImages[0];
        const playerImageId = selectedImage?.image_id;

        const result = await api.images.regenerateRoundSceneImage({
          game_id: gameId,
          round_number: round,
          story_text: storyText,
          character_settings: characterSettings,
          player_name: playerName,
          user_prompt: userPrompt,
          current_scene_id: sceneId,
          player_image_id: playerImageId,
        });

        if (cache !== cacheVersion) return;
        const saved = historyImage(result, gameId, week, round, scene.stage, scene);
        if (requestId !== latestHistoryImageRequestId) {
          replaceOldCopies(scene, saved);
          return;
        }
        publishHistoryImage(saved, true);
      } catch (err) {
        if (requestId !== latestHistoryImageRequestId) return;
        const message = err instanceof Error ? err.message : "历史场景插画重新生成失败";
        set({ ...idleHistory, historySceneError: { kind: 'regenerate', gameId, week, round, message } });
      }
    },

    setHistorySceneImage: (image) => {
      latestHistoryImageRequestId++;
      if (image) {
        publishHistoryImage(latestRevision(image));
      } else {
        set({ ...idleHistory, historySceneImage: null });
      }
    },

    // ==================== Cache Actions ====================
    clearImageCache: () => {
      cacheVersion++;
      get().cancelSceneRead();
      latestHistoryImageRequestId++;
      console.log("[clearImageCache] Clearing image cache...");
      failedSceneRequests.clear();
      set({
        reviewFailures: {},
        roundSceneImages: [],
        currentRoundSceneImage: null,
        eventSceneImage: null,
        resultSceneImage: null,
        isLoadingRoundSceneImage: false,
        roundSceneError: null,
        isRegeneratingRoundScene: false,
        roundSceneRegenerateError: null,
        historySceneImage: null,
        ...idleHistory,
      });
      useImageStore.getState().clearCache?.();
      console.log("[clearImageCache] Image cache cleared");
    },

    invalidateSceneImage: (week, roundNumber, stage) => {
      // P-修复：单图失败只失效该 (week, round, stage) 的场景，不再清空全部图片缓存。
      console.log(`[invalidateSceneImage] Invalidating scene week=${week} round=${roundNumber} stage=${stage}`);
      const matches = (img: RoundSceneImage | null) =>
        img && img.week === week && img.round_number === roundNumber && img.stage === stage
          ? null
          : img;
      set((state) => ({
        roundSceneImages: state.roundSceneImages.filter(
          (img) => !(img.week === week && img.round_number === roundNumber && img.stage === stage)
        ),
        currentRoundSceneImage: matches(state.currentRoundSceneImage),
        eventSceneImage: matches(state.eventSceneImage),
        resultSceneImage: matches(state.resultSceneImage),
      }));
    },

    clearCurrentRoundImages: () => {
      cacheVersion++;
      get().cancelSceneRead();
      set({
        roundSceneImages: [],
        currentRoundSceneImage: null,
        eventSceneImage: null,
        resultSceneImage: null,
        roundSceneError: null,
      });
    },

    // ==================== SSE Actions ====================
    subscribeToSceneImageEvents: (gameId, notify) => {
      const { sseConnection } = get();

      // 关闭已有连接
      if (sseConnection) {
        sseConnection.close();
      }

      if (typeof window === "undefined" || typeof EventSource === "undefined") return;

      const url = `/api/images/scene/events/${gameId}`;
      console.log(`[SSE] Connecting to ${url}`);

      let es: EventSource;
      try {
        es = new EventSource(url);
      } catch {
        // Browsers may disable streaming. The timed reads still run.
        return;
      }

      es.onopen = () => {
        console.log(`[SSE] Connected for game ${gameId}`);
      };

      es.onmessage = (event) => {
        try {
          const data: SceneImageSSEEvent = JSON.parse(event.data);
          console.log(`[SSE] Received event: type=${data.type}, game=${data.game_id}, round=${data.round_number}, stage=${data.stage}`);

          if (get().sseConnection !== es || data.game_id !== gameId) return;
          if (data.type !== "scene_image_ready" && data.type !== "scene_image_failed") return;
          if (notify) return notify(data);

          if (data.type === "scene_image_failed") {
            console.warn(`[SSE] Scene generation failed: code=${data.code}`);
            const key = sceneKey(data.game_id, data.round_number, data.week, data.stage);
            const referenceId = data.player_image_id ?? null;
            if (data.code === 'image_content_rejected' && referenceId !== useImageStore.getState().selectedImageId) return;
            if (recordReviewFailure(key, referenceId, data)) {
              set({ isLoadingRoundSceneImage: false, roundSceneError: null });
              return;
            }
            clearReviewFailure(key);
            failedSceneRequests.add(key);
            set({
              isLoadingRoundSceneImage: false,
              roundSceneError: data.message || "场景插画生成失败，请稍后重试",
            });
            return;
          }

          if (data.type === "scene_image_ready") {
            clearReviewFailure(sceneKey(data.game_id, data.round_number, data.week, data.stage));
            failedSceneRequests.delete(sceneKey(data.game_id, data.round_number, data.week, data.stage));
            const newScene: RoundSceneImage = {
              scene_id: data.scene_id ?? 0,
              week: data.week,
              round_number: data.round_number,
              stage: data.stage,
              image_url: data.image_url || "",
              scene_description: data.scene_description || "",
              referenced_images: [],
              created_at: data.timestamp,
            };

            set((state) => {
              const updates: Partial<SceneImageState> = {
                isLoadingRoundSceneImage: false,
                roundSceneError: null,
                roundSceneImages: state.roundSceneImages.some(
                  (s) => s.week === newScene.week && s.round_number === newScene.round_number && s.stage === newScene.stage
                )
                  ? state.roundSceneImages.map((s) =>
                      s.week === newScene.week && s.round_number === newScene.round_number && s.stage === newScene.stage
                        ? newScene
                        : s
                    )
                  : [...state.roundSceneImages, newScene],
              };

              // 更新当前轮次对应 stage 的图片
              if (newScene.stage === "event") {
                updates.eventSceneImage = newScene;
              } else if (newScene.stage === "result") {
                updates.resultSceneImage = newScene;
              }

              // 如果当前轮次没有明确区分 event/result，也更新 currentRoundSceneImage
              updates.currentRoundSceneImage = newScene;

              return updates;
            });

            console.log(`[SSE] Scene image updated: week=${data.week}, round=${data.round_number}, stage=${data.stage}`);
          }
        } catch (err) {
          console.error("[SSE] Failed to parse event:", err);
        }
      };

      es.onerror = (err) => {
        console.warn("[SSE] Connection error:", err);
        // EventSource 会自动重连，无需手动处理
      };

      set({ sseConnection: es });
    },

    unsubscribeFromSceneImageEvents: () => {
      const { sseConnection } = get();
      if (sseConnection) {
        console.log("[SSE] Closing connection");
        sseConnection.close();
        set({ sseConnection: null });
      }
    },
  }})
;

// Scene coordinates can repeat across saves. Invalidate pending requests even
// when the reader switches away and back before a response arrives.
useSessionStore.subscribe((state, previous) => {
  if (state.gameId !== previous.gameId) {
    const scenes = useSceneImageStore.getState();
    scenes.setHistorySceneImage(null);
    scenes.clearCurrentRoundImages();
  }
});
