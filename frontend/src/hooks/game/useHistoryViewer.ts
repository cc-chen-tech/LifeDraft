"use client";

import { useState, useCallback, useEffect, useMemo } from "react";
import { api, type PriorChapter } from "@/lib/api";
import type { EventOption, ReadingContext } from "@/lib/types";
import type { Phase } from "./usePhaseManager";
import type { SceneImageInfo } from "@/components/game/RoundHistoryDrawer";
import type { GenerateHistorySceneImage, RoundSceneImage } from "@/stores/useGameStore";

interface RoundHistoryItem {
  title?: string;
  week: number;
  round: number;
  summary?: string;
  event_description?: string;
  story_continuation?: string;
  choice?: string;
  choice_option_index?: number;
  choice_source_digest?: string;
  event_id?: string | number;
  revision?: number;
  effects?: Record<string, unknown>;
  date_info?: { date_string?: string; year?: number; month?: number };
  scene_image?: SceneImageInfo | null;
  day_index?: number;
  story_date?: string;
  unlocated?: boolean;
  legacy_week?: number;
  legacy_round?: number;
}

// Weekly saves may use integer strings. Null, blank, booleans and fractional
// values must never redirect a historical image or reading to a different slot.
function historyCoordinate(value: unknown): number | null {
  const raw = typeof value === "string" ? value.trim() : value;
  if (typeof raw !== "number" && (typeof raw !== "string" || !/^\+?\d+(?:\.0+)?$/.test(raw))) {
    return null;
  }
  const number = Number(raw);
  return Number.isSafeInteger(number) && number >= 0 ? number : null;
}

