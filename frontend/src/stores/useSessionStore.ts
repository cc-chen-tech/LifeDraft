/**
 * useSessionStore — 游戏会话状态管理
 *
 * 管理游戏会话的核心状态：gameId, sessionId, playerState, progress, roundInfo
 *
 * ★ 同步持久化 gameId 到 localStorage（key: "game-store"）
 * - P3-性能修复：只持久化 gameId。playerState 含随游戏时长无限增长的
 *   round_history/decision_history，每次变化全量 JSON.stringify 写 localStorage
 *   会阻塞主线程并消耗配额；恢复一律走服务端（getActive/loadGameState/syncState）。
 * - 初始化时同步读取，避免异步 hydration 竞态
 * - 旧版本遗留的 playerState 持久化数据在读取时自动瘦身重写
 */
import { create } from "zustand";
import type {
  GameStateResponse,
  DailyChapterLength,
  GameEvent,
  PlayerState,
  GameProgress,
  RoundInfo,
  CharacterSettings,
  CurrentEventData,
} from "@/lib/types";
import { hasReadableOptions } from "@/lib/storySource";
import { resolveRecoveredStoryText } from "@/lib/sessionRecovery";
import api from "@/lib/api";

// ★ 同步读取 localStorage 中的持久化数据
const PERSIST_KEY = "game-store";
export const SESSION_PERSIST_VERSION = 1;
const RETIRED_WEALTH_KEYS = new Set([
  "wealth",
  "wealth_ledger",
  "_active_wealth_transaction_id",
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function stripRetiredWealthKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stripRetiredWealthKeys);
  if (!isRecord(value)) return value;
  return Object.fromEntries(
    Object.entries(value)
      .filter(([key]) => !RETIRED_WEALTH_KEYS.has(key))
      .map(([key, nested]) => [key, stripRetiredWealthKeys(nested)])
  );
}

function hasRetiredWealthKeys(value: unknown): boolean {
  if (Array.isArray(value)) return value.some(hasRetiredWealthKeys);
  if (!isRecord(value)) return false;
  return Object.entries(value).some(
    ([key, nested]) => RETIRED_WEALTH_KEYS.has(key) || hasRetiredWealthKeys(nested)
  );
}

interface PersistedSessionState {
  state: { gameId: number | null; playerState: PlayerState | null };
  version: number;
}

export function migratePersistedSessionState(value: unknown): PersistedSessionState {
  const root = isRecord(value) ? value : {};
  const state = isRecord(root.state) ? root.state : {};
  const gameId = typeof state.gameId === "number" ? state.gameId : null;
  const cleanedPlayerState = stripRetiredWealthKeys(state.playerState);
  return {
    state: {
      gameId,
      playerState: isRecord(cleanedPlayerState) ? cleanedPlayerState as PlayerState : null,
    },
    version: SESSION_PERSIST_VERSION,
  };
}

function _readPersistedState(): { gameId: number | null } {
  if (typeof window === "undefined") return { gameId: null };
  try {
    const raw = window.localStorage.getItem(PERSIST_KEY);
    if (!raw) return { gameId: null };
    const migrated = migratePersistedSessionState(JSON.parse(raw));
    // P3-性能修复：旧版本可能持久化了完整的 playerState（可能数百 KB），
    // 读取时立即重写为仅含 gameId 的瘦身格式。
    if (isRecord(migrated.state.playerState) && migrated.state.playerState !== null) {
      window.localStorage.setItem(
        PERSIST_KEY,
        JSON.stringify({
          state: { gameId: migrated.state.gameId, playerState: null },
          version: SESSION_PERSIST_VERSION,
        }),
      );
    }
    return { gameId: migrated.state.gameId };
  } catch {
    return { gameId: null };
  }
}

function _writePersistedState(gameId: number | null): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(
      PERSIST_KEY,
      JSON.stringify({
        state: { gameId, playerState: null },
        version: SESSION_PERSIST_VERSION,
      }),
    );
  } catch { /* ignore quota errors */ }
}

