/**
 * useCollectionStore — 收集系统状态
 *
 * 管理人物、物品和标志物收集数据
 */
import { create } from "zustand";
import type { CharacterCollectionItem, ItemCollectionItem, LandmarkCollectionItem, CollectionResponse, RecognizedEntity, EntityRecognitionResponse } from "@/lib/types";
import api from "@/lib/api";
import { createSSEOperationId } from "@/lib/sse";

type DeletingEntity = { type: "character" | "item" | "landmark"; name: string };

type CollectionEntity = CharacterCollectionItem | ItemCollectionItem | LandmarkCollectionItem;

function mergeVisibleEntityData<T extends CollectionEntity>(nextItems: T[], currentItems: T[]): T[] {
  return nextItems.map((next) => {
    const current = currentItems.find((item) => item.name === next.name);
    if (!current) return next;

    return {
      ...next,
      image_url: next.image_url || current.image_url,
      image_generated: next.image_generated || current.image_generated,
      description: next.description || current.description,
      ...("description_generated" in next && "description_generated" in current
        ? { description_generated: next.description_generated || current.description_generated }
        : {}),
    };
  });
}

function appendUniqueEntities<T extends CollectionEntity>(current: T[], additions: T[]): T[] {
  const knownNames = new Set(current.map((entity) => entity.name));
  return [...current, ...additions.filter((entity) => !knownNames.has(entity.name))];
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
let _collectionCache: { gameId: number; timestamp: number } | null = null;
let _autoCollectInFlight: { gameId: number; promise: Promise<void> } | null = null;
const CACHE_TTL_MS = 30000;

type Kind = DeletingEntity["type"];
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
  regenerateCharacterImage: (gameId: number, name: string, feedback: string, imageId?: number) => Promise<boolean>;
  regenerateItemImage: (gameId: number, itemName: string, feedback: string) => Promise<boolean>;

  // 识别相关 Actions
  recognizeEntities: (gameId: number, minAppearances?: number) => Promise<EntityRecognitionResponse | null>;
  addRecognizedEntities: (gameId: number, entities: { items: RecognizedEntity[]; characters: RecognizedEntity[]; landmarks: RecognizedEntity[] }) => Promise<boolean>;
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

export const useCollectionStore = create<CollectionState>((set, get, store) => {
  let generation = 0;
  let latestRead = 0;

  function enterGame(gameId: number) {
    if (get().gameId !== gameId) {
      generation++;
      _fetchInFlight = null;
      _autoCollectInFlight = null;
      _collectionCache = null;
      if (get().gameId !== null) set(store.getInitialState());
      set({ gameId });
    }
    const scope = generation;
    return () => generation === scope && get().gameId === gameId;
  }

  async function load(gameId: number, refresh: boolean, current: () => boolean) {
    const read = ++latestRead;
    set({ isLoading: !refresh, isRefreshing: refresh, error: null });
    try {
      const result: CollectionResponse = await api.collection.get(gameId);
      if (!current()) return false;
      if (read !== latestRead) return _fetchInFlight?.promise ?? !!_collectionCache;
      // Use selection at delivery time. The reader may have opened another
      // detail or dismissed the dialog while the refresh was in flight.
      const state = get();
      const characters = refresh ? mergeVisibleEntityData(result.characters || [], state.characters) : result.characters || [];
      const items = refresh ? mergeVisibleEntityData(result.items || [], state.items) : result.items || [];
      const landmarks = refresh ? mergeVisibleEntityData(result.landmarks || [], state.landmarks) : result.landmarks || [];
      _collectionCache = { gameId, timestamp: Date.now() };
      set({
        characters, items, landmarks,
        selectedCharacter: characters.find(c => c.name === state.selectedCharacter?.name) ?? null,
        selectedItem: items.find(i => i.name === state.selectedItem?.name) ?? null,
        selectedLandmark: landmarks.find(l => l.name === state.selectedLandmark?.name) ?? null,
        isLoading: false, isRefreshing: false,
      });
      for (const job of result.pending_images ?? []) {
        void runImage(gameId, job.entity_type, job.name, { resume: job.job_id, redraw: job.redraw });
      }
      return true;
    } catch (err) {
      if (!current()) return false;
      if (read !== latestRead) return _fetchInFlight?.promise ?? !!_collectionCache;
      _collectionCache = null;
      set({ error: readableError(err, "获取收集数据失败"), isLoading: false, isRefreshing: false });
      return false;
    } finally {
      if (read === latestRead && current()) _fetchInFlight = null;
    }
  }

  async function runImage(
    gameId: number, type: Kind, name: string,
    options: { feedback?: string; imageId?: number; resume?: string; redraw?: boolean; batch?: boolean } = {},
  ): Promise<boolean> {
    if (!gameId || !name || (options.redraw && !options.resume && !options.feedback?.trim())) return false;
    const current = enterGame(gameId);
    const task = { type, name, redraw: !!options.redraw };
    if (get().imageTasks.some(other => sameEntity(other, task))) return false;
    const active = () => current() && get().imageTasks.includes(task);
    set({ ...imageState([...get().imageTasks, task]), error: null });
    const previousUrl = get()[collectionKey[type]].find(entity => entity.name === name)?.image_url;
    try {
      let jobId = options.resume;
      if (!jobId) {
        const operationId = createSSEOperationId();
        const { feedback, imageId } = options;
        const submit = () => {
          if (type === "landmark") return api.collection.generateLandmarkImage(gameId, name, operationId);
          if (type === "item") return feedback
            ? api.collection.regenerateItemImage(gameId, name, feedback, operationId)
            : api.collection.generateItemImage(gameId, name, operationId);
          return feedback
            ? api.collection.regenerateCharacterImage(gameId, name, feedback, imageId, operationId)
            : api.collection.generateCharacterImage(gameId, name, operationId);
        };
        try {
          jobId = (await submit()).data?.job_id;
        } catch (error) {
          if (!ambiguousResponse(error)) throw error;
          // The POST may have reached the server. Only query its original ID.
          jobId = operationId;
        }
      }

      let failures = 0;
      while (jobId && active()) {
        try {
          const result = await api.collection.getImageJob(gameId, jobId);
          if (!active()) return false;
          if (result.status === "succeeded") break;
          if (result.status === "failed" || result.status === "cancelled") {
            if (result.error_message) set({ error: result.error_message });
            return false;
          }
          failures = 0;
        } catch (err) {
          if (!active()) return false;
          if (httpStatus(err) === 401 || httpStatus(err) === 403) throw err;
          if (++failures >= 3) {
            const refreshed = await get().fetchCollection(gameId, true);
            if (!active()) return false;
            const url = get()[collectionKey[type]].find(entity => entity.name === name)?.image_url;
            if (refreshed && url && url !== previousUrl) return true;
            _collectionCache = null;
            set({ error: "暂时无法确认图片进度，请稍后重新打开收集查看，无需重复生成。" });
            return false;
          }
        }
        await new Promise(resolve => setTimeout(resolve, 2000));
      }

      if (!active()) return false;
      // Older servers finish synchronously and return an image ID without a job.
      if (!options.batch && !await get().fetchCollection(gameId, true) && active()) {
        set({ error: "图片已生成，但列表同步失败。请重新打开收集查看，无需重复生成。" });
      }
      return true;
    } catch (err) {
      if (active()) set({ error: readableError(err, "图片生成失败，请稍后重试。") });
      return false;
    } finally {
      if (active()) set(imageState(get().imageTasks.filter(other => other !== task)));
    }
  }

  async function remove(gameId: number, type: Kind, name: string): Promise<boolean> {
    if (!gameId || !name || get().isDeleting) return false;
    const current = enterGame(gameId);
    const target = { type, name };
    set({ isDeleting: true, deletingEntity: target, error: null });
    const request = { character: api.collection.deleteCharacter, item: api.collection.deleteItem,
      landmark: api.collection.deleteLandmark }[type];
    try {
      await request(gameId, name);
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
      return true;
    } catch (err) {
      if (!current()) return false;
      if (ambiguousResponse(err) || httpStatus(err) === 404) {
        const refreshed = await get().fetchCollection(gameId, true);
        if (!current()) return false;
        if (refreshed && !get()[collectionKey[type]].some(entity => entity.name === name)) {
          set(imageState(get().imageTasks.filter(task => !sameEntity(task, target))));
          return true;
        }
        _collectionCache = null;
        set({ error: "暂时无法确认删除结果，请稍后重新打开收集核对。" });
      } else {
        set({ error: readableError(err, "删除失败，请稍后重试。") });
      }
      return false;
    } finally {
      if (current()) set({ isDeleting: false, deletingEntity: null });
    }
  }

  return {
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

  fetchCollection: async (gameId, refresh = false) => {
    if (!gameId) {
      set({ error: "游戏ID不存在" });
      return false;
    }
    const current = enterGame(gameId);
    if (!refresh && _fetchInFlight?.gameId === gameId) return _fetchInFlight.promise;
    const state = get();
    if (!refresh && _collectionCache?.gameId === gameId &&
        Date.now() - _collectionCache.timestamp < CACHE_TTL_MS &&
        (state.characters.length || state.items.length || state.landmarks.length)) return true;
    const promise = load(gameId, refresh, current);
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

  // 生成人物描述
  generateCharacterDescription: async (gameId: number, name: string) => {
    if (!gameId || !name) return;

    set({ generatingDescriptionFor: name, error: null });

    try {
      await api.collection.generateCharacterDescription(gameId, name);

      // 刷新数据，使用 isRefresh=true 不隐藏已有内容
      await get().fetchCollection(gameId, true);

      set({ generatingDescriptionFor: null });
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : "生成人物描述失败";
      set({ error: errorMsg, generatingDescriptionFor: null });
    }
  },

  // 生成物品描述
  generateItemDescription: async (gameId: number, itemName: string) => {
    if (!gameId || !itemName) return;

    set({ generatingDescriptionFor: itemName, error: null });

    try {
      await api.collection.generateItemDescription(gameId, itemName);

      // 刷新数据，使用 isRefresh=true 不隐藏已有内容
      await get().fetchCollection(gameId, true);

      set({ generatingDescriptionFor: null });
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : "生成物品描述失败";
      set({ error: errorMsg, generatingDescriptionFor: null });
    }
  },

  regenerateCharacterImage: async (gameId, name, feedback, imageId) => {
    return runImage(gameId, "character", name, { redraw: true, feedback, imageId });
  },
  regenerateItemImage: async (gameId, name, feedback) => {
    return runImage(gameId, "item", name, { redraw: true, feedback });
  },

  batchGenerateLandmarkImages: async (gameId) => {
    if (!gameId || get().batchRunning) return;
    const current = enterGame(gameId);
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

  // 生成标志物描述
  generateLandmarkDescription: async (gameId: number, landmarkName: string) => {
    if (!gameId || !landmarkName) return;

    set({ generatingDescriptionFor: landmarkName, error: null });

    try {
      await api.collection.generateLandmarkDescription(gameId, landmarkName);

      // 刷新数据，使用 isRefresh=true 不隐藏已有内容
      await get().fetchCollection(gameId, true);

      set({ generatingDescriptionFor: null });
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : "生成标志物描述失败";
      set({ error: errorMsg, generatingDescriptionFor: null });
    }
  },

  // 清除选择
  clearSelection: () => set({ selectedCharacter: null, selectedItem: null, selectedLandmark: null }),

  // 清除错误
  clearError: () => set({ error: null }),

  // ==================== 实体识别 Actions ====================

  // 识别实体
  recognizeEntities: async (gameId: number, minAppearances: number = 3) => {
    set({ isRecognizing: true, isLoading: false, error: null });

    try {
      const result = await api.collection.recognizeEntities(gameId, {
        entity_types: ["item", "character", "landmark"],
        min_appearances: minAppearances,
      });

      set({ recognizedEntities: result, isRecognizing: false });
      return result;
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : "实体识别失败";
      console.error("[recognizeEntities] 错误:", errorMsg);
      set({ error: errorMsg, isRecognizing: false });
      return null;
    }
  },

  // 添加识别出的实体
  addRecognizedEntities: async (gameId: number, entities: { items: RecognizedEntity[]; characters: RecognizedEntity[]; landmarks: RecognizedEntity[] }) => {
    set({ isLoading: true, error: null });

    try {
      await api.collection.addEntities(gameId, entities);

      // The durable POST completes the blocking action. Detail hydration can be slow,
      // so keep it in the existing non-blocking refresh state.
      const current = get();
      set({
        characters: appendUniqueEntities(
          current.characters,
          entities.characters.map(recognizedCharacterToCollection),
        ),
        items: appendUniqueEntities(
          current.items,
          entities.items.map(recognizedItemToCollection),
        ),
        landmarks: appendUniqueEntities(
          current.landmarks,
          entities.landmarks.map(recognizedLandmarkToCollection),
        ),
        recognizedEntities: null,
        isLoading: false,
      });
      void get().fetchCollection(gameId, true);
      return true;
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : "添加实体失败";
      set({ error: errorMsg, isLoading: false });
      return false;
    }
  },

  autoCollectRecognizedEntities: async (gameId: number) => {
    if (!gameId) return;

    if (_autoCollectInFlight?.gameId === gameId) {
      return _autoCollectInFlight.promise;
    }

    const autoCollectPromise = (async () => {
      const recognized = await get().recognizeEntities(gameId, 1);
      if (!recognized) return;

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

      await get().addRecognizedEntities(gameId, entities);
    })().finally(() => {
      if (_autoCollectInFlight?.gameId === gameId) {
        _autoCollectInFlight = null;
      }
    });

    _autoCollectInFlight = { gameId, promise: autoCollectPromise };
    return autoCollectPromise;
  },

  // 清除识别结果
  clearRecognizedEntities: () => set({ recognizedEntities: null }),

  // ==================== 手动添加 Actions ====================

  // 手动创建人物
  createCharacter: async (gameId: number, name: string) => {
    set({ isLoading: true, error: null });

    try {
      const result = await api.collection.createCharacter(gameId, { name });
      const refreshed = await get().fetchCollection(gameId, true);
      if (!refreshed) {
        const refreshError = get().error;
        const character: CharacterCollectionItem = {
          name: result.character.name,
          role: result.character.role,
          can_delete: true,
          description: result.character.relationship_desc,
          affinity: result.character.affinity,
          age: null,
          gender: null,
          occupation: null,
          personality_traits: [],
          image_url: null,
          image_generated: result.character.image_generated,
          description_generated: true,
        };
        set((state) => ({
          characters: upsertEntity(state.characters, character),
          error: mutationSyncWarning("保存", refreshError),
        }));
      }
      set({ isLoading: false });
      return true;
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : "创建人物失败";
      console.error("[createCharacter] 错误:", errorMsg);
      set({ error: errorMsg, isLoading: false });
      return false;
    }
  },

  // 手动创建物品
  createItem: async (gameId: number, name: string, generateDescription: boolean = true) => {
    set({ isLoading: true, error: null });

    try {
      const result = await api.collection.createItem(gameId, {
        name,
        generate_description: generateDescription,
      });

      const refreshed = await get().fetchCollection(gameId, true);
      if (!refreshed) {
        const refreshError = get().error;
        const item: ItemCollectionItem = {
          ...result.item,
          image_url: result.item.image_url ?? null,
          metadata: result.item.metadata ?? {},
        };
        set((state) => ({
          items: upsertEntity(state.items, item),
          error: mutationSyncWarning("保存", refreshError),
        }));
      }

      set({ isLoading: false });
      return true;
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : "创建物品失败";
      console.error("[createItem] 错误:", errorMsg);
      set({ error: errorMsg, isLoading: false });
      return false;
    }
  },

  // 手动创建标志物
  createLandmark: async (gameId: number, name: string) => {
    set({ isLoading: true, error: null });

    try {
      const result = await api.collection.createLandmark(gameId, { name });
      const refreshed = await get().fetchCollection(gameId, true);
      if (!refreshed) {
        const refreshError = get().error;
        const landmark: LandmarkCollectionItem = {
          ...result.landmark,
          image_url: null,
          metadata: {},
        };
        set((state) => ({
          landmarks: upsertEntity(state.landmarks, landmark),
          error: mutationSyncWarning("保存", refreshError),
        }));
      }
      set({ isLoading: false });
      return true;
    } catch (err) {
      const errorMsg = err instanceof Error ? err.message : "创建标志物失败";
      console.error("[createLandmark] 错误:", errorMsg);
      set({ error: errorMsg, isLoading: false });
      return false;
    }
  },

  deleteCharacter: (gameId, name) => remove(gameId, "character", name),
  deleteItem: (gameId, name) => remove(gameId, "item", name),
  deleteLandmark: (gameId, name) => remove(gameId, "landmark", name),
  };
});
