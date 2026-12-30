/**
 * useImageStore — 图片相关状态
 *
 * 管理玩家形象、开场插画等图片状态
 *
 * ★ 注意：此 store 不再持久化到 localStorage
 * - 玩家形象在页面加载时从服务器重新获取
 * - 场景插画相关状态由 useGameStore 管理
 */
import { create } from "zustand";
import type { ImageResponse, OpeningIllustrationResponse, CharacterSettings, EraSetting } from "@/lib/types";
import api, { type PortraitCandidateState, type PortraitImageGenerationJob } from "@/lib/api";
import { collectionSource, useSessionStore, type SessionState } from "./useSessionStore";

const portraitSource = () => collectionSource(useSessionStore.getState());
export function isRewoundSession({ playerState }: SessionState) {
  const branch = playerState?.save_branch;
  return Boolean(branch && branch !== "original");
}
const PORTRAIT_JOB_POLL_INTERVAL_MS = 3_000;
let portraitJobPollTimer: ReturnType<typeof setTimeout> | null = null;
let activePortraitJobGameId: number | null = null;
let portraitRead = 0;
let confirmedPortrait: { game_id: number; image_id: number } | null = null;

function clearPortraitJobPollTimer(): void {
  if (portraitJobPollTimer !== null) {
    clearTimeout(portraitJobPollTimer);
    portraitJobPollTimer = null;
  }
}

function getPlayerImageErrorMessage(error: unknown, fallback: string): string {
  if (error instanceof Error) {
    const message = error.message.trim();
    if (/failed to fetch|networkerror|load failed/i.test(message)) {
      return "人物形象服务暂时无法连接，请检查网络后重试。";
    }
    if (/abort|timeout|timed out/i.test(message)) {
      return "人物形象生成超时，请稍后重试。";
    }
    if (message) {
      return message;
    }
  }
  return fallback;
}

// 场景插画类型（导出供 useGameStore 使用）
export interface RoundSceneImage {
  scene_id: number;
  week: number;
  round_number: number;
  story_date?: string;
  day_index?: number;
  stage: string;
  image_url: string;
  scene_description: string;
  referenced_images: number[];
  created_at: string;
}

// A returned file ends the wait even if it still needs an explicit choice.
function hasDeliveredPortrait(state: ImageState, id: number | null | undefined) {
  return state.playerImages.some(image => image.image_id === id) ||
    (state.loadedPortraitSource === portraitSource() && state.galleryPortraits.some(image => image.image_id === id));
}

export function isViewOnlyPortrait(image: ImageResponse) {
  return image.entity_key === "player_gallery_view_only";
}

function viewOnlyIds(images: ImageResponse[]) {
  return new Set(images.filter(isViewOnlyPortrait).map(row => row.image_id));
}

// Legacy consumers use playerImages[0] for portraits and illustration
// references. A gallery entry may join that list only after server selection.
function portraitState(
  rows: ImageResponse[],
  requested: number | null,
  previous: ImageResponse | null,
  confirmed: number | null = null,
) {
  const archived = viewOnlyIds(rows);
  const galleryPortraits = rows.filter(row => isViewOnlyPortrait(row) ||
    (row.entity_key === "player_gallery" && !archived.has(row.image_id) &&
      (row.image_id !== confirmed || row.image_id !== requested)));
  const hidden = (id: number | null) => galleryPortraits.some(row => row.image_id === id);
  const playerImages = galleryPortraits.length ? rows.filter(row => !hidden(row.image_id)) : rows;
  const choice = hidden(requested) ? null : requested;
  const selected = playerImages.find(row => row.image_id === choice) ??
    (choice === null ? playerImages[0] : previous && !hidden(previous.image_id) ? previous : null);
  return {
    galleryPortraits, playerImages, playerImage: selected ?? null,
    selectedImageId: selected?.image_id ?? choice,
    selectedImageIndex: Math.max(0, playerImages.findIndex(row => row.image_id === selected?.image_id)),
  };
}

