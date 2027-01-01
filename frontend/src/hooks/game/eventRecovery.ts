import { hasReadableOptions } from "@/lib/storySource";
import { resolveApiBase } from "@/lib/apiBase";
import type {
  DailyChapterLength,
  GameProgress,
  PlayerState,
  RoundInfo,
  StoryDeliveryNotice,
  GameEvent,
} from "@/lib/types";

export interface PersistedEventSnapshot extends GameEvent {
  gameOver: boolean;
}

export interface GameplayStateSnapshot {
  event: PersistedEventSnapshot | null;
  // An explicit null withdraws the control. Older servers omit the field.
  dailyChapterLength?: DailyChapterLength | null;
  playerState: PlayerState | null;
  progress: GameProgress | null;
  roundInfo: RoundInfo | null;
  gameOver: boolean;
}

function createRequestSignal(
  parentSignal: AbortSignal,
  timeoutMs?: number,
): {
  signal: AbortSignal;
  didTimeOut: () => boolean;
  cleanup: () => void;
} {
  if (timeoutMs === undefined) {
    return {
      signal: parentSignal,
      didTimeOut: () => false,
      cleanup: () => undefined,
    };
  }

  const controller = new AbortController();
  let timedOut = false;
  const abortFromParent = () => controller.abort();
  if (parentSignal.aborted) {
    controller.abort();
  } else {
    parentSignal.addEventListener("abort", abortFromParent, { once: true });
  }
  const timeoutId = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, Math.max(0, timeoutMs));

  return {
    signal: controller.signal,
    didTimeOut: () => timedOut,
    cleanup: () => {
      clearTimeout(timeoutId);
      parentSignal.removeEventListener("abort", abortFromParent);
    },
  };
}

export async function fetchGameplayStateSnapshot(
  gameId: number,
  parentSignal: AbortSignal,
  timeoutMs?: number,
  source: "session" | "saved-choice" = "session",
): Promise<GameplayStateSnapshot> {
  const request = createRequestSignal(parentSignal, timeoutMs);
  try {
    const path = source === "saved-choice" ? "/choice-snapshot" : "";
    const response = await fetch(`${resolveApiBase()}/games/${gameId}${path}`, {
      ...(source === "saved-choice" ? { cache: "no-store" as const } : {}),
      method: "GET",
      credentials: "include",
      headers: { "Content-Type": "application/json" },
      signal: request.signal,
    });

    if (!response.ok) {
      throw Object.assign(new Error(`HTTP error! status: ${response.status}`), {
        status: response.status,
      });
    }

    const state = await response.json() as {
      game_id?: unknown;
      daily_chapter_length?: unknown;
      current_event?: {
        event_id?: unknown;
        revision?: unknown;
        story_date?: unknown;
        event_description?: unknown;
        story_text?: unknown;
        story?: unknown;
        options?: unknown;
        delivery_notice?: unknown;
      } | null;
      player_state?: unknown;
      progress?: { week?: unknown; total_weeks?: unknown } | null;
      round_info?: unknown;
    };
    const playerState = state.player_state && typeof state.player_state === "object"
      ? state.player_state as PlayerState
      : null;
    const progress = state.progress && typeof state.progress === "object"
      ? state.progress as GameProgress
      : null;
    const roundInfo = state.round_info && typeof state.round_info === "object"
      ? state.round_info as RoundInfo
      : null;
    const resumePhase = playerState?.resume_view?.phase;
    const progressWeek = state.progress?.week;
    const totalWeeks = state.progress?.total_weeks;
    const gameOver = playerState?.timeline?.version === 2
      ? playerState.timeline.game_over === true
      : resumePhase === "ending" || (
          typeof progressWeek === "number" &&
          typeof totalWeeks === "number" &&
          totalWeeks > 0 &&
          progressWeek >= totalWeeks
        );
    const snapshot: GameplayStateSnapshot = { event: null, playerState, progress, roundInfo, gameOver };
    const length = state.daily_chapter_length;
    if (state.game_id === gameId && playerState?.timeline?.version === 2 &&
      (length === "standard" || length === "listen" || length === null)) {
      snapshot.dailyChapterLength = length;
    }
    const event = state.current_event;
    if (!event) return snapshot;

    const storyCandidates = [event.event_description, event.story_text, event.story];
    const story = storyCandidates.find(
      (value): value is string => typeof value === "string" && value.trim().length > 0,
    ) ?? "";
    const options = hasReadableOptions(event.options) ? event.options : [];
    const deliveryNotice = event.delivery_notice && typeof event.delivery_notice === "object"
      ? event.delivery_notice as StoryDeliveryNotice
      : undefined;
    return {
      ...snapshot,
      event: {
        story,
        options,
        gameOver,
        ...(playerState?.save_branch ? { save_branch: playerState.save_branch } : {}),
        ...(typeof event.event_id === "string" ? { event_id: event.event_id } : {}),
        ...(typeof event.revision === "number" ? { revision: event.revision } : {}),
        ...(typeof event.story_date === "string" ? { story_date: event.story_date } : {}),
        ...(deliveryNotice ? { delivery_notice: deliveryNotice } : {}),
      },
    };
  } catch (error) {
    if (request.didTimeOut() && !parentSignal.aborted) {
      throw new Error("Persisted gameplay snapshot request timed out");
    }
    throw error;
  } finally {
    request.cleanup();
  }
}

export async function fetchPersistedEventSnapshot(
  gameId: number,
  signal: AbortSignal,
  timeoutMs?: number,
): Promise<PersistedEventSnapshot | null> {
  const snapshot = await fetchGameplayStateSnapshot(gameId, signal, timeoutMs);
  if (snapshot.event) return snapshot.event;
  if (snapshot.gameOver) {
    return { story: "", options: [], gameOver: true };
  }
  return null;
}