const _persisted = _readPersistedState();

function recoverCurrentEvent(rawEvent: CurrentEventData | null, saveBranch?: string): GameEvent | null {
  if (!rawEvent) return null;
  return {
    ...(saveBranch ? { save_branch: saveBranch } : {}),
    story: rawEvent.event_description || rawEvent.story_text || "",
    options: hasReadableOptions(rawEvent.options) ? rawEvent.options : [],
    ...(rawEvent.event_id ? { event_id: rawEvent.event_id } : {}),
    ...(typeof rawEvent.revision === "number" ? { revision: rawEvent.revision } : {}),
    ...(rawEvent.story_date ? { story_date: rawEvent.story_date } : {}),
    ...(rawEvent.delivery_notice ? { delivery_notice: rawEvent.delivery_notice } : {}),
  };
}

// The active-session and explicit save endpoints both return GameStateResponse.
export function prepareGameSnapshot(state: GameStateResponse) {
  const rawEvent = state.current_event as (CurrentEventData & { story?: string }) | null;
  const event = recoverCurrentEvent(rawEvent, state.player_state?.save_branch);
  if (event && !event.story && typeof rawEvent?.story === "string") {
    event.story = rawEvent.story;
  }
  const playerState = stripRetiredWealthKeys(state.player_state) as PlayerState;
  // A versioned choice set cannot borrow last week's text. Old weekly
  // saves without a version still use their single saved resume payload.
  if (event && !event.story.trim() && (
    event.event_id || event.revision !== undefined || event.story_date || playerState?.timeline?.version === 2
  )) {
    return { event: null, playerState, storyText: "" };
  }
  const storyText = resolveRecoveredStoryText({
    eventStory: event?.story,
    playerState,
    progress: state.progress,
    roundInfo: state.round_info,
  });
  return { event, playerState, storyText };
}

// 浅比较辅助函数
let latestPlayerRead = 0;

const KEY_FIELDS = [
  "energy", "mood", "knowledge", "wealth", "age", "week", "current_round",
  "timeline_version", "timeline", "day_history", "save_branch",
];

function resumeViewChanged(
  newVal: PlayerState | GameProgress | RoundInfo,
  oldVal: PlayerState | GameProgress | RoundInfo
): boolean {
  const nextResumeView = (newVal as PlayerState).resume_view ?? null;
  const previousResumeView = (oldVal as PlayerState).resume_view ?? null;
  return JSON.stringify(nextResumeView) !== JSON.stringify(previousResumeView);
}

function shallowChanged(
  newVal: PlayerState | GameProgress | RoundInfo | null,
  oldVal: PlayerState | GameProgress | RoundInfo | null,
  keyFields: string[] = KEY_FIELDS
): boolean {
  if (newVal === oldVal) return false;
  if (!newVal || !oldVal) return true;
  return (
    keyFields.some((key) => (newVal as Record<string, unknown>)[key] !== (oldVal as Record<string, unknown>)[key]) ||
    resumeViewChanged(newVal, oldVal)
  );
}

// A response to an earlier load cannot acknowledge a later save conflict.
let sessionLoadRequest = 0;
let pendingLoad: { gameId: number; request: number } | null = null;

export function rejectPendingLoad(gameId: number): number {
  if (pendingLoad?.gameId === gameId) pendingLoad = null;
  return sessionLoadRequest;
}

interface ChapterPreference {
  value: DailyChapterLength;
  status: "idle" | "saving" | "error";
}

export function savedChapterLength(value: unknown): ChapterPreference | null {
  return value === "standard" || value === "listen" ? { value, status: "idle" } : null;
}

// A state read started before or during a write must not undo the newer choice.
export function chapterLengthUpdate(start: SessionState, current: SessionState, value: unknown) {
  const previous = start.dailyChapterLength;
  if (previous !== current.dailyChapterLength || previous?.status === "saving") return {};
  const saved = savedChapterLength(value);
  return saved?.value === previous?.value ? {} : { dailyChapterLength: saved };
}