interface ImageState {
  // 玩家形象
  playerImage: ImageResponse | null;
  playerImages: ImageResponse[];
  galleryPortraits: ImageResponse[];
  loadedPortraitSource: string | null;
  selectedImageIndex: number;
  selectedImageId: number | null;
  portraitCandidates: PortraitCandidateState | null;
  isGeneratingImage: boolean;
  imageGenerationError: string | null;
  portraitImageJob: PortraitImageGenerationJob | null;
  isLoadingPlayerImages: boolean;  // ★ 加载玩家图片中
  imageFeedback: string;

  // 开场插画
  openingIllustration: OpeningIllustrationResponse | null;
  isGeneratingIllustration: boolean;
  illustrationError: string | null;

  enqueuePortraitCandidates: (gameId: number, mode: 'initial' | 'fresh') => Promise<void>;
  refreshPortraitCandidates: (gameId: number) => Promise<void>;
  retryMissingPortraitSlots: (batchId: number) => Promise<void>;
  selectPlayerImage: (imageId: number) => Promise<void>;

  // Actions — Player Image
  setPlayerImage: (image: ImageResponse | null) => void;
  setPlayerImages: (images: ImageResponse[]) => void;
  setSelectedImageIndex: (index: number) => void;
  setIsGeneratingImage: (isGenerating: boolean) => void;
  setImageFeedback: (feedback: string) => void;
  generatePlayerImage: (gameId: number, playerName: string, characterSettings: CharacterSettings, feedback?: string) => Promise<void>;
  refreshPortraitImageJob: (gameId: number) => Promise<void>;
  stopPortraitImagePolling: () => void;
  regeneratePlayerImage: (feedback: string) => Promise<void>;
  regenerateFreshPlayerImage: () => Promise<void>;
  // ★ 从服务器重新加载玩家形象
  loadPlayerImages: (gameId: number) => Promise<void>;

  // Actions — Opening Illustration
  setOpeningIllustration: (illustration: OpeningIllustrationResponse | null) => void;
  setIsGeneratingIllustration: (isGenerating: boolean) => void;
  setIllustrationError: (error: string | null) => void;
  generateOpeningIllustration: (gameId: number, openingStory: string, characterSettings: CharacterSettings, playerName: string) => Promise<void>;
  regenerateOpeningIllustration: (gameId: number, openingStory: string, characterSettings: CharacterSettings, playerName: string, userPrompt: string) => Promise<void>;

  // Actions — Cache
  clearCache: () => void;
}

