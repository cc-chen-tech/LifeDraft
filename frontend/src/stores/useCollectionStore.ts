/**
 * useCollectionStore — 收集系统状态
 *
 * 管理人物、物品和标志物收集数据
 */
import { create } from "zustand";
import type { CharacterCollectionItem, ItemCollectionItem, LandmarkCollectionItem, CollectionResponse, CollectionImageStatus, RecognizedEntity, EntityRecognitionResponse } from "@/lib/types";
import api from "@/lib/api";
import { rejectPendingLoad, useSessionStore, type SessionState } from "./useSessionStore";
import { createSSEOperationId } from "@/lib/sse";

type DeletingEntity = { type: "character" | "item" | "landmark"; name: string };

type CollectionEntity = CharacterCollectionItem | ItemCollectionItem | LandmarkCollectionItem;

function mergeVisibleEntityData<T extends CollectionEntity>(nextItems: T[], currentItems: T[]): T[] {
  return nextItems.map((next) => {
    const current = currentItems.find((item) => item.name === next.name);
    if (!current) return next;

    // A versioned response owns the entire image, including an explicit removal.
    // Only legacy partial responses need to retain the previous image and token.
    const retainImage = !next.image_url && !("image_fingerprint" in next);
    return {
      ...next,
      ...(retainImage && {
        image_url: current.image_url,
        image_generated: current.image_generated,
        ...("image_fingerprint" in current && { image_fingerprint: current.image_fingerprint }),
      }),
      description: next.description || current.description,
      ...("description_generated" in next && "description_generated" in current
        ? { description_generated: next.description_generated || current.description_generated }
        : {}),
    };
  });
}

function appendUniqueEntities<T extends CollectionEntity>(current: T[], additions: T[]): T[] {
  const knownNames = new Set(current.map((entity) => entity.name));
  return [...current, ...additions.filter(({ name }) => {
    if (knownNames.has(name)) return false;
    knownNames.add(name);
    return true;
  })];
}

function upsertEntity<T extends CollectionEntity>(current: T[], entity: T): T[] {
  const index = current.findIndex((item) => item.name === entity.name);
  if (index < 0) return [...current, entity];
  return current.map((item, itemIndex) => itemIndex === index ? entity : item);
}

function mutationSyncWarning(action: "保存" | "删除", refreshError: string | null): string {
  const detail = refreshError ? `：${refreshError}` : "";
  const retryAction = action === "保存" ? "添加" : "删除";
  return `实体已${action}，但列表同步失败${detail}。无需重复${retryAction}，请稍后重新打开收集列表刷新。`;
}

function recognizedItemToCollection(entity: RecognizedEntity): ItemCollectionItem {
  const allowedCategories: ItemCollectionItem["category"][] = [
    "weapon", "tool", "keepsake", "treasure", "document", "other",
  ];
  const category = allowedCategories.includes(entity.category as ItemCollectionItem["category"])
    ? entity.category as ItemCollectionItem["category"]
    : "other";
  return {
    name: entity.name,
    description: entity.description,
    importance: entity.importance,
    category,
    acquired_week: 0,
    acquired_context: entity.appear_contexts[0] || "",
    is_key_item: entity.importance === "critical",
    image_url: null,
    image_generated: false,
    description_generated: true,
    metadata: {},
  };
}

function recognizedCharacterToCollection(entity: RecognizedEntity): CharacterCollectionItem {
  return {
    name: entity.name,
    role: "故事人物",
    description: entity.description,
    affinity: 50,
    age: null,
    gender: null,
    occupation: null,
    personality_traits: [],
    image_url: null,
    image_generated: false,
    description_generated: true,
    can_delete: true,
  };
}

function recognizedLandmarkToCollection(entity: RecognizedEntity): LandmarkCollectionItem {
  const allowedCategories: LandmarkCollectionItem["category"][] = [
    "building", "nature", "room", "area", "other",
  ];
  const category = allowedCategories.includes(entity.category as LandmarkCollectionItem["category"])
    ? entity.category as LandmarkCollectionItem["category"]
    : "other";
  return {
    name: entity.name,
    description: entity.description,
    category,
    importance: entity.importance,
    first_appear_week: 0,
    appear_count: entity.appear_count,
    last_appear_week: 0,
    context: entity.appear_contexts[0] || "",
    is_key_location: entity.importance === "critical",
    image_url: null,
    image_generated: false,
    metadata: {},
  };
}