export interface SessionState {
  completedLoad?: number;
  // Game session
  gameId: number | null;
  sessionId: string | null;
  playerState: PlayerState | null;
  progress: GameProgress | null;
  roundInfo: RoundInfo | null;
  isGameOver: boolean;

  // ★ 游戏设置
  enableSceneImage: boolean;
  dailyChapterLength: ChapterPreference | null;
  beginDailyChapterLengthChange: (value: DailyChapterLength) => {
    gameId: number;
    finish: (success: boolean) => void;
  } | undefined;
  constraintLevel: "fast" | "expert" | "master";

  // Actions
  setGameId: (gameId: number) => void;
  setGameSession: (gameId: number, sessionId: string) => void;
  loadGameState: (gameId: number, canCommit?: () => boolean) => Promise<{
    superseded?: boolean;
    event: GameEvent | null;
    storyText: string;
    characterSettings?: CharacterSettings;
    playerName?: string;
    constraintLevel?: "fast" | "expert" | "master";
  }>;
  syncState: (options?: { gameId?: number; signal?: AbortSignal; canCommit?: () => boolean }) => Promise<{
    event: GameEvent | null;
    hasNewOptions: boolean;
    eventStory?: string;
  } | "superseded" | void>;
  syncPlayerState: (canRecover?: () => boolean) => Promise<unknown>;
  saveGame: () => Promise<void>;
  resetSession: () => void;
  setGameOver: (over: boolean) => void;
  setEnableSceneImage: (enabled: boolean) => void;
  setConstraintLevel: (level: "fast" | "expert" | "master") => void;
}

export function collectionSource({ gameId, playerState }: SessionState) {
  const revision = playerState?.character_settings?.story_origin?.revision ?? 1;
  return [gameId, playerState?.save_branch ?? "original", revision].join(":");
}