export const useImageStore = create<ImageState>()(
  (set, get) => ({
    // 玩家形象初始状态
    playerImage: null,
    playerImages: [],
    galleryPortraits: [],
    loadedPortraitSource: null,
    selectedImageIndex: 0,
    selectedImageId: null,
    portraitCandidates: null,
    isGeneratingImage: false,
    imageGenerationError: null,
    portraitImageJob: null,
    isLoadingPlayerImages: false,  // ★ 初始不处于加载状态
    imageFeedback: "",

    // 开场插画初始状态
    openingIllustration: null,
    isGeneratingIllustration: false,
    illustrationError: null,

    // Player Image Actions
    setPlayerImage: (image) => set({
      ...portraitState(image ? [image] : [], image?.image_id ?? null, null),
      imageGenerationError: image ? null : get().imageGenerationError,
    }),
    setPlayerImages: (images) => set((state) => ({
      ...portraitState(images, state.selectedImageId, state.playerImage),
      loadedPortraitSource: portraitSource(),
    })),
    // Compatibility for consumers that already have a server-confirmed index.
    setSelectedImageIndex: (index) => set((state) => ({ selectedImageIndex: index,
      selectedImageId: state.playerImages[index]?.image_id ?? null, playerImage: state.playerImages[index] || null })),
    selectPlayerImage: async (imageId) => {
      const source = portraitSource();
      const activeBefore = activePortraitJobGameId;
      const clickBefore = confirmedPortrait;
      const { playerImages, galleryPortraits } = get();
      const image = [...playerImages, ...galleryPortraits].find(row => row.image_id === imageId);
      if (!image?.game_id) throw new Error("图片不属于当前游戏");
      if (isViewOnlyPortrait(image)) return;
      if (galleryPortraits.includes(image) && get().loadedPortraitSource !== source) return;
      const result = await api.images.selectPortrait(image.game_id, imageId);
      if (source !== portraitSource()) return;
      if (result.game_id !== image.game_id || result.image_id !== imageId) return;
      if (activePortraitJobGameId !== activeBefore && activePortraitJobGameId !== result.game_id) return;
      const current = get();
      const rows = [...current.playerImages, ...current.galleryPortraits];
      const target = rows.find(row => row.game_id === result.game_id && row.image_id === imageId);
      if (!target || isViewOnlyPortrait(target)) return;
      const refreshed = target !== image && (galleryPortraits.includes(image) || current.galleryPortraits.includes(target));
      const superseded = clickBefore !== confirmedPortrait && confirmedPortrait?.game_id === result.game_id;
      if (refreshed || superseded) {
        // A delayed receipt cannot establish which choice committed last.
        if (activePortraitJobGameId === result.game_id) await current.loadPlayerImages(result.game_id);
        return;
      }
      confirmedPortrait = result;
      set({
        ...portraitState(rows, imageId, null, imageId),
        portraitCandidates: current.portraitCandidates ? { ...current.portraitCandidates, selected_image_id: imageId } : null,
      });
    },
    enqueuePortraitCandidates: async (gameId, mode) => {
      if (!gameId) throw new Error("游戏ID不存在，请先完成角色创建");
      const previousBatch = get().portraitCandidates?.batch_id;
      activePortraitJobGameId = gameId;
      clearPortraitJobPollTimer();
      set({ isGeneratingImage: true, imageGenerationError: null, portraitImageJob: null });
      let batch: PortraitCandidateState;
      try {
        batch = await api.images.enqueuePortraitCandidates(gameId, mode);
      } catch (error) {
        const recovered = await api.images.getPortraitCandidates(gameId).catch(() => undefined);
        if (activePortraitJobGameId !== gameId) return;
        if (!recovered || (mode === 'fresh' && recovered.batch_id === previousBatch &&
            recovered.status !== 'queued' && recovered.status !== 'running')) {
          set({ ...(recovered === null ? { portraitCandidates: null } : {}),
            isGeneratingImage: false, imageGenerationError: getPlayerImageErrorMessage(error, "人物形象生成失败") });
          throw error;
        }
        batch = recovered;
      }
      if (activePortraitJobGameId !== gameId) return;
      set({ portraitCandidates: batch, isGeneratingImage: batch.status === 'queued' || batch.status === 'running' });
      if (batch.status === 'queued' || batch.status === 'running') {
        portraitJobPollTimer = setTimeout(() => { void get().refreshPortraitCandidates(gameId); }, PORTRAIT_JOB_POLL_INTERVAL_MS);
      } else {
        await get().loadPlayerImages(gameId);
      }
    },
    refreshPortraitCandidates: async (gameId) => {
      activePortraitJobGameId = gameId;
      clearPortraitJobPollTimer();
      await get().loadPlayerImages(gameId);
      if (activePortraitJobGameId !== gameId) return;
      const batch = get().portraitCandidates;
      const awaitingImages = batch?.slots.some(slot => slot.status === 'ready' && !hasDeliveredPortrait(get(), slot.image_id));
      if (batch?.status === 'queued' || batch?.status === 'running' || awaitingImages) {
        set({ isGeneratingImage: batch?.status === 'queued' || batch?.status === 'running' });
        portraitJobPollTimer = setTimeout(() => { void get().refreshPortraitCandidates(gameId); }, PORTRAIT_JOB_POLL_INTERVAL_MS);
      } else {
        set({ isGeneratingImage: false });
      }
    },
    retryMissingPortraitSlots: async (batchId) => {
      const current = get().portraitCandidates;
      if (!current || current.batch_id !== batchId) throw new Error("候选批次不存在，请刷新状态");
      activePortraitJobGameId = current.game_id;
      clearPortraitJobPollTimer();
      try {
        const batch = await api.images.retryMissingPortraitSlots(batchId);
        if (activePortraitJobGameId !== current.game_id) return;
        set({ portraitCandidates: batch, portraitImageJob: null, isGeneratingImage: true, imageGenerationError: null });
        portraitJobPollTimer = setTimeout(() => { void get().refreshPortraitCandidates(current.game_id); }, PORTRAIT_JOB_POLL_INTERVAL_MS);
      } catch (error) {
        await get().refreshPortraitCandidates(current.game_id);
        if (get().portraitCandidates?.status !== 'queued' && get().portraitCandidates?.status !== 'running') throw error;
      }
    },
    setIsGeneratingImage: (isGenerating) => set({ isGeneratingImage: isGenerating }),
    setImageFeedback: (feedback) => set({ imageFeedback: feedback }),

    generatePlayerImage: async (gameId, playerName, characterSettings, feedback) => {
      if (!gameId) {
        throw new Error("游戏ID不存在，请先完成角色创建");
      }
      if (!playerName) {
        throw new Error("请先输入角色姓名");
      }

      activePortraitJobGameId = gameId;
      clearPortraitJobPollTimer();
      set({
        isGeneratingImage: true,
        imageGenerationError: null,
        imageFeedback: feedback || "",
      });

      try {
        const era = characterSettings.era as EraSetting | undefined;
        const gender = characterSettings.gender as { gender?: string } | undefined;
        const age = characterSettings.age as { age?: number; age_range?: string } | undefined;
        const world = characterSettings.world as { cultural_context?: string; special_features?: string } | undefined;

        const parts: string[] = [];
        if (age) {
          if (typeof age.age === "number") {
            parts.push(`${age.age}岁`);
          } else if (age.age_range) {
            parts.push(String(age.age_range));
          }
        }
        if (gender && gender.gender) {
          parts.push(String(gender.gender));
        }
        if (world) {
          if (world.cultural_context) parts.push(String(world.cultural_context));
          if (world.special_features) parts.push(String(world.special_features));
        }

        const description = parts.join("，") || "一个普通人";
        const eraName = era?.era_name || era?.era_description || "现代";

        const extraContext = {
          characterSettings: { era: characterSettings.era, age: characterSettings.age, gender: characterSettings.gender, world: characterSettings.world },
          origin_revision: characterSettings.story_origin?.revision,
          playerName,
          feedback,
        };

        const job = await api.images.enqueueCharacterPortrait({
          game_id: gameId,
          image_type: "character",
          entity_name: playerName,
          description,
          entity_key: "player_main",
          era: String(eraName),
          extra_context: extraContext,
          feedback,
        });

        if (activePortraitJobGameId !== gameId) return;

        set({
          portraitImageJob: job,
          isGeneratingImage: job.status === "queued" || job.status === "running",
          imageGenerationError: null,
        });
        if (job.status === "succeeded") {
          await get().loadPlayerImages(gameId);
          set({ isGeneratingImage: false, imageFeedback: "" });
        } else if (job.status === "failed") {
          set({ isGeneratingImage: false, imageGenerationError: job.error_message || "人物形象生成失败" });
        } else {
          clearPortraitJobPollTimer();
          portraitJobPollTimer = setTimeout(() => {
            portraitJobPollTimer = null;
            void get().refreshPortraitImageJob(gameId);
          }, PORTRAIT_JOB_POLL_INTERVAL_MS);
        }
      } catch (err) {
        console.error("[generatePlayerImage] Failed:", err);
        if (activePortraitJobGameId !== gameId) return;
        await get().refreshPortraitImageJob(gameId);
        const recoveredJob = get().portraitImageJob;
        if (recoveredJob && (recoveredJob.status === "queued" || recoveredJob.status === "running" || recoveredJob.status === "succeeded")) {
          return;
        }
        set({
          isGeneratingImage: false,
          imageGenerationError: getPlayerImageErrorMessage(err, "人物形象生成失败"),
        });
        throw err;
      }
    },

    refreshPortraitImageJob: async (gameId) => {
      if (!gameId) return;

      activePortraitJobGameId = gameId;
      clearPortraitJobPollTimer();
      try {
        const job = await api.images.getLatestCharacterPortraitJob(gameId);
        if (activePortraitJobGameId !== gameId) return;
        // A restored batch can be complete while a later feedback edit is running.
        // Discover the latest durable task before choosing the polling lifecycle.
        const batch = get().portraitCandidates;
        if (batch?.game_id === gameId && (!job || job.job_id === batch.job_id)) {
          set({ portraitImageJob: job });
          await get().refreshPortraitCandidates(gameId);
          return;
        }
        if (!job) {
          clearPortraitJobPollTimer();
          set({ portraitImageJob: null, isGeneratingImage: false });
          return;
        }

        set({ portraitImageJob: job });
        if (job.status === "succeeded") {
          clearPortraitJobPollTimer();
          await get().loadPlayerImages(gameId);
          if (activePortraitJobGameId !== gameId) return;
          if (!hasDeliveredPortrait(get(), job.image_id)) {
            set({ isGeneratingImage: true, imageGenerationError: null });
            portraitJobPollTimer = setTimeout(() => {
              portraitJobPollTimer = null;
              if (activePortraitJobGameId === gameId) {
                void get().refreshPortraitImageJob(gameId);
              }
            }, PORTRAIT_JOB_POLL_INTERVAL_MS);
            return;
          }
          set({ isGeneratingImage: false, imageGenerationError: null, imageFeedback: "" });
          return;
        }
        if (job.status === "failed") {
          clearPortraitJobPollTimer();
          set({
            isGeneratingImage: false,
            imageGenerationError: job.error_message || "人物形象生成失败，请稍后重试",
          });
          return;
        }

        if (get().portraitCandidates) await get().loadPlayerImages(gameId);
        set({ isGeneratingImage: true, imageGenerationError: null });
        clearPortraitJobPollTimer();
        portraitJobPollTimer = setTimeout(() => {
          portraitJobPollTimer = null;
          if (activePortraitJobGameId === gameId) {
            void get().refreshPortraitImageJob(gameId);
          }
        }, PORTRAIT_JOB_POLL_INTERVAL_MS);
      } catch (err) {
        if (activePortraitJobGameId !== gameId) return;
        console.warn("[refreshPortraitImageJob] Unable to refresh durable job", err);
        if (get().portraitImageJob?.status === "queued" || get().portraitImageJob?.status === "running" ||
            get().portraitCandidates?.status === "queued" || get().portraitCandidates?.status === "running") {
          clearPortraitJobPollTimer();
          portraitJobPollTimer = setTimeout(() => {
            portraitJobPollTimer = null;
            if (activePortraitJobGameId === gameId) {
              void get().refreshPortraitImageJob(gameId);
            }
          }, PORTRAIT_JOB_POLL_INTERVAL_MS);
        }
      }
    },

    stopPortraitImagePolling: () => {
      activePortraitJobGameId = null;
      portraitRead++;
      confirmedPortrait = null;
      clearPortraitJobPollTimer();
    },

    regeneratePlayerImage: async (feedback) => {
      const { playerImages, selectedImageIndex } = get();
      const selectedImage = playerImages[selectedImageIndex] || playerImages[0];

      if (!selectedImage) {
        throw new Error("没有可重新生成的图片");
      }

      const gameId = selectedImage.game_id;
      if (!gameId) throw new Error("图片所属游戏不存在");
      activePortraitJobGameId = gameId;
      clearPortraitJobPollTimer();

      set({ isGeneratingImage: true, imageGenerationError: null, imageFeedback: feedback });

      try {
        const job = await api.images.enqueueCharacterRegeneration(selectedImage.image_id, feedback);
        if (activePortraitJobGameId !== gameId) return;
        set({
          portraitImageJob: job,
          isGeneratingImage: job.status === "queued" || job.status === "running",
        });
        if (job.status === "queued" || job.status === "running") {
          portraitJobPollTimer = setTimeout(() => {
            portraitJobPollTimer = null;
            void get().refreshPortraitImageJob(gameId);
          }, PORTRAIT_JOB_POLL_INTERVAL_MS);
        } else {
          await get().refreshPortraitImageJob(gameId);
        }
      } catch (err) {
        console.error("[regeneratePlayerImage] Failed:", err);
        if (activePortraitJobGameId !== gameId) return;
        const recovered = await api.images.getLatestCharacterPortraitJob(gameId).catch(() => null);
        if (recovered && (
          recovered.status === "queued" || recovered.status === "running" ||
          (recovered.status === "succeeded" && recovered.image_id !== selectedImage.image_id)
        )) {
          set({ portraitImageJob: recovered });
          await get().refreshPortraitImageJob(gameId);
          return;
        }
        set({
          isGeneratingImage: false,
          imageGenerationError: getPlayerImageErrorMessage(err, "人物形象重新生成失败"),
        });
        throw err;
      }
    },

    regenerateFreshPlayerImage: async () => {
      const selectedImage = get().playerImage ?? get().playerImages.find(image => image.image_id === get().selectedImageId) ?? get().playerImages[0];
      if (!selectedImage) throw new Error("没有可重新生成的图片");
      if (!selectedImage.game_id) throw new Error("图片所属游戏不存在");
      await get().enqueuePortraitCandidates(selectedImage.game_id, 'fresh');
    },

    loadPlayerImages: async (gameId) => {
      if (!gameId) return;
      activePortraitJobGameId = gameId;
      const source = portraitSource();
      const read = ++portraitRead;
      const clickBefore = confirmedPortrait;
      const selectedBefore = get().selectedImageId;
      set({ isLoadingPlayerImages: true, loadedPortraitSource: null });
      try {
        const result = await api.images.listByGame(gameId, "character");
        const images = (result.images ?? []).filter(image =>
          image.entity_key === "player_main" || image.entity_key === "player_gallery" ||
          isViewOnlyPortrait(image) || (!image.entity_key && image.entity_name))
          .map(image => ({ ...image, game_id: gameId }));

        // Revoke old access immediately. A pending PUT can finish while the
        // selection and batch reads are still in flight.
        const archived = viewOnlyIds(images);
        if (archived.size && read === portraitRead && activePortraitJobGameId === gameId && source === portraitSource()) {
          const before = get();
          const keep = (row: ImageResponse) => !archived.has(row.image_id);
          const playerImages = before.playerImages.filter(keep);
          const galleryPortraits = before.galleryPortraits.filter(keep);
          const revoked = (before.selectedImageId !== null && archived.has(before.selectedImageId)) ||
            (before.playerImage && !keep(before.playerImage));
          if (revoked || playerImages.length !== before.playerImages.length ||
              galleryPortraits.length !== before.galleryPortraits.length) {
            set({
              playerImages, galleryPortraits,
              selectedImageIndex: Math.max(0, playerImages.findIndex(row => row.image_id === before.selectedImageId)),
              ...(revoked && { selectedImageId: null, playerImage: null }),
            });
          }
        }
        // A failed state request must not erase a known batch or a confirmed selection.
        const [candidateResult, selection] = await Promise.all([
          api.images.getPortraitCandidates(gameId).catch(() => undefined),
          api.images.getSelectedPortrait(gameId).catch(() => undefined),
        ]);
        if (read !== portraitRead || activePortraitJobGameId !== gameId) return;
        if (source !== portraitSource()) {
          set({ isLoadingPlayerImages: false });
          return;
        }
        const batch = candidateResult?.batch_id ? candidateResult : candidateResult === null ? null : get().portraitCandidates;
        // A selection confirmed while these reads were in flight takes precedence.
        const current = get();
        const click = confirmedPortrait !== clickBefore && confirmedPortrait?.game_id === gameId
          ? confirmedPortrait : null;
        const changed = current.selectedImageId !== selectedBefore && current.playerImage?.game_id === gameId;
        const selectedId = click?.image_id ?? (changed ? current.selectedImageId :
          selection === null ? null : selection?.image_id ?? batch?.selected_image_id ?? current.selectedImageId);
        const confirmed = click?.image_id ?? (selection?.game_id === gameId ? selection.image_id : null);
        const previous = current.playerImage?.game_id === gameId ? current.playerImage : null;
        set({
          ...portraitState(images, selectedId, previous, confirmed),
          loadedPortraitSource: source,
          portraitCandidates: batch ?? null, isLoadingPlayerImages: false,
          imageGenerationError: batch?.error_message ?? null,
        });
      } catch (error) {
        if (read !== portraitRead || activePortraitJobGameId !== gameId) return;
        set({ isLoadingPlayerImages: false, imageGenerationError: "暂时无法刷新人物形象，请刷新状态继续查看。" });
      }
    },

    // Opening Illustration Actions
    setOpeningIllustration: (illustration) => set({ openingIllustration: illustration }),
    setIsGeneratingIllustration: (isGenerating) => set({ isGeneratingIllustration: isGenerating }),
    setIllustrationError: (error) => set({ illustrationError: error }),

    generateOpeningIllustration: async (gameId, openingStory, characterSettings, playerName) => {
      if (!gameId || !openingStory) {
        console.error("[generateOpeningIllustration] Missing gameId or openingStory");
        return;
      }

      set({ isGeneratingIllustration: true, illustrationError: null });

      try {
        const { playerImages, selectedImageIndex } = get();
        const selectedImage = playerImages[selectedImageIndex] || playerImages[0];
        const playerImageId = selectedImage?.image_id;

        const result = await api.images.generateOpeningIllustration({
          game_id: gameId,
          story_text: openingStory,
          character_settings: characterSettings,
          player_name: playerName,
          player_image_id: playerImageId,
        });

        set({ openingIllustration: result, isGeneratingIllustration: false });
      } catch (err) {
        const errorMsg = err instanceof Error ? err.message : "插画生成失败";
        set({ isGeneratingIllustration: false, illustrationError: errorMsg });
      }
    },

    regenerateOpeningIllustration: async (gameId, openingStory, characterSettings, playerName, userPrompt) => {
      const { openingIllustration, playerImages, selectedImageIndex } = get();

      if (!gameId || !openingStory || !openingIllustration) {
        console.error("[regenerateOpeningIllustration] Missing required data");
        return;
      }

      set({ isGeneratingIllustration: true, illustrationError: null });

      try {
        const selectedImage = playerImages[selectedImageIndex] || playerImages[0];
        const playerImageId = selectedImage?.image_id;

        const result = await api.images.regenerateOpeningIllustration({
          game_id: gameId,
          story_text: openingStory,
          character_settings: characterSettings,
          player_name: playerName,
          player_image_id: playerImageId,
          user_prompt: userPrompt,
          current_illustration_id: openingIllustration.image_id,
        });

        set({ openingIllustration: result, isGeneratingIllustration: false });
      } catch (err) {
        const errorMsg = err instanceof Error ? err.message : "插画重新生成失败";
        set({ isGeneratingIllustration: false, illustrationError: errorMsg });
      }
    },

    // ★ 清理缓存
    clearCache: () => {
      get().stopPortraitImagePolling();
      set({
        playerImage: null,
        playerImages: [],
        galleryPortraits: [],
        loadedPortraitSource: null,
        selectedImageIndex: 0,
        selectedImageId: null,
        portraitCandidates: null,
        portraitImageJob: null,
        isLoadingPlayerImages: false,
        isGeneratingImage: false,
        imageGenerationError: null,
        imageFeedback: "",
        openingIllustration: null,
        isGeneratingIllustration: false,
        illustrationError: null,
      });
    },
  })
);

// An explicitly selected old portrait can subsequently come back as player_main.
// Drop the previous branch's references even if the collection is closed.
useSessionStore.subscribe((next, previous) => {
  if (collectionSource(next) !== collectionSource(previous) &&
      (isRewoundSession(previous) || isRewoundSession(next))) {
    useImageStore.getState().clearCache();
  }
});