// Keep readable prose in the drawer even when no slot can be proven.
// The placeholder coordinates only group text and never reach media requests.
function undatedStory(item: Record<string, unknown>): RoundHistoryItem {
  return { ...item, unlocated: true, week: -1, round: -1, scene_image: null };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

// Index alone is unsafe after a rewind or an edit. A new summary, image or
// later chapter does not invalidate the prose a reader already has open.
function sameChapter(a: RoundHistoryItem, b: RoundHistoryItem) {
  return a.week === b.week && a.round === b.round && a.unlocated === b.unlocated &&
    a.day_index === b.day_index && a.story_date === b.story_date &&
    a.date_info?.date_string === b.date_info?.date_string &&
    a.event_id === b.event_id && a.revision === b.revision &&
    a.choice_source_digest === b.choice_source_digest &&
    a.choice_option_index === b.choice_option_index && a.choice === b.choice &&
    a.event_description === b.event_description && a.story_continuation === b.story_continuation;
}

function prose(value: unknown) {
  return typeof value === "string" && value.trim() ? value : "";
}

export function historyStoryText(round: RoundHistoryItem) {
  const event = prose(round.event_description);
  const continuation = prose(round.story_continuation);
  if (!event) return continuation;
  return event + (continuation ? "\n\n--- 选择后的故事发展 ---\n\n" + continuation : "");
}

export function historyReadingContext(gameId: number, round: RoundHistoryItem, text: string): ReadingContext {
  return {
    source_type: "history_round",
    game_id: gameId,
    week: round.week,
    round_number: round.round,
    stage: "history",
    attempt_id: `history-${round.day_index ?? `${round.week}-${round.round}`}`,
    day_index: round.title ? null : round.day_index ?? round.week * 3 + round.round,
    story_date: round.story_date ?? round.date_info?.date_string ?? null,
    text_hash: "pending-client-hash",
    text,
  };
}

interface UseHistoryViewerParams {
  playerState: Record<string, unknown> | null;
  storyText: string;
  currentEvent: { story: string; options: EventOption[] } | null;
  phaseRef: React.MutableRefObject<Phase>;
  setPhase: (phase: Phase | ((prev: Phase) => Phase)) => void;
  setOptions: (options: EventOption[]) => void;
  generatingRef: React.MutableRefObject<boolean>;
  gameId: number | null;
  fetchHistorySceneImage?: (week: number, round: number) => Promise<void>;
  generateHistorySceneImage?: GenerateHistorySceneImage;
  regenerateHistorySceneImage?: (week: number, round: number, storyText: string, userPrompt: string, sceneId: number) => Promise<void>;
  setHistorySceneImage?: (image: RoundSceneImage | null) => void;
}

/**
 * Hook for managing history viewing functionality.
 * Allows players to review past rounds without affecting current game state.
 * 
 * ★ 支持在生成中查看历史：
 * - 使用独立的 historyDisplayText 存储历史内容
 * - SSE 回调继续更新 storyText
 * - 用户返回时显示最新的 storyText
 */
export function useHistoryViewer({
  playerState,
  storyText,
  currentEvent,
  setOptions,
  gameId,
  fetchHistorySceneImage,
  generateHistorySceneImage,
  regenerateHistorySceneImage,
  setHistorySceneImage: setStoreHistorySceneImage,
}: UseHistoryViewerParams) {
  // History state
  const [showHistory, setShowHistory] = useState(false);
  const branch = playerState?.save_branch ?? "original";
  const [selection, setSelection] = useState<{
    gameId: number | null;
    branch: unknown;
    index: number;
    chapter: RoundHistoryItem;
  } | null>(null);

  const archiveId = playerState?.prior_narrative ? gameId : null;
  const [archive, setArchive] = useState<{ id: number; chapters: PriorChapter[] | null } | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!archiveId) return;
    const controller = new AbortController();
    api.games.priorChapters(archiveId, controller.signal).then(chapters => {
      if (!controller.signal.aborted) setArchive({id: archiveId, chapters});
    }).catch(() => {
      if (!controller.signal.aborted) setArchive({id: archiveId, chapters: null});
    });
    return () => controller.abort();
  }, [archiveId, attempt]);
  const prior = archiveId && archive?.id === archiveId ? archive.chapters : undefined;
  const historyStatus = archiveId && !prior ? {
    failed: prior === null,
    retry: () => { setArchive(null); setAttempt(count => count + 1); },
  } : undefined;

  // Archive positions never advance or overwrite the actual game calendar.
  const played = useMemo<RoundHistoryItem[]>(
    () => {
      const daily = playerState?.day_history;
      const timeline = playerState?.timeline as { version?: number } | null | undefined;
      // PlayerState serializes day_history: [] even for a live weekly game.
      // An empty calendar, on the other hand, must not expose the old rounds.
      if (timeline?.version === 2 || playerState?.timeline_version === 2 ||
          (Array.isArray(daily) && daily.length > 0)) {
        if (!Array.isArray(daily)) return [];
        return daily.filter(isRecord).map((item) => {
          const entry = item as Record<string, unknown>;
          const dayIndex = historyCoordinate(entry.day_index);
          if (dayIndex === null) return undatedStory(item);
          const legacyWeek = historyCoordinate(entry.legacy_week);
          const legacyRound = historyCoordinate(entry.legacy_round);
          const hasLegacyCoordinates = legacyWeek !== null && legacyRound !== null;
          return {
            ...entry,
            week: hasLegacyCoordinates ? legacyWeek : Math.floor(dayIndex / 7),
            round: hasLegacyCoordinates ? legacyRound : dayIndex,
            day_index: dayIndex,
            story_date: String(entry.story_date || ""),
            effects: entry.effects_applied,
          } as RoundHistoryItem;
        });
      }
      const weekly = playerState?.round_history;
      if (!Array.isArray(weekly)) return [];
      return weekly.filter(isRecord).map((item) => {
        const week = historyCoordinate(item.week);
        const round = historyCoordinate(item.round);
        if (week === null || round === null) return undatedStory(item);
        return { ...item, week, round } as RoundHistoryItem;
      });
    },
    [playerState]
  );

  const roundHistory = useMemo<RoundHistoryItem[]>(() => prior?.length ? [...prior, ...played] : played, [prior, played]);
  const selected = selection && roundHistory[selection.index];
  const active = selection && selection.gameId === gameId && selection.branch === branch &&
    selected && sameChapter(selection.chapter, selected) ? selected : null;
  const historyRoundIndex = active && selection ? selection.index : null;
  const fullStory = active ? historyStoryText(active) : "";
  const historyDisplayText = active
    ? fullStory || prose(active.summary) || "(此轮次暂无故事内容)"
    : null;
  const isViewingHistory = !!active;
  const displayText = historyDisplayText ?? storyText;
  const currentHistoryRound = active && !active.unlocated && fullStory ? active : null;

  // Detach in this render, then cancel the old media request and restore
  // only the current game's choices. A→B→A must never reopen the first A.
  useEffect(() => {
    if (!selection || active) return;
    setSelection(null);
    setStoreHistorySceneImage?.(null);
    if (selection.gameId === gameId && currentEvent?.options?.length) {
      setOptions(currentEvent.options);
    }
  }, [active, currentEvent, gameId, selection, setOptions, setStoreHistorySceneImage]);

  // Open history drawer
  const handleOpenHistory = useCallback(() => {
    setShowHistory(true);
  }, []);

  // Select a history round to view
  const handleSelectHistoryRound = useCallback(async (index: number) => {
    const round = roundHistory[index];
    if (!round) return;

    setSelection({ gameId, branch, index, chapter: round });
    setOptions([]);  // No options in history mode
    // ★ 不再改变 phase，让 SSE 继续正常工作

    // ★ 加载历史场景图片
    setStoreHistorySceneImage?.(null);
    if (round.unlocated || !historyStoryText(round)) return;

    try {
      // 优先使用 round 中已有的 scene_image
      if (round.scene_image) {
        const sceneImage: RoundSceneImage = {
          scene_id: round.scene_image.scene_id,
          week: round.week,
          round_number: round.round,
          day_index: round.day_index,
          story_date: round.story_date,
          stage: round.scene_image.stage || "result",
          image_url: round.scene_image.image_url,
          scene_description: round.scene_image.scene_description,
          referenced_images: [],
          created_at: round.scene_image.created_at || "",
        };
        setStoreHistorySceneImage?.(sceneImage);
      } else if (fetchHistorySceneImage && gameId) {
        // 从 API 获取
        await fetchHistorySceneImage(round.week, round.round);
      }
    } catch (err) {
      console.error('[history] Failed to load scene image:', err);
    }

    console.log(`[history] Viewing round ${index}: week=${round.week}, round=${round.round}`);
  }, [roundHistory, branch, setOptions, fetchHistorySceneImage, gameId, setStoreHistorySceneImage]);

  // Return to current round
  const handleBackToCurrent = useCallback(() => {
    // Clear history state
    setSelection(null);
    // ★ 清除历史图片状态
    setStoreHistorySceneImage?.(null);

    // ★ 恢复当前事件的选项（如果已完成生成）
    if (currentEvent?.options?.length) {
      setOptions(currentEvent.options);
    }

    console.log('[history] Returned to current round, current story length:', storyText.length);
  }, [currentEvent, setOptions, storyText.length, setStoreHistorySceneImage]);

  // ★ 为历史轮次生成场景图片
  const handleGenerateHistoryImage = useCallback(async (week: number, round: number, text: string) => {
    const day = currentHistoryRound;
    if (!generateHistorySceneImage || !day || day.week !== week ||
        day.round !== round || text !== fullStory) return;

    try {
      if (day.story_date && day.day_index !== undefined && Array.isArray(playerState?.day_history) &&
          playerState.day_history.length > 0) {
        await generateHistorySceneImage(week, round, text, undefined, {
          story_date: day.story_date, day_index: day.day_index,
        });
      } else {
        await generateHistorySceneImage(week, round, text);
      }
    } catch (err) {
      console.error('[history] Failed to generate scene image:', err);
    }
  }, [generateHistorySceneImage, currentHistoryRound, fullStory, playerState]);

  // ★ 重新生成历史轮次场景图片
  const handleRegenerateHistoryImage = useCallback(async (
    week: number, 
    round: number, 
    text: string, 
    userPrompt: string, 
    sceneId: number
  ) => {
    if (!regenerateHistorySceneImage || !currentHistoryRound || currentHistoryRound.week !== week ||
        currentHistoryRound.round !== round || text !== fullStory) return;
    
    try {
      await regenerateHistorySceneImage(week, round, text, userPrompt, sceneId);
    } catch (err) {
      console.error('[history] Failed to regenerate scene image:', err);
    }
  }, [regenerateHistorySceneImage, currentHistoryRound, fullStory]);

  // 获取当前历史轮次的信息
  const historyChapterNumber = historyRoundIndex === null ? null : historyRoundIndex + 1;
  const historyChapterCount = roundHistory.length;
  const hasPreviousHistoryRound = historyRoundIndex !== null && historyRoundIndex > 0;
  const hasNextHistoryRound =
    historyRoundIndex !== null && historyRoundIndex < roundHistory.length - 1;

  const handlePreviousHistoryRound = useCallback(async () => {
    if (historyRoundIndex === null || historyRoundIndex <= 0) return;
    await handleSelectHistoryRound(historyRoundIndex - 1);
  }, [handleSelectHistoryRound, historyRoundIndex]);

  const handleNextHistoryRound = useCallback(async () => {
    if (historyRoundIndex === null || historyRoundIndex >= roundHistory.length - 1) return;
    await handleSelectHistoryRound(historyRoundIndex + 1);
  }, [handleSelectHistoryRound, historyRoundIndex, roundHistory.length]);

  return {
    // State
    showHistory,
    setShowHistory,
    roundHistory,
    historyStatus,
    historyRoundIndex,
    isViewingHistory,
    historyDisplayText,  // ★ 暴露给外部使用
    displayText,  // ★ 实际显示的文本
    currentHistoryRound,
    historyChapterNumber,
    historyChapterCount,
    hasPreviousHistoryRound,
    hasNextHistoryRound,
    // Handlers
    handleOpenHistory,
    handleSelectHistoryRound,
    handleBackToCurrent,
    handlePreviousHistoryRound,
    handleNextHistoryRound,
    handleGenerateHistoryImage,
    handleRegenerateHistoryImage,
  };
}