export const useSessionStore = create<SessionState>()(
  (set, get) => ({
    // Initial State — 同步从 localStorage 恢复（仅 gameId；playerState 走服务端恢复）
    gameId: _persisted.gameId,
    sessionId: null,
    playerState: null,
    progress: null,
    roundInfo: null,
    isGameOver: false,
    enableSceneImage: true,
    dailyChapterLength: null,
    constraintLevel: "expert",

    // Actions
    setGameId: (gameId) => set((state) => ({
      gameId,
      dailyChapterLength: state.gameId === gameId ? state.dailyChapterLength : null,
    })),
    setGameSession: (gameId, sessionId) => set((state) => ({
      gameId, sessionId,
      dailyChapterLength: state.gameId === gameId ? state.dailyChapterLength : null,
    })),

    beginDailyChapterLengthChange: (value) => {
      const { gameId, dailyChapterLength: saved } = get();
      if (!gameId || !saved || saved.status === "saving" || saved.value === value) return;
      const pending: ChapterPreference = { value: saved.value, status: "saving" };
      set({ dailyChapterLength: pending });
      return {
        gameId,
        finish(success) {
          if (get().gameId !== gameId || get().dailyChapterLength !== pending) return;
          set({ dailyChapterLength: success
            ? { value, status: "idle" }
            : { value: saved.value, status: "error" },
          });
        },
      };
    },

    loadGameState: async (gameId, canCommit) => {
      console.log(`[loadGameState] Loading game ${gameId}...`);
      const load = { gameId, request: ++sessionLoadRequest };
      pendingLoad = load;
      const start = get();
      const state: GameStateResponse = await api.games.load(gameId);
      if (pendingLoad !== load || (canCommit && !canCommit())) {
        return { event: null, storyText: "", superseded: true };
      }
      pendingLoad = null;
      const { event, playerState, storyText } = prepareGameSnapshot(state);

      console.log(`[loadGameState] Backend event: hasEvent=${!!event}, storyLen=${event?.story.length || 0}`);
      console.log(`[loadGameState] Final storyText: ${storyText.length} chars`);

      // 提取 character_settings
      const loadedCharacterSettings = playerState?.character_settings;
      const loadedPlayerName = playerState?.player_name;

      set({
        gameId: state.game_id,
        ...(start.gameId === state.game_id && get().gameId === state.game_id
          ? chapterLengthUpdate(start, get(), state.daily_chapter_length)
          : { dailyChapterLength: savedChapterLength(state.daily_chapter_length) }),
        completedLoad: load.request,
        playerState,
        progress: state.progress,
        roundInfo: state.round_info,
        isGameOver: false,
        constraintLevel: state.constraint_level || "expert",
      });
      console.log(`[loadGameState] Loaded game ${gameId}`);

      // 返回需要由其他 store 处理的数据
      return {
        event,
        storyText,
        characterSettings: loadedCharacterSettings,
        playerName: loadedPlayerName,
        constraintLevel: state.constraint_level || "expert",
      };
    },

    syncState: async (options) => {
      const start = get();
      const gameId = options?.gameId ?? start.gameId;
      const isCurrentRequest = () =>
        !options?.signal?.aborted && get().gameId === gameId;
      const canCommit = () => isCurrentRequest() && (options?.canCommit?.() ?? true);
      console.log(`[syncState] Syncing game ${gameId}`);
      if (!gameId) return;

      let state;
      try {
        state = await api.gameplay.getState(gameId, options?.signal);
        if (!isCurrentRequest()) return;
        if (!canCommit()) return "superseded";
      } catch (err) {
        if (!canCommit()) return;
        const error = err as { status?: number; message?: string };
        if (error.status === 404 || String(error.message || "").includes("404")) {
          // A run-owned initialization must never enter the legacy mutating
          // reload path. Its caller decides how to recover after rechecking
          // the captured game/run identity.
          if (options?.gameId !== undefined || options?.signal) {
            throw err;
          }
          console.warn("[syncState] Session expired (404), reloading game to restore session...");
          try {
            const loaded = await get().loadGameState(gameId, canCommit);
            if (!isCurrentRequest()) return;
            if (loaded.superseded) return "superseded";
            console.log("[syncState] Game reloaded successfully");
            return {
              event: loaded.event,
              hasNewOptions: (loaded.event?.options?.length ?? 0) > 0,
              eventStory: loaded.storyText,
            };
          } catch (reloadErr) {
            if (!canCommit()) return;
            const reloadError = reloadErr as { status?: number; message?: string };
            console.error("[syncState] Failed to reload game:", reloadError);
            if (reloadError.status === 404 || String(reloadError.message || "").includes("not found")) {
              console.warn("[syncState] Game no longer exists in database, clearing local state...");
              set({
                gameId: null,
                dailyChapterLength: null,
                playerState: null,
                progress: null,
                roundInfo: null,
                isGameOver: false,
              });
            }
            throw reloadErr;
          }
        }
        throw err;
      }

      const rawEvent = state.current_event as CurrentEventData | null;
      const event = recoverCurrentEvent(rawEvent, state.player_state?.save_branch);

      const currentState = get();
      const updates: Partial<SessionState> = chapterLengthUpdate(start, currentState, state.daily_chapter_length);

      const playerState = stripRetiredWealthKeys(state.player_state) as PlayerState;
      if (
        hasRetiredWealthKeys(currentState.playerState) ||
        shallowChanged(playerState, currentState.playerState)
      ) {
        updates.playerState = playerState;
      }
      if (shallowChanged(state.progress, currentState.progress, ["week", "current_round", "rounds_per_week"])) {
        updates.progress = state.progress;
      }
      if (shallowChanged(state.round_info, currentState.roundInfo, ["current_round", "week"])) {
        updates.roundInfo = state.round_info;
      }
      if (state.constraint_level && state.constraint_level !== currentState.constraintLevel) {
        updates.constraintLevel = state.constraint_level;
      }

      if (!isCurrentRequest()) return;
      if (Object.keys(updates).length > 0) {
        console.log(`[syncState] Updating fields: ${Object.keys(updates).join(', ')}`);
        set(updates as SessionState);
      } else {
        console.log('[syncState] No updates needed');
      }

      // 返回事件数据供调用方处理
      return {
        event,
        hasNewOptions: (event?.options?.length ?? 0) > 0,
        eventStory: event?.story,
      };
    },

    syncPlayerState: async (canRecover) => {
      const request = ++latestPlayerRead;
      const start = get();
      const { gameId } = start;
      const ownsRead = () => request === latestPlayerRead &&
        get().gameId === gameId && get().sessionId === start.sessionId &&
        get().playerState === start.playerState && get().progress === start.progress &&
        get().roundInfo === start.roundInfo;
      console.log(`[syncPlayerState] Syncing player state for game ${gameId}`);
      if (!gameId) return;

      let state;
      try {
        state = await api.gameplay.getState(gameId);
        // Undefined tells the game store to clear its event after a 404 reload.
        if (!ownsRead()) return false;
      } catch (err) {
        if (!ownsRead()) return false;
        const error = err as { status?: number; message?: string };
        if (error.status === 404 || String(error.message || "").includes("404")) {
          const ownsReload = () => ownsRead() && (canRecover?.() ?? true);
          if (!ownsReload()) return false;
          console.warn("[syncPlayerState] Session expired (404), reloading game to restore session...");
          try {
            const loaded = await get().loadGameState(gameId, ownsReload);
            if (loaded.superseded) return false;
            console.log("[syncPlayerState] Game reloaded");
            return;
          } catch (reloadErr) {
            if (!ownsReload()) return false;
            console.error("[syncPlayerState] Failed to reload game:", reloadErr);
            throw reloadErr;
          }
        }
        throw err;
      }

      const currentState = get();
      const updates: Partial<SessionState> = chapterLengthUpdate(start, currentState, state.daily_chapter_length);

      const playerState = stripRetiredWealthKeys(state.player_state) as PlayerState;
      if (
        hasRetiredWealthKeys(currentState.playerState) ||
        shallowChanged(playerState, currentState.playerState)
      ) {
        updates.playerState = playerState;
      }
      if (shallowChanged(state.progress, currentState.progress, ["week", "current_round", "rounds_per_week"])) {
        updates.progress = state.progress;
      }
      if (shallowChanged(state.round_info, currentState.roundInfo, ["current_round", "week"])) {
        updates.roundInfo = state.round_info;
      }
      if (state.constraint_level && state.constraint_level !== currentState.constraintLevel) {
        updates.constraintLevel = state.constraint_level;
      }

      if (Object.keys(updates).length > 0) {
        console.log(`[syncPlayerState] Updating fields: ${Object.keys(updates).join(', ')}`);
        set(updates as SessionState);
      } else {
        console.log('[syncPlayerState] No updates needed');
      }

      return state;
    },

    saveGame: async () => {
      const { gameId } = get();
      if (!gameId) return;
      await api.games.save(gameId);
    },

    resetSession: () =>
      set({
        gameId: null,
        dailyChapterLength: null,
        sessionId: null,
        playerState: null,
        progress: null,
        roundInfo: null,
        isGameOver: false,
      }),

    setGameOver: (over) => set({ isGameOver: over }),
    setEnableSceneImage: (enabled) => set({ enableSceneImage: enabled }),
    setConstraintLevel: async (level) => {
      const { gameId } = get();
      if (gameId) {
        try {
          await api.games.updateSettings(gameId, { constraint_level: level });
        } catch (err) {
          console.error("[setConstraintLevel] Failed to update settings:", err);
        }
      }
      set({ constraintLevel: level });
    },
  })
);

// ★ 自动持久化：仅 gameId 变化时写回 localStorage（P3-性能修复：
// 不再随 playerState 每次变化全量序列化含无限增长历史的对象）。
useSessionStore.subscribe((state, prevState) => {
  if (state.gameId !== prevState.gameId) {
    _writePersistedState(state.gameId);
  }
});
