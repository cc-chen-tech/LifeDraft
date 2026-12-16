"use client";

import { useState, useCallback, useMemo } from "react";
import type { EventOption } from "@/lib/types";
import type { Phase } from "./usePhaseManager";
import type { SceneImageInfo } from "@/components/game/RoundHistoryDrawer";
import type { GenerateHistorySceneImage, RoundSceneImage } from "@/stores/useGameStore";

interface RoundHistoryItem {
  week: number;
  round: number;
  summary?: string;
  event_description?: string;
  story_continuation?: string;
  choice?: string;
  effects?: Record<string, unknown>;
  date_info?: { date_string?: string; year?: number; month?: number };
  scene_image?: SceneImageInfo | null;
  day_index?: number;
  story_date?: string;
  legacy_week?: number;
  legacy_round?: number;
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
  const [historyRoundIndex, setHistoryRoundIndex] = useState<number | null>(null);
  // ★ 独立的历史显示文本，不受 SSE 回调影响
  const [historyDisplayText, setHistoryDisplayText] = useState<string | null>(null);
  // ★ 历史场景图片状态
  const [historySceneImage, setHistorySceneImage] = useState<SceneImageInfo | null>(null);
  const [isLoadingHistoryImage, setIsLoadingHistoryImage] = useState(false);
  const [isGeneratingHistoryImage, setIsGeneratingHistoryImage] = useState(false);
  const [isRegeneratingHistoryImage, setIsRegeneratingHistoryImage] = useState(false);

  // Get round history from player state
  const roundHistory = useMemo(
    () => {
      const daily = playerState?.day_history;
      if (Array.isArray(daily)) {
        return daily.map((item) => {
          const entry = item as Record<string, unknown>;
          const dayIndex = Number(entry.day_index || 0);
          const legacyWeek = Number(entry.legacy_week);
          const legacyRound = Number(entry.legacy_round);
          const hasLegacyCoordinates =
            Number.isFinite(legacyWeek) && Number.isFinite(legacyRound);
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
      return (playerState?.round_history || []) as RoundHistoryItem[];
    },
    [playerState]
  );

  // Whether viewing history (not current round)
  const isViewingHistory = historyRoundIndex !== null;

  // ★ 实际显示的文本：历史模式下显示历史文本，否则显示当前文本
  const displayText = isViewingHistory ? (historyDisplayText || '') : storyText;

  // Open history drawer
  const handleOpenHistory = useCallback(() => {
    setShowHistory(true);
  }, []);

  // Select a history round to view
  const handleSelectHistoryRound = useCallback(async (index: number) => {
    const round = roundHistory[index];
    if (!round) return;

    // Build full story text
    const eventDesc = round.event_description || '';
    const continuation = round.story_continuation || '';
    const fullStory = eventDesc + (continuation ? '\n\n--- 选择后的故事发展 ---\n\n' + continuation : '');

    setHistoryRoundIndex(index);
    setHistoryDisplayText(fullStory || '(此轮次暂无故事内容)');
    setOptions([]);  // No options in history mode
    // ★ 不再改变 phase，让 SSE 继续正常工作

    // ★ 加载历史场景图片
    setIsLoadingHistoryImage(true);
    setHistorySceneImage(null);
    setStoreHistorySceneImage?.(null);
    
    try {
      // 优先使用 round 中已有的 scene_image
      if (round.scene_image) {
        const sceneImage: RoundSceneImage = {
          scene_id: round.scene_image.scene_id,
          week: round.week,
          round_number: round.round,
          stage: round.scene_image.stage || "result",
          image_url: round.scene_image.image_url,
          scene_description: round.scene_image.scene_description,
          referenced_images: [],
          created_at: round.scene_image.created_at || "",
        };
        setHistorySceneImage(round.scene_image);
        setStoreHistorySceneImage?.(sceneImage);
      } else if (fetchHistorySceneImage && gameId) {
        // 从 API 获取
        await fetchHistorySceneImage(round.week, round.round);
      }
    } catch (err) {
      console.error('[history] Failed to load scene image:', err);
    } finally {
      setIsLoadingHistoryImage(false);
    }

    console.log(`[history] Viewing round ${index}: week=${round.week}, round=${round.round}`);
  }, [roundHistory, setOptions, fetchHistorySceneImage, gameId, setStoreHistorySceneImage]);

  // Return to current round
  const handleBackToCurrent = useCallback(() => {
    // Clear history state
    setHistoryRoundIndex(null);
    setHistoryDisplayText(null);
    // ★ 清除历史图片状态
    setHistorySceneImage(null);
    setStoreHistorySceneImage?.(null);
    setIsLoadingHistoryImage(false);
    setIsGeneratingHistoryImage(false);
    setIsRegeneratingHistoryImage(false);

    // ★ 恢复当前事件的选项（如果已完成生成）
    if (currentEvent?.options?.length) {
      setOptions(currentEvent.options);
    }

    console.log('[history] Returned to current round, current story length:', storyText.length);
  }, [currentEvent, setOptions, storyText.length, setStoreHistorySceneImage]);

  // ★ 为历史轮次生成场景图片
  const handleGenerateHistoryImage = useCallback(async (week: number, round: number, text: string) => {
    if (!generateHistorySceneImage) return;
    
    setIsGeneratingHistoryImage(true);
    try {
      // Migrated entries retain their original scene coordinates. Only the
      // selected day itself can supply the historical date and day index.
      const selected = historyRoundIndex === null ? null : roundHistory[historyRoundIndex];
      const days = playerState?.day_history;
      const day = historyRoundIndex !== null && Array.isArray(days) ? days[historyRoundIndex] : null;
      if (selected?.week === week && selected.round === round && day?.story_date &&
          Number.isSafeInteger(day.day_index) && day.day_index >= 0) {
        await generateHistorySceneImage(week, round, text, undefined, {
          story_date: day.story_date, day_index: day.day_index,
        });
      } else {
        await generateHistorySceneImage(week, round, text);
      }
      // 生成成功后重新获取图片
      if (fetchHistorySceneImage) {
        await fetchHistorySceneImage(week, round);
      }
    } catch (err) {
      console.error('[history] Failed to generate scene image:', err);
    } finally {
      setIsGeneratingHistoryImage(false);
    }
  }, [generateHistorySceneImage, fetchHistorySceneImage, historyRoundIndex, roundHistory, playerState]);

  // ★ 重新生成历史轮次场景图片
  const handleRegenerateHistoryImage = useCallback(async (
    week: number, 
    round: number, 
    text: string, 
    userPrompt: string, 
    sceneId: number
  ) => {
    if (!regenerateHistorySceneImage) return;
    
    setIsRegeneratingHistoryImage(true);
    try {
      await regenerateHistorySceneImage(week, round, text, userPrompt, sceneId);
      // 重新生成成功后重新获取图片
      if (fetchHistorySceneImage) {
        await fetchHistorySceneImage(week, round);
      }
    } catch (err) {
      console.error('[history] Failed to regenerate scene image:', err);
    } finally {
      setIsRegeneratingHistoryImage(false);
    }
  }, [regenerateHistorySceneImage, fetchHistorySceneImage]);

  // 获取当前历史轮次的信息
  const currentHistoryRound = historyRoundIndex !== null ? roundHistory[historyRoundIndex] : null;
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
    historyRoundIndex,
    isViewingHistory,
    historyDisplayText,  // ★ 暴露给外部使用
    displayText,  // ★ 实际显示的文本
    // ★ 历史场景图片状态
    historySceneImage,
    isLoadingHistoryImage,
    isGeneratingHistoryImage,
    isRegeneratingHistoryImage,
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