// Request de-dupe and short-lived cache keep the collection panel responsive.
let _fetchInFlight: { gameId: number; promise: Promise<boolean> } | null = null;
let _collectionCache: {
  gameId: number;
  timestamp: number;
  pending: CollectionResponse["pending_images"];
} | null = null;
let _autoCollectInFlight: { gameId: number; promise: Promise<void> } | null = null;
const CACHE_TTL_MS = 30000;

type Kind = DeletingEntity["type"];
type Recognition = Pick<EntityRecognitionResponse, "items" | "characters" | "landmarks">;
type ImageTask = DeletingEntity & { redraw: boolean };
const collectionKey = { character: "characters", item: "items", landmark: "landmarks" } as const;

function httpStatus(error: unknown) {
  return (error as { status?: number } | null)?.status;
}

function ambiguousResponse(error: unknown) {
  const status = httpStatus(error);
  return error instanceof TypeError || error instanceof SyntaxError ||
    (error instanceof Error && (error.name === "AbortError" ||
      /load failed|failed to fetch|networkerror|network request failed/i.test(error.message))) ||
    status === 502 || status === 504 || status === 408;
}

function readableError(error: unknown, fallback: string) {
  if (ambiguousResponse(error)) return "网络连接中断，请稍后重新打开收集查看。";
  return error instanceof Error && error.message ? error.message : fallback;
}

function imageState(imageTasks: ImageTask[]) {
  return {
    imageTasks,
    generatingImageFor: imageTasks.find(task => !task.redraw)?.name ?? null,
    regeneratingImageFor: imageTasks.find(task => task.redraw)?.name ?? null,
  };
}

function sameEntity(left: DeletingEntity, right: DeletingEntity) {
  return left.name === right.name && left.type === right.type;
}

interface CollectionState {
  rejectedAtLoad: number | null;
  gameId: number | null;
  imageTasks: ImageTask[];
  batchRunning: boolean;
  // 数据
  characters: CharacterCollectionItem[];
  items: ItemCollectionItem[];
  landmarks: LandmarkCollectionItem[];

  // UI状态
  isLoading: boolean;  // 初始加载
  isRefreshing: boolean;  // 刷新数据（不隐藏已有内容）
  activeTab: "characters" | "items" | "landmarks";
  selectedCharacter: CharacterCollectionItem | null;
  selectedItem: ItemCollectionItem | null;
  selectedLandmark: LandmarkCollectionItem | null;

  // 生成状态
  generatingImageFor: string | null;  // 正在生成图片的名称
  generatingDescriptionFor: string | null;  // 正在生成描述的名称
  regeneratingImageFor: string | null;  // 正在重新生成图片的名称

  // 识别状态
  isRecognizing: boolean;  // 是否正在进行实体识别
  recognizedEntities: EntityRecognitionResponse | null;  // 识别结果

  // 删除状态
  isDeleting: boolean;  // 是否正在删除
  deletingEntity: DeletingEntity | null;  // 正在删除的实体

  // 错误
  error: string | null;
  errorTarget: DeletingEntity | null;

  // Actions
  fetchCollection: (gameId: number, isRefresh?: boolean) => Promise<boolean>;
  setActiveTab: (tab: "characters" | "items" | "landmarks") => void;
  selectCharacter: (character: CharacterCollectionItem | null) => void;
  selectItem: (item: ItemCollectionItem | null) => void;
  selectLandmark: (landmark: LandmarkCollectionItem | null) => void;
  generateCharacterImage: (gameId: number, name: string) => Promise<void>;
  generateItemImage: (gameId: number, itemName: string) => Promise<void>;
  generateLandmarkImage: (gameId: number, landmarkName: string) => Promise<void>;
  batchGenerateLandmarkImages: (gameId: number) => Promise<void>;
  generateCharacterDescription: (gameId: number, name: string) => Promise<void>;
  generateItemDescription: (gameId: number, itemName: string) => Promise<void>;
  generateLandmarkDescription: (gameId: number, landmarkName: string) => Promise<void>;
  regenerateCharacterImage: (gameId: number, name: string, feedback: string, imageId?: number, imageFingerprint?: string) => Promise<boolean>;
  regenerateItemImage: (gameId: number, itemName: string, feedback: string, imageFingerprint?: string) => Promise<boolean>;

  // 识别相关 Actions
  recognizeEntities: (gameId: number, minAppearances?: number) => Promise<EntityRecognitionResponse | null>;
  addRecognizedEntities: (gameId: number, entities: Recognition, automatic?: boolean) => Promise<boolean>;
  autoCollectRecognizedEntities: (gameId: number) => Promise<void>;
  clearRecognizedEntities: () => void;

  // 手动添加 Actions
  createCharacter: (gameId: number, name: string) => Promise<boolean>;
  createItem: (gameId: number, name: string, generateDescription?: boolean) => Promise<boolean>;
  createLandmark: (gameId: number, name: string) => Promise<boolean>;

  // 删除 Actions
  deleteItem: (gameId: number, itemName: string) => Promise<boolean>;
  deleteCharacter: (gameId: number, characterName: string) => Promise<boolean>;
  deleteLandmark: (gameId: number, landmarkName: string) => Promise<boolean>;

  clearSelection: () => void;
  clearError: () => void;
}

export function collectionSource({ gameId, playerState }: SessionState) {
  const revision = playerState?.character_settings?.story_origin?.revision ?? 1;
  return [gameId, playerState?.save_branch ?? "original", revision].join(":");
}

export const useCollectionStore = create<CollectionState>((set, get, store) => {
  let generation = 0;
  let latestRead = 0;

  function invalidate(conflict?: string) {
    generation++;
    _fetchInFlight = null;
    _autoCollectInFlight = null;
    _collectionCache = null;
    const gameId = get().gameId;
    if (conflict !== undefined && gameId !== null) {
      set({ ...store.getInitialState(), rejectedAtLoad: rejectPendingLoad(gameId), error: conflict });
    } else if (get().gameId !== null || get().rejectedAtLoad !== null) {
      set(store.getInitialState());
    }
  }

  // A confirmed rewind keeps the game ID and may restore the very same
  // names. Invalidate synchronously even when the panel is closed, before
  // any pending list, edit or image receipt can update this store.
  useSessionStore.subscribe((next, previous) => {
    const rejected = get().rejectedAtLoad;
    if (collectionSource(next) !== collectionSource(previous) ||
        (rejected !== null && (next.completedLoad ?? 0) > rejected)) invalidate();
  });

  function enterGame(gameId: number, replaced = false) {
    const session = useSessionStore.getState();
    if (get().rejectedAtLoad !== null || (session.gameId !== null && session.gameId !== gameId)) return null;
    if (replaced || get().gameId !== gameId) {
      invalidate();
      set({ gameId });
    }
    const scope = generation;
    const branch = session.gameId === gameId ? session.playerState?.save_branch : undefined;
    return { current: () => generation === scope && get().gameId === gameId, branch };
  }

  function superseded(current: () => boolean, error: unknown) {
    if (!current()) return true;
    // Another tab may have restored the game without updating this session.
    // Never turn that conflict into a retry or a successful local edit.
    if ((error as { code?: string } | null)?.code !== "stale_collection_source") return false;
    invalidate(readableError(error, "存档已更新，请重新载入游戏。"));
    return true;
  }

  async function load(gameId: number, refresh: boolean, current: () => boolean, branch?: string) {
    const read = ++latestRead;
    set({
      isLoading: !refresh, isRefreshing: refresh,
      ...(!refresh || !get().errorTarget ? { error: null, errorTarget: null } : {}),
    });
    try {
      const result: CollectionResponse = await api.collection.get(gameId, branch);
      if (!current()) return false;
      if (read !== latestRead) return _fetchInFlight?.promise ?? !!_collectionCache;
      // An interrupted write can only be confirmed by a complete list from this save.
      if ((result?.game_id !== undefined && result.game_id !== gameId) ||
          !Array.isArray(result?.characters) || !Array.isArray(result.items) || !Array.isArray(result.landmarks)) {
        throw new Error("收集列表不完整，请重新打开收集查看。");
      }
      // Use selection at delivery time. The reader may have opened another
      // detail or dismissed the dialog while the refresh was in flight.
      const state = get();
      const characters = refresh ? mergeVisibleEntityData(result.characters, state.characters) : result.characters;
      const items = refresh ? mergeVisibleEntityData(result.items, state.items) : result.items;
      const landmarks = refresh ? mergeVisibleEntityData(result.landmarks, state.landmarks) : result.landmarks;
      _collectionCache = { gameId, timestamp: Date.now(), pending: result.pending_images };
      set({
        characters, items, landmarks,
        selectedCharacter: characters.find(c => c.name === state.selectedCharacter?.name) ?? null,
        selectedItem: items.find(i => i.name === state.selectedItem?.name) ?? null,
        selectedLandmark: landmarks.find(l => l.name === state.selectedLandmark?.name) ?? null,
        isLoading: false, isRefreshing: false,
      });
      for (const job of result.pending_images ?? []) {
        if (!current()) break;
        followImageJob(gameId, job);
      }
      return true;
    } catch (err) {
      if (superseded(current, err)) return false;
      if (read !== latestRead) return _fetchInFlight?.promise ?? !!_collectionCache;
      _collectionCache = null;
      set({ error: readableError(err, "获取收集数据失败"), errorTarget: null, isLoading: false, isRefreshing: false });
      return false;
    } finally {
      if (read === latestRead && current()) _fetchInFlight = null;
    }
  }

  function followImageJob(gameId: number, job: CollectionImageStatus) {
    if (!job.job_id || (job.status !== "queued" && job.status !== "running")) return;
    void runImage(gameId, job.entity_type, job.name, { resume: job.job_id, redraw: job.redraw });
  }

  async function runImage(
    gameId: number, type: Kind, name: string,
    options: { feedback?: string; imageId?: number; imageFingerprint?: string; resume?: string; redraw?: boolean; batch?: boolean } = {},
  ): Promise<boolean> {
    if (!gameId || !name || (options.redraw && !options.resume && !options.feedback?.trim())) return false;
    const { current, branch } = enterGame(gameId) ?? {};
    if (!current) return false;
    const task = { type, name, redraw: !!options.redraw };
    if (get().imageTasks.some(other => sameEntity(other, task))) return false;
    const { feedback, imageId, imageFingerprint } = options;
    const visibleVersion = () => {
      const row = get()[collectionKey[type]].find(entity => entity.name === name);
      return row && "image_fingerprint" in row ? row.image_fingerprint : undefined;
    };
    if (imageFingerprint !== undefined) {
      const selected = type === "character" ? get().selectedCharacter : get().selectedItem;
      if (selected?.name !== name || selected.image_fingerprint !== imageFingerprint ||
          visibleVersion() !== imageFingerprint) return false;
    }
    const pending = () => current() && get().imageTasks.includes(task);
    const active = () => pending() && (imageFingerprint === undefined || visibleVersion() === imageFingerprint);
    const report = (message: string) => {
      const deleting = get().deletingEntity;
      if (active() && (!deleting || !sameEntity(deleting, task))) {
        set({ error: message, errorTarget: { type, name } });
      }
    };
    const startingCache = _collectionCache;
    let jobId = options.resume;
    set({ ...imageState([...get().imageTasks, task]), ...(!options.resume && { error: null, errorTarget: null }) });
    const previousUrl = get()[collectionKey[type]].find(entity => entity.name === name)?.image_url;
    try {
      let resultVersion: string | null | undefined;
      let missingReceipt = false;
      if (!jobId) {
        const operationId = createSSEOperationId();
        const submit = () => {
          if (type === "landmark") return api.collection.generateLandmarkImage(gameId, name, operationId, branch);
          if (type === "item") return feedback
            ? api.collection.regenerateItemImage(gameId, name, feedback, operationId, branch, imageFingerprint)
            : api.collection.generateItemImage(gameId, name, operationId, branch);
          return feedback
            ? api.collection.regenerateCharacterImage(gameId, name, feedback, imageId, operationId, branch, imageFingerprint)
            : api.collection.generateCharacterImage(gameId, name, operationId, branch);
        };
        try {
          const result = await submit();
          if (result.success === false) throw new Error("图片任务提交失败，请稍后重试。");
          jobId = result.data?.job_id;
        } catch (error) {
          if (!ambiguousResponse(error)) throw error;
          // The POST may have reached the server. Only query its original ID.
          missingReceipt = true;
          jobId = operationId;
        }
      }

      let failures = 0;
      while (jobId && active()) {
        try {
          const result = await api.collection.getImageJob(gameId, jobId, branch);
          if (!active()) return false;
          if ((result.name && result.name !== name) || (result.entity_type && result.entity_type !== type)) {
            throw new Error("图片任务不匹配");
          }
          if (result.status === "succeeded") {
            resultVersion = result.image_fingerprint;
            break;
          }
          if (result.status === "cancelled" && (result.error_code === "save_branch_superseded" ||
              result.error_code === "story_origin_superseded")) {
            // Same game ID, different story. Never carry the old cache,
            // selections or pending work into the restored collection.
            const tab = get().activeTab;
            enterGame(gameId, true);
            set({ activeTab: tab });
            await get().fetchCollection(gameId);
            return false;
          }
          if (result.status === "failed" || result.status === "cancelled") {
            report(result.error_message || (result.status === "failed" ? "图片生成失败，请稍后重试。" : "图片生成已取消。"));
            // A different tab may have chosen another portrait during rendering.
            if (result.status === "cancelled" && !options.batch && active()) await get().fetchCollection(gameId, true);
            return false;
          }
          if (result.status !== "queued" && result.status !== "running") throw new Error("图片任务状态异常");
          failures = 0;
        } catch (err) {
          if (!active()) return false;
          if (httpStatus(err) === 401 || httpStatus(err) === 403 || httpStatus(err) === 409) throw err;
          if (++failures >= 3) {
            const refreshed = await get().fetchCollection(gameId, true);
            if (!active()) return false;
            const url = get()[collectionKey[type]].find(entity => entity.name === name)?.image_url;
            if (imageFingerprint === undefined && refreshed && url && url !== previousUrl) return true;
            // Another tab may already have submitted this request. Its receipt
            // has the original tab's ID, not the one lost with this POST.
            const pending = _collectionCache?.pending?.find(job =>
              job.entity_type === type && job.name === name && job.redraw === task.redraw
            );
            if (missingReceipt && refreshed && pending?.job_id && pending.job_id !== jobId) {
              jobId = pending.job_id;
              missingReceipt = false;
              failures = 0;
              continue;
            }
            _collectionCache = null;
            report("暂时无法确认图片进度，请稍后重新打开收集查看，无需重复生成。");
            return false;
          }
        }
        await new Promise(resolve => setTimeout(resolve, 2000));
      }

      if (!active()) return false;
      // Older servers finish synchronously and return an image ID without a job.
      if (!options.batch && !await get().fetchCollection(gameId, true) && active()) {
        report("图片已生成，但列表同步失败。请重新打开收集查看，无需重复生成。");
      }
      // The final read can already show another tab's newer selection.
      return imageFingerprint !== undefined && resultVersion ? pending() && visibleVersion() === resultVersion : active();
    } catch (err) {
      if (!superseded(active, err)) {
        report(readableError(err, "图片生成失败，请稍后重试。"));
        if (imageFingerprint !== undefined && httpStatus(err) === 409 && active()) {
          await get().fetchCollection(gameId, true);
        }
      }
      return false;
    } finally {
      if (pending()) {
        // A list refresh may have found another tab's job while this card was
        // busy. Hand off only a different receipt from a newer list, never POST.
        const next = _collectionCache !== startingCache && _collectionCache?.pending?.find(job =>
          job.entity_type === type && job.name === name && job.job_id !== jobId
        );
        set(imageState(get().imageTasks.filter(other => other !== task)));
        if (next && current()) followImageJob(gameId, next);
      }
    }
  }

  async function remove(gameId: number, type: Kind, name: string): Promise<boolean> {
    if (!gameId || !name || get().isDeleting) return false;
    const { current, branch } = enterGame(gameId) ?? {};
    if (!current) return false;
    const target = { type, name };
    set({ isDeleting: true, deletingEntity: target, error: null, errorTarget: null });
    const request = { character: api.collection.deleteCharacter, item: api.collection.deleteItem,
      landmark: api.collection.deleteLandmark }[type];
    try {
      const response = await request(gameId, name, branch);
      if (response?.success === false) throw new Error(response.message || "删除失败");
      if (!current()) return false;
      set(state => ({
        ...imageState(state.imageTasks.filter(task => !sameEntity(task, target))),
        [collectionKey[type]]: state[collectionKey[type]].filter(entity => entity.name !== name),
        ...(type === "character" && state.selectedCharacter?.name === name && { selectedCharacter: null }),
        ...(type === "item" && state.selectedItem?.name === name && { selectedItem: null }),
        ...(type === "landmark" && state.selectedLandmark?.name === name && { selectedLandmark: null }),
      }));
      if (!await get().fetchCollection(gameId, true) && current()) {
        set({ error: mutationSyncWarning("删除", get().error) });
      }
      return current();
    } catch (err) {
      if (superseded(current, err)) return false;
      if (ambiguousResponse(err) || httpStatus(err) === 404) {
        const refreshed = await get().fetchCollection(gameId, true);
        if (!current()) return false;
        if (refreshed && !get()[collectionKey[type]].some(entity => entity.name === name)) {
          set(imageState(get().imageTasks.filter(task => !sameEntity(task, target))));
          return true;
        }
        _collectionCache = null;
        set({ error: "暂时无法确认删除结果，请稍后重新打开收集核对。", errorTarget: null });
      } else {
        set({ error: readableError(err, "删除失败，请稍后重试。"), errorTarget: null });
      }
      return false;
    } finally {
      if (current()) set({ isDeleting: false, deletingEntity: null });
    }
  }

  async function describe(gameId: number, type: Kind, name: string) {
    if (!gameId || !name || get().generatingDescriptionFor) return;
    const { current, branch } = enterGame(gameId) ?? {};
    if (!current) return;
    set({ generatingDescriptionFor: name, error: null, errorTarget: null });
    try {
      const request = {
        character: api.collection.generateCharacterDescription,
        item: api.collection.generateItemDescription,
        landmark: api.collection.generateLandmarkDescription,
      }[type];
      await request(gameId, name, branch);
      if (current()) await get().fetchCollection(gameId, true);
    } catch (error) {
      if (!superseded(current, error)) set({ error: readableError(error, "描述生成失败"), errorTarget: { type, name } });
    } finally {
      if (current()) set({ generatingDescriptionFor: null });
    }
  }

  async function createEntity(gameId: number, type: Kind, name: string, generateDescription = true) {
    if (!gameId || !name.trim()) return false;
    const { current, branch } = enterGame(gameId) ?? {};
    if (!current) return false;
    const exists = () => get()[collectionKey[type]].some(row => row.name === name.trim());
    const known = exists();
    set({ isLoading: true, error: null, errorTarget: null });
    try {
      const result = type === "character"
        ? await api.collection.createCharacter(gameId, { name }, branch)
        : type === "item" ? await api.collection.createItem(gameId, { name, generate_description: generateDescription }, branch)
        : await api.collection.createLandmark(gameId, { name }, branch);
      if (!current()) return false;
      const refreshed = await get().fetchCollection(gameId, true);
      if (!current()) return false;
      if (!refreshed) {
        const warning = mutationSyncWarning("保存", get().error);
        if ("character" in result) {
          const { name, role, relationship_desc, affinity, image_generated } = result.character;
          set({ characters: upsertEntity(get().characters, {
            name, role, description: relationship_desc, affinity, image_generated, can_delete: true,
            age: null, gender: null, occupation: null, personality_traits: [], image_url: null,
            description_generated: true,
          }), error: warning });
        } else if ("item" in result) {
          set({ items: upsertEntity(get().items, {
            ...result.item, image_url: result.item.image_url ?? null, metadata: result.item.metadata ?? {},
          }), error: warning });
        } else if ("landmark" in result) {
          set({ landmarks: upsertEntity(get().landmarks, {
            ...result.landmark, image_url: null, metadata: {},
          }), error: warning });
        }
      }
      return true;
    } catch (error) {
      if (superseded(current, error)) return false;
      if (!known && ambiguousResponse(error)) {
        const refreshed = await get().fetchCollection(gameId, true);
        if (!current()) return false;
        if (refreshed && exists()) return true;
        _collectionCache = null;
        set({ error: "暂时无法确认添加结果，请稍后重新打开收集核对。" });
      } else {
        set({ error: readableError(error, "添加失败，请稍后重试。") });
      }
      return false;
    } finally {
      if (current()) set({ isLoading: false });
    }
  }

  return {
    rejectedAtLoad: null,
    gameId: null,
    imageTasks: [],
    batchRunning: false,
    // 初始数据
    characters: [],
    items: [],
    landmarks: [],

    // 初始UI状态
    isLoading: false,
    isRefreshing: false,
    activeTab: "characters",
    selectedCharacter: null,
    selectedItem: null,
    selectedLandmark: null,

    // 初始生成状态
    generatingImageFor: null,
    generatingDescriptionFor: null,
    regeneratingImageFor: null,

    // 初始识别状态
    isRecognizing: false,
    recognizedEntities: null,

    // 初始删除状态
    isDeleting: false,
    deletingEntity: null,

    // 初始错误
    error: null,
    errorTarget: null,

    fetchCollection: async (gameId, refresh = false) => {
      if (!gameId) {
        set({ error: "游戏ID不存在" });
        return false;
      }
      const { current, branch } = enterGame(gameId) ?? {};
      if (!current) return false;
      if (!refresh && _fetchInFlight?.gameId === gameId) return _fetchInFlight.promise;
      const state = get();
      if (!refresh && _collectionCache?.gameId === gameId &&
          Date.now() - _collectionCache.timestamp < CACHE_TTL_MS &&
          (state.characters.length || state.items.length || state.landmarks.length)) return true;
      const promise = load(gameId, refresh, current, branch);
      _fetchInFlight = { gameId, promise };
      return promise;
    },

    // 设置活动标签
    setActiveTab: (tab) => set({ activeTab: tab }),

    // 选择人物
    selectCharacter: (character) => set({ selectedCharacter: character, selectedItem: null, selectedLandmark: null }),

    // 选择物品
    selectItem: (item) => set({ selectedItem: item, selectedCharacter: null, selectedLandmark: null }),

    // 选择标志物
    selectLandmark: (landmark) => set({ selectedLandmark: landmark, selectedCharacter: null, selectedItem: null }),

    generateCharacterImage: async (gameId, name) => { await runImage(gameId, "character", name); },
    generateItemImage: async (gameId, name) => { await runImage(gameId, "item", name); },
    generateLandmarkImage: async (gameId, name) => { await runImage(gameId, "landmark", name); },

    generateCharacterDescription: (id, name) => describe(id, "character", name),
    generateItemDescription: (id, name) => describe(id, "item", name),
    generateLandmarkDescription: (id, name) => describe(id, "landmark", name),

    regenerateCharacterImage: async (gameId, name, feedback, imageId, imageFingerprint) => {
      return runImage(gameId, "character", name, { redraw: true, feedback, imageId, imageFingerprint });
    },
    regenerateItemImage: async (gameId, name, feedback, imageFingerprint) => {
      return runImage(gameId, "item", name, { redraw: true, feedback, imageFingerprint });
    },

    batchGenerateLandmarkImages: async (gameId) => {
      if (!gameId || get().batchRunning) return;
      const { current } = enterGame(gameId) ?? {};
      if (!current) return;
      const pending = get().landmarks.filter(l => !l.image_generated);
      if (!pending.length) return;
      set({ batchRunning: true, error: null });
      try {
        for (const landmark of pending) {
          if (!current()) return;
          const name = landmark.name;
          if (!get().landmarks.some(l => l.name === name && !l.image_generated)) continue;
          if (!await runImage(gameId, "landmark", name, { batch: true })) break;
        }
        if (!current()) return;
        const failure = get().error;
        await get().fetchCollection(gameId, true);
        if (current() && failure) set({ error: failure });
      } finally {
        if (current()) set({ batchRunning: false });
      }
    },

    // 清除选择
    clearSelection: () => set({ selectedCharacter: null, selectedItem: null, selectedLandmark: null }),

    // 清除错误
    clearError: () => set({ error: null, errorTarget: null }),

    // ==================== 实体识别 Actions ====================

    // 识别实体
    recognizeEntities: async (gameId: number, minAppearances: number = 3) => {
      const { current, branch } = enterGame(gameId) ?? {};
      if (!current) return null;
      set({ isRecognizing: true, error: null, errorTarget: null });

      try {
        const result = await api.collection.recognizeEntities(gameId, {
          entity_types: ["item", "character", "landmark"],
          min_appearances: minAppearances,
        }, branch);

        if (!current()) return null;
        set({ recognizedEntities: result, isRecognizing: false });
        return result;
      } catch (err) {
        if (!superseded(current, err)) set({ error: readableError(err, "实体识别失败"), isRecognizing: false });
        return null;
      }
    },

    // 添加识别出的实体
    addRecognizedEntities: async (gameId, entities, automatic = false) => {
      const { current: stillCurrent, branch } = enterGame(gameId) ?? {};
      if (!stillCurrent) return false;
      set({ isLoading: true, error: null, errorTarget: null });
      try {
        const result = await api.collection.addEntities(gameId, automatic ? { ...entities, automatic } : entities, branch);
        if (!stillCurrent()) return false;
        const accepted = (rows: RecognizedEntity[], names: string[]) =>
          rows.filter(row => !Array.isArray(names) || names.includes(row.name));

        // The durable POST completes the blocking action. Detail hydration can be slow,
        // so keep it in the existing non-blocking refresh state.
        const current = get();
        set({
          characters: appendUniqueEntities(
            current.characters,
            accepted(entities.characters, result.added_characters).map(recognizedCharacterToCollection),
          ),
          items: appendUniqueEntities(
            current.items,
            accepted(entities.items, result.added_items).map(recognizedItemToCollection),
          ),
          landmarks: appendUniqueEntities(
            current.landmarks,
            accepted(entities.landmarks, result.added_landmarks).map(recognizedLandmarkToCollection),
          ),
          recognizedEntities: null,
          isLoading: false,
        });
        void get().fetchCollection(gameId, true);
        return true;
      } catch (err) {
        if (!superseded(stillCurrent, err)) set({ error: readableError(err, "添加实体失败"), isLoading: false });
        return false;
      }
    },

    autoCollectRecognizedEntities: async (gameId: number) => {
      if (!gameId) return;

      const { current: stillCurrent } = enterGame(gameId) ?? {};
      if (!stillCurrent) return;
      if (_autoCollectInFlight?.gameId === gameId) {
        return _autoCollectInFlight.promise;
      }

      const autoCollectPromise = (async () => {
        const recognized = await get().recognizeEntities(gameId, 1);
        if (!stillCurrent() || !recognized) return;

        const current = get();
        const existingItems = new Set(current.items.map((item) => item.name));
        const existingCharacters = new Set(current.characters.map((character) => character.name));
        const existingLandmarks = new Set(current.landmarks.map((landmark) => landmark.name));
        const entities = {
          items: (recognized.items || []).filter((item) => !existingItems.has(item.name)),
          characters: (recognized.characters || []).filter((character) => !existingCharacters.has(character.name)),
          landmarks: (recognized.landmarks || []).filter((landmark) => !existingLandmarks.has(landmark.name)),
        };
        const hasRecognized =
          entities.items.length > 0 ||
          entities.characters.length > 0 ||
          entities.landmarks.length > 0;
        if (!hasRecognized) return;

        await get().addRecognizedEntities(gameId, entities, true);
      })().finally(() => {
        if (stillCurrent() && _autoCollectInFlight?.gameId === gameId) {
          _autoCollectInFlight = null;
        }
      });

      _autoCollectInFlight = { gameId, promise: autoCollectPromise };
      return autoCollectPromise;
    },

    // 清除识别结果
    clearRecognizedEntities: () => set({ recognizedEntities: null }),

    createCharacter: (id, name) => createEntity(id, "character", name),
    createItem: (id, name, generateDescription) => createEntity(id, "item", name, generateDescription),
    createLandmark: (id, name) => createEntity(id, "landmark", name),

    deleteCharacter: (gameId, name) => remove(gameId, "character", name),
    deleteItem: (gameId, name) => remove(gameId, "item", name),
    deleteLandmark: (gameId, name) => remove(gameId, "landmark", name),
  };
});
