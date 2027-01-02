"use client";

import { useState, useEffect, useLayoutEffect, Suspense, useCallback, useMemo, useRef } from "react";
import Link from "next/link";
import { Button } from "@/components/ui/button";
import {
  Sheet,
  SheetClose,
  SheetContent,
  SheetTitle,
} from "@/components/ui/sheet";
import { GenerationFailureDetails, generationFailureSummary } from "@/components/game/GenerationFailureDetails";
import { PlayPhaseContent } from "@/components/game/PlayPhaseContent";
import { PlayReadingFrame } from "@/components/game/PlayReadingFrame";
import { NarrativeLoadingState, getNarrativeLoadingDelay } from "@/components/narrative-loading/NarrativeLoadingState";
import {
  ChatBar,
  type ChatBarAction,
  type ChatBarCommand,
} from "@/components/game/ChatBar";
import { RoundHistoryDrawer } from "@/components/game/RoundHistoryDrawer";
import { RoundSceneImageDisplay } from "@/components/game/RoundSceneImage";
import { HistorySceneImage } from "@/components/game/HistorySceneImage";
import { CollectionPanel } from "@/components/game/CollectionPanel";
import { StoryVideoPanel } from "@/components/game/StoryVideoPanel";
import { createStoryAudioSession } from "@/components/game/StoryAudioBuffer";
import { StoryListeningExperience } from "@/components/game/StoryListeningExperience";
import { DailyTransitionLayer } from "@/components/game/DailyTransitionLayer";
import { getSceneImageDisplayMode } from "@/components/game/sceneImageStagePolicy";
import {
  FeedbackNotice,
} from "@/components/story101";

import { usePlayGame } from "@/hooks/usePlayGame";
import { historyReadingContext, historyStoryText } from "@/hooks/game/useHistoryViewer";
import { useDelayedLoading } from "@/hooks/useDelayedLoading";
import { useGameIdFromUrl } from "@/hooks/useGameIdFromUrl";
import { useDailyTransition } from "@/hooks/game/useDailyTransition";
import { useSleepMode } from "@/hooks/game/useSleepMode";
import { INITIAL_DAILY_GENERATION_COMMAND, isCompleteClientEvent } from "@/hooks/game/dailyGenerationCommand";
import { useGameStore } from "@/stores/useGameStore";
import { useEventStore } from "@/stores/useEventStore";
import { useImageStore } from "@/stores/useImageStore";
import { sceneKey, useSceneImageStore } from "@/stores/useSceneImageStore";
import { useUIStore } from "@/stores/useUIStore";
import { api } from "@/lib/api";
import type { EventOption, GameEvent, StoryDeliveryNotice } from "@/lib/types";
import { isWithinInputLimit } from "@/lib/inputLimits";
import { INPUT_LIMITS } from "@/types/input-limits.generated";
import {
  Loader2,
  Home,
  CheckCircle2,
  XCircle,
  X,
} from "lucide-react";

/**
 * GameIdSync - 内部组件，使用 useGameIdFromUrl 同步 URL 参数
 * 必须包裹在 Suspense 中
 */
function GameIdSync() {
  useGameIdFromUrl();
  return null;
}

type PageFeedbackState = {
  key: string;
  type: "success" | "error";
  message: string;
};

/**
 * PlayPage - Main game play page component.
 *
 * Uses usePlayGame hook for all business logic.
 * This component only handles UI rendering.
 */
export default function PlayPage() {
  // ★ 收集面板状态
  const [showCollection, setShowCollection] = useState(false);
  const [activeSidePanel, setActiveSidePanel] = useState<"collection" | "history" | null>(null);

  // ★ 故事风格状态
  const [narrativeStyleId, setNarrativeStyleId] = useState<string>("");
  const [narrativeStyleOptions, setNarrativeStyleOptions] = useState<Array<{ style_id: string; style_name: string; description: string }>>([]);
  const [styleLoading, setStyleLoading] = useState(false);
  const assistantCommandId = useRef(0);
  const [assistantCommand, setAssistantCommand] = useState<ChatBarCommand | null>(null);
  const [assistantSurfaceOpen, setAssistantSurfaceOpen] = useState(false);
  const [toolsSurfaceOpen, setToolsSurfaceOpen] = useState(false);
  const [queuedPageFeedback, setQueuedPageFeedback] = useState<PageFeedbackState | null>(null);
  const lastObservedFeedbackKeyRef = useRef<string | null>(null);
  const collectionReturnFocusRef = useRef<HTMLElement | null>(null);
  const historyReturnFocusRef = useRef<HTMLElement | null>(null);

  const {
    // State
    phase,
    options,
    summaryText,
    roundSummary,
    saveToast,
    regenerateToast,
    regenerationFailure,
    dailyGenerationCommand,
    transport: gameplayTransport,
    loadingOperation: gameplayOperation,
    loadingIdentity,
    isPrefetching,  // ★ 预生成状态

    // Store values
    gameId,
    playerState,
    progress,
    roundInfo,
    storyText,
    currentEvent,

    // Refs
    storyContainerRef,

    // Actions
    setOptions,
    setStoryText,

    // Handlers
    handleChoice,
    handleCustomChoice,
    handleContinueAfterSummary,
    handleContinueToNextRound,
    handleRegenerate,
    handleDailyStoryAction,
    generateEvent,
    recoverEventGeneration,
    recoverChoiceGeneration,

    // Utilities
    restoreFailed,
    retryRestore,
    hydrated,
    router,
    
    // ★ 历史回顾
    showHistory,
    setShowHistory,
    roundHistory,
    historyStatus,
    historyRoundIndex,
    isViewingHistory,
    displayText,  // ★ 实际显示的文本（历史模式下显示历史，否则显示当前）
    historyDisplayText,  // ★ 历史显示文本
    currentHistoryRound,  // ★ 当前查看的历史轮次
    historyChapterNumber,
    historyChapterCount,
    hasNextHistoryRound,
    handleOpenHistory,
    handleSelectHistoryRound,
    handlePreviousHistoryRound,
    handleNextHistoryRound,
    handleBackToCurrent,
    handleGenerateHistoryImage,  // ★ 生成历史图片
    handleRegenerateHistoryImage,  // ★ 重新生成历史图片
    
    // ★ 场景插画
    currentRoundSceneImage,
    eventSceneImage,  // ★ 事件插画
    resultSceneImage,  // ★ 结果插画
    isLoadingRoundSceneImage,
    roundSceneError: sceneError,
    isRegeneratingRoundScene,
    fetchRoundSceneImage,
    regenerateRoundSceneImage,
    // ★ 历史场景插画
    historySceneImage,
    isLoadingHistoryImage,
    isGeneratingHistoryImage,
    isRegeneratingHistoryImage,
    currentRound,
  } = usePlayGame();

  const storyAudio = useMemo(() => createStoryAudioSession(Number(gameId)), [gameId]);
  useEffect(() => () => storyAudio.handOff(null), [storyAudio]);
  const nextHistoryChapter = useMemo(() => {
    if (!isViewingHistory || !hasNextHistoryRound || historyRoundIndex == null) return;
    const next = roundHistory[historyRoundIndex + 1];
    if (!next || next.unlocated) return;
    const text = historyStoryText(next);
    if (text.trim()) return historyReadingContext(Number(gameId), next, text);
  }, [gameId, hasNextHistoryRound, historyRoundIndex, isViewingHistory, roundHistory]);
  const processingMessage = useUIStore((state) => state.processingMessage);
  const resultSceneRound = Math.max(0, currentRound - 1);
  const isDailyTimeline = playerState?.timeline?.version === 2;
  const dayIndex = isDailyTimeline ? playerState?.timeline?.day_index : undefined;
  const sceneStage = phase === 'options' ? 'event' : 'result';
  const sceneRound = dayIndex ?? (sceneStage === 'event' ? currentRound : resultSceneRound);
  const sceneWeek = dayIndex == null ? Number(progress?.week ?? 0) : Math.floor(dayIndex / 7);
  const referenceId = useImageStore(s => s.selectedImageId);
  const sceneFailure = useSceneImageStore(s =>
    s.reviewFailures[sceneKey(Number(gameId), sceneRound, sceneWeek, sceneStage)]
  );
  const reviewFailure = sceneFailure?.referenceId === referenceId ? sceneFailure : undefined;
  const roundSceneError = reviewFailure?.message || sceneError;
  const isCurrentStoryBusy = phase === "loading" || phase === "generating" || phase === "choosing";
  const isUnifiedGameplayFailure =
    phase === "error" && gameplayTransport === "failed";
  const hasInlineStoryError =
    phase === "error" && !isUnifiedGameplayFailure;
  const unconfirmedChoiceGameId = useEventStore(state => state.unconfirmedChoiceGameId);
  const missingChoiceSource = !currentEvent && gameId !== null && unconfirmedChoiceGameId === gameId;
  const showStoryConflict = !isViewingHistory && (
    dailyGenerationCommand?.failure?.code === "STORY_VERSION_CONFLICT" ||
    (phase === "options" && missingChoiceSource)
  );
  const sleepMode = useSleepMode({
    gameId, dayIndex, branch: playerState?.save_branch, event: currentEvent, phase,
    blocked: !isDailyTimeline || isViewingHistory || showStoryConflict || Boolean(playerState?.timeline?.game_over),
    onChoice: index => { void handleChoice(index, false, "sleep"); },
  });
  const dailyTransition = useDailyTransition({
    isDailyTimeline,
    hasCurrentOptions: Boolean(currentEvent?.options?.length),
    sleepMode: sleepMode.days !== null,
    phase,
    storyText,
    playerState,
  });
  const transition = !isViewingHistory && !showStoryConflict ? dailyTransition.active : null;
  useLayoutEffect(() => {
    if (transition?.nextDate) return storyAudio.warmInputs(transition.nextDate);
  }, [storyAudio, transition]);

  // Choice confirmation clears yesterday's event. The subsequent save read
  // checks branch and day before committing a promoted recommendation. Its
  // recording may be prepared while /event confirms what we should display.
  const saved = playerState?.current_event_data;
  const confirmed = phase === "options";
  const canPrepareSaved = transition && !confirmed && phase !== "error" &&
    transition.nextDate === playerState?.timeline?.current_date &&
    saved?.story_date === transition.nextDate && isCompleteClientEvent(saved);
  const dailyText = confirmed ? displayText : canPrepareSaved ? saved.event_description ?? "" : "";
  const edition = confirmed ? currentEvent : saved;
  const dailyKey = JSON.stringify([gameId, playerState?.save_branch, dayIndex, edition?.event_id, edition?.revision]);
  const shouldRenderGameplayLoading =
    isCurrentStoryBusy || isUnifiedGameplayFailure || showStoryConflict;
  const hasCompetingSurfaceOpen =
    assistantSurfaceOpen ||
    toolsSurfaceOpen ||
    showCollection ||
    showHistory;
  const sceneImageDisplayMode = getSceneImageDisplayMode({
    phase,
    hasEventSceneImage: Boolean(eventSceneImage),
    hasResultSceneImage: Boolean(resultSceneImage),
    hasCurrentRoundSceneImage: Boolean(currentRoundSceneImage),
    isLoadingRoundSceneImage,
  });
  const storyRewriteOverLimit = !isWithinInputLimit(
    storyText,
    INPUT_LIMITS.fullStory,
  );
  const storyRewriteDisabled = !storyText.trim() || storyRewriteOverLimit;
  const storyRewriteDisabledReason = !storyText.trim()
    ? "暂无可改写的故事"
    : storyRewriteOverLimit
      ? `当前故事超过 ${INPUT_LIMITS.fullStory} 字，无法提交改写`
      : undefined;
  const terminalRegenerateToast =
    regenerateToast &&
    (regenerateToast.type === "success" || regenerateToast.type === "error")
      ? regenerateToast
      : null;
  const rawTerminalFeedbackType: PageFeedbackState["type"] | null =
    terminalRegenerateToast?.type === "success"
      ? "success"
      : terminalRegenerateToast?.type === "error"
        ? "error"
        : saveToast;
  const rawTerminalFeedbackMessage = terminalRegenerateToast
    ? terminalRegenerateToast.message
    : saveToast === "success"
      ? "已保存"
      : saveToast === "error"
        ? "保存失败"
        : null;
  const rawTerminalFeedbackKey = rawTerminalFeedbackType && rawTerminalFeedbackMessage
    ? `${rawTerminalFeedbackType}:${rawTerminalFeedbackMessage}`
    : "";

  useEffect(() => {
    if (!rawTerminalFeedbackKey || !rawTerminalFeedbackType || !rawTerminalFeedbackMessage) {
      lastObservedFeedbackKeyRef.current = null;
      return;
    }
    if (lastObservedFeedbackKeyRef.current === rawTerminalFeedbackKey) return;

    lastObservedFeedbackKeyRef.current = rawTerminalFeedbackKey;
    setQueuedPageFeedback({
      key: rawTerminalFeedbackKey,
      type: rawTerminalFeedbackType,
      message: rawTerminalFeedbackMessage,
    });
  }, [
    rawTerminalFeedbackKey,
    rawTerminalFeedbackMessage,
    rawTerminalFeedbackType,
  ]);

  const pageFeedbackBlocked =
    shouldRenderGameplayLoading || hasCompetingSurfaceOpen;
  const loadingPageFeedback = regenerateToast?.type === "loading"
    ? {
        key: `loading:${regenerateToast.message}`,
        type: "loading" as const,
        message: regenerateToast.message,
      }
    : null;
  const pageFeedback = pageFeedbackBlocked
    ? null
    : loadingPageFeedback ?? queuedPageFeedback;
  const pageFeedbackType = pageFeedback?.type ?? null;
  const pageFeedbackMessage = pageFeedback?.message ?? null;
  const announceSceneImageError = Boolean(
    roundSceneError &&
      !pageFeedback &&
      !hasInlineStoryError &&
      !hasCompetingSurfaceOpen &&
      !shouldRenderGameplayLoading,
  );

  useEffect(() => {
    if (!pageFeedback || pageFeedback.type === "loading") return;

    const timeout = window.setTimeout(() => {
      setQueuedPageFeedback((current) =>
        current?.key === pageFeedback.key ? null : current,
      );
    }, pageFeedback.type === "error" ? 3000 : 2000);
    return () => window.clearTimeout(timeout);
  }, [pageFeedback]);

  // ★ 游戏设置
  const constraintLevel = useGameStore((state) => state.constraintLevel);
  const setConstraintLevel = useGameStore((state) => state.setConstraintLevel);
  const enableSceneImage = useGameStore((state) => state.enableSceneImage);
  const setEnableSceneImage = useGameStore((state) => state.setEnableSceneImage);
  const isGameplayDelayed = useDelayedLoading({
    isLoading: isCurrentStoryBusy,
    delay: getNarrativeLoadingDelay("gameplay", constraintLevel),
    loadingIdentity,
  });
  const isHydrationLoadingVisible = useDelayedLoading({
    isLoading: !hydrated,
    delay: getNarrativeLoadingDelay("hydrate"),
    loadingIdentity: "play-hydration",
  });

  // ★ 加载故事风格
  const loadNarrativeStyles = useCallback(async () => {
    if (!gameId || narrativeStyleOptions.length > 0) return;
    setStyleLoading(true);
    try {
      const gid = Number(gameId);
      const [options, current] = await Promise.all([
        api.games.listNarrativeStyles(gid),
        api.games.getNarrativeStyle(gid),
      ]);
      setNarrativeStyleOptions(options);
      setNarrativeStyleId(current.style_id);
    } catch (err) {
      console.error("[loadNarrativeStyles]", err);
    } finally {
      setStyleLoading(false);
    }
  }, [gameId, narrativeStyleOptions.length]);

  const handleStyleChange = useCallback(async (styleId: string) => {
    if (!gameId) return;
    setNarrativeStyleId(styleId);
    try {
      await api.games.updateNarrativeStyle(Number(gameId), styleId);
    } catch (err) {
      console.error("[handleStyleChange]", err);
    }
  }, [gameId]);

  const handleRecoverGeneration = useCallback(() => {
    void recoverEventGeneration();
  }, [recoverEventGeneration]);

  const handleRetryGeneration = useCallback(() => {
    if (isDailyTimeline) {
      void (handleDailyStoryAction || handleRegenerate)();
      return;
    }
    void generateEvent();
  }, [generateEvent, handleDailyStoryAction, handleRegenerate, isDailyTimeline]);

  const handleRecoverChoice = useCallback(() => {
    void recoverChoiceGeneration();
  }, [recoverChoiceGeneration]);

  const handleGameplayLoadingAction =
    gameplayOperation === "choice"
      ? handleRecoverChoice
      : gameplayTransport === "failed"
        ? handleRetryGeneration
        : handleRecoverGeneration;

  useEffect(() => {
    if (hydrated && gameId && phase === "ending") {
      router.push("/ending");
    }
  }, [gameId, hydrated, phase, router]);

  const requestAssistantAction = useCallback((action: ChatBarAction) => {
    setAssistantCommand({ id: ++assistantCommandId.current, action });
  }, []);

  // The chat bar unmounts between chapters. Do not replay a consumed action on remount.
  const consumeAssistantCommand = useCallback((id: number) => {
    setAssistantCommand((current) => current?.id === id ? null : current);
  }, []);

  const closeAssistantAndSound = useCallback(() => {
    requestAssistantAction("close");
  }, [requestAssistantAction]);

  const rememberPanelOpener = useCallback(
    (targetRef: { current: HTMLElement | null }) => {
      const activeElement = document.activeElement;
      if (activeElement instanceof HTMLElement && activeElement !== document.body) {
        targetRef.current = activeElement;
      }
    },
    [],
  );

  const restorePanelOpener = useCallback(
    (targetRef: { current: HTMLElement | null }) => {
      const target = targetRef.current;
      targetRef.current = null;
      target?.focus();
    },
    [],
  );

  const handleOpenCollection = useCallback(() => {
    rememberPanelOpener(collectionReturnFocusRef);
    closeAssistantAndSound();
    setActiveSidePanel("collection");
    setShowCollection(true);
    setShowHistory(false);
    if (isViewingHistory) {
      handleBackToCurrent();
    }
  }, [closeAssistantAndSound, handleBackToCurrent, isViewingHistory, rememberPanelOpener, setShowHistory]);

  const handleOpenHistoryPanel = useCallback(() => {
    rememberPanelOpener(historyReturnFocusRef);
    closeAssistantAndSound();
    setActiveSidePanel("history");
    setShowCollection(false);
    handleOpenHistory();
  }, [closeAssistantAndSound, handleOpenHistory, rememberPanelOpener]);

  const handleCollectionOpenChange = useCallback((open: boolean) => {
    if (open) {
      rememberPanelOpener(collectionReturnFocusRef);
      closeAssistantAndSound();
      setActiveSidePanel("collection");
      setShowCollection(true);
      setShowHistory(false);
      return;
    }

    setShowCollection(false);
    setActiveSidePanel((current) => (current === "collection" ? null : current));
  }, [closeAssistantAndSound, rememberPanelOpener, setShowHistory]);

  const handleHistoryOpenChange = useCallback((open: boolean) => {
    if (open) {
      rememberPanelOpener(historyReturnFocusRef);
      closeAssistantAndSound();
      setActiveSidePanel("history");
      setShowCollection(false);
      setShowHistory(true);
      return;
    }

    setShowHistory(false);
    setActiveSidePanel((current) => (current === "history" ? null : current));
  }, [closeAssistantAndSound, rememberPanelOpener, setShowHistory]);

  const collectionPanelOpen =
    showCollection && (!showHistory || activeSidePanel === "collection");
  const historyPanelOpen =
    showHistory && (!showCollection || activeSidePanel === "history");

  const handleRewriteComplete = useCallback((newStory: string, replacement?: {
    event_id?: string;
    revision?: number;
    story_date?: string;
    options?: EventOption[];
    delivery_notice?: StoryDeliveryNotice | null;
  }) => {
    useSceneImageStore.getState().clearCurrentRoundImages();
    setStoryText(newStory);
    const currentEvent = useGameStore.getState().currentEvent;
    if (currentEvent) {
      // EventStore preserves its existing storyText when setting an event, so
      // update both stores before synchronizing the compatibility facade.
      useEventStore.setState({ storyText: newStory });
      const { delivery_notice: _oldNotice, ...currentWithoutNotice } = currentEvent;
      const {
        delivery_notice: replacementNotice,
        ...replacementWithoutNotice
      } = replacement || {};
      const replacementEvent: GameEvent = {
        ...currentWithoutNotice,
        ...replacementWithoutNotice,
        story: newStory,
        options: replacement?.options || currentEvent.options,
        ...(replacementNotice
          ? { delivery_notice: replacementNotice }
          : !replacement && _oldNotice
            ? { delivery_notice: _oldNotice }
            : {}),
      };
      useEventStore.setState({ currentEvent: replacementEvent });
      useGameStore.setState((state) => ({
        ...state,
        currentEvent: replacementEvent,
        storyText: newStory,
      }));
      if (replacement?.options?.length) setOptions(replacement.options);
    } else {
      const {
        delivery_notice: replacementNotice,
        ...replacementWithoutNotice
      } = replacement || {};
      const fallbackEvent: GameEvent = {
        story: newStory,
        options: replacement?.options || options,
        ...replacementWithoutNotice,
        ...(replacementNotice ? { delivery_notice: replacementNotice } : {}),
      };
      useEventStore.setState({ currentEvent: fallbackEvent, storyText: newStory });
      useGameStore.setState({ currentEvent: fallbackEvent, storyText: newStory });
    }
  }, [options, setOptions, setStoryText]);

  const handleOpenAssistantSurface = useCallback((action: ChatBarAction) => {
    setShowCollection(false);
    setActiveSidePanel(null);
    if (showHistory) setShowHistory(false);
    requestAssistantAction(action);
  }, [requestAssistantAction, setShowHistory, showHistory]);

  // P2-性能优化（前端 Step 1）：为 memo 化的 PlayReadingFrame 提供稳定回调引用，
  // 流式期间不再因内联箭头函数导致工具栏每 chunk 重渲染。
  const handleOpenChat = useCallback(
    () => handleOpenAssistantSurface("chat"),
    [handleOpenAssistantSurface],
  );
  const handleOpenRewrite = useCallback(
    () => handleOpenAssistantSurface("rewrite"),
    [handleOpenAssistantSurface],
  );
  const handleOpenSummary = useCallback(
    () => handleOpenAssistantSurface("summary"),
    [handleOpenAssistantSurface],
  );

  const handleOpenTools = useCallback(() => {
    closeAssistantAndSound();
    setShowCollection(false);
    setActiveSidePanel(null);
    if (showHistory) setShowHistory(false);
  }, [closeAssistantAndSound, setShowHistory, showHistory]);

  const handleCoordinatedRegenerate = useCallback(() => {
    closeAssistantAndSound();
    void (handleDailyStoryAction || handleRegenerate)();
  }, [closeAssistantAndSound, handleDailyStoryAction, handleRegenerate]);

  const handleHome = useCallback(() => {
    closeAssistantAndSound();
    router.push("/");
  }, [closeAssistantAndSound, router]);

  const handleShare = useCallback(() => {
    closeAssistantAndSound();
    router.push("/plaza/manage");
  }, [closeAssistantAndSound, router]);

  // Keep the memoized reading frame stable while the story stream updates.
  const toolsProps = useMemo(
    () => ({
      isStoryBusy: shouldRenderGameplayLoading || Boolean(dailyTransition.active),
      isViewingHistory,
      constraintLevel,
      narrativeStyleId,
      narrativeStyles: narrativeStyleOptions,
      narrativeStylesLoading: styleLoading,
      rewriteDisabled: storyRewriteDisabled,
      rewriteDisabledReason: storyRewriteDisabledReason,
      enableSceneImage,
      onOpenHistory: handleOpenHistoryPanel,
      onOpenCollection: handleOpenCollection,
      onOpenChat: handleOpenChat,
      onOpenRewrite: handleOpenRewrite,
      onOpenSummary: handleOpenSummary,
      onRegenerate: handleCoordinatedRegenerate,
      onHome: handleHome,
      onShare: handleShare,
      onConstraintLevelChange: setConstraintLevel,
      onNarrativeStyleChange: handleStyleChange,
      onSceneImageChange: setEnableSceneImage,
      onRequestNarrativeStyles: loadNarrativeStyles,
      onOpenTools: handleOpenTools,
      onToolsOpenChange: setToolsSurfaceOpen,
      isDailyTimeline,
    }),
    [
      shouldRenderGameplayLoading,
      dailyTransition.active,
      isViewingHistory,
      constraintLevel,
      narrativeStyleId,
      narrativeStyleOptions,
      styleLoading,
      storyRewriteDisabled,
      storyRewriteDisabledReason,
      enableSceneImage,
      handleOpenHistoryPanel,
      handleOpenCollection,
      handleOpenChat,
      handleOpenRewrite,
      handleOpenSummary,
      handleCoordinatedRegenerate,
      handleHome,
      handleShare,
      setConstraintLevel,
      handleStyleChange,
      setEnableSceneImage,
      loadNarrativeStyles,
      handleOpenTools,
      setToolsSurfaceOpen,
      isDailyTimeline,
    ],
  );

  // Don't render until hydrated
  if (!hydrated) {
    return (
      <div
        className="min-h-screen bg-[#0D0C0B]"
        data-testid="play-hydration-shell"
        aria-busy="true"
      >
        {isHydrationLoadingVisible ? (
          <NarrativeLoadingState context="hydrate" layout="screen" />
        ) : (
          <div className="play-startup flex min-h-dvh flex-col items-center justify-center gap-4 px-6 text-center">
            <p className="font-serif text-lg text-foreground">正在打开这一页</p>
            <a className="inline-flex min-h-11 items-center text-sm text-primary underline underline-offset-4" href="">
              加载太慢？重新打开
            </a>
          </div>
        )}
      </div>
    );
  }

  if (restoreFailed) {
    return (
      <main className="flex min-h-dvh flex-col items-center justify-center gap-5 bg-background px-6 text-center">
        <h1 role="alert" className="font-serif text-xl text-foreground">暂时无法读取故事进度</h1>
        <p className="text-sm text-muted-foreground">请检查网络连接，再试一次。</p>
        <div className="flex items-center gap-3">
          <Button variant="narrative" size="touch" onClick={retryRestore}>重新连接</Button>
          <Button variant="ghost" size="touch" onClick={() => router.replace("/")}>返回首页</Button>
        </div>
      </main>
    );
  }

  // Show loading if no gameId
  if (!gameId) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-background px-4">
        <div className="w-full max-w-sm space-y-5 text-center">
          <Loader2 className="mx-auto h-8 w-8 animate-spin text-primary" />
          <div className="space-y-2">
            <h1 className="text-lg font-semibold text-foreground">正在恢复当前进度</h1>
            <p className="text-sm text-muted-foreground">
              如果没有可恢复的游戏，页面会返回首页。你也可以手动返回。
            </p>
          </div>
          <div className="flex items-center justify-center gap-3">
            <Button
              variant="narrative"
              size="touch"
              onClick={() => router.replace("/")}
            >
              <Home className="mr-2 h-4 w-4" />
              返回首页
            </Button>
          </div>
        </div>
      </div>
    );
  }

  if (phase === "ending") {
    return (
      <NarrativeLoadingState
        context="ending"
        layout="screen"
        phase="loading_context"
      />
    );
  }

  const sceneMedia = isViewingHistory ? (
    currentHistoryRound ? (
      <HistorySceneImage
        compact={isDailyTimeline && phase === "options"}
        sceneImage={historySceneImage}
        isLoading={isLoadingHistoryImage}
        isGenerating={isGeneratingHistoryImage}
        isRegenerating={isRegeneratingHistoryImage}
        gameId={Number(gameId)}
        dayIndex={currentHistoryRound.day_index}
        week={currentHistoryRound.week}
        round={currentHistoryRound.round}
        storyText={historyDisplayText || ""}
        onGenerate={handleGenerateHistoryImage}
        onRegenerate={handleRegenerateHistoryImage}
      />
    ) : null
  ) : storyText ? (
    <>
      {sceneImageDisplayMode === "event" && eventSceneImage && (
        <RoundSceneImageDisplay
          compact={isDailyTimeline && phase === "options"}
          sceneImage={eventSceneImage}
          isLoading={isLoadingRoundSceneImage && phase === "options"}
          error={roundSceneError}
          retryable={!reviewFailure}
          announceError={announceSceneImageError}
          isRegenerating={isRegeneratingRoundScene}
          currentRound={currentRound}
          label="事件场景"
          onRefresh={() => fetchRoundSceneImage(currentRound, "event")}
          onRetryGeneration={() =>
            fetchRoundSceneImage(currentRound, "event", { retry: true })
          }
          onRegenerate={regenerateRoundSceneImage}
        />
      )}

      {sceneImageDisplayMode === "result" && resultSceneImage && (
        <RoundSceneImageDisplay
          compact={isDailyTimeline && phase === "options"}
          sceneImage={resultSceneImage}
          isLoading={isLoadingRoundSceneImage}
          error={roundSceneError}
          retryable={!reviewFailure}
          announceError={announceSceneImageError}
          isRegenerating={isRegeneratingRoundScene}
          currentRound={resultSceneRound}
          label="结果场景"
          onRefresh={() => fetchRoundSceneImage(resultSceneRound, "result")}
          onRetryGeneration={() =>
            fetchRoundSceneImage(resultSceneRound, "result", { retry: true })
          }
          onRegenerate={regenerateRoundSceneImage}
        />
      )}

      {sceneImageDisplayMode === "result-loading" && (
        <RoundSceneImageDisplay
          compact={isDailyTimeline && phase === "options"}
          sceneImage={null}
          isLoading={isLoadingRoundSceneImage}
          error={roundSceneError}
          retryable={!reviewFailure}
          announceError={announceSceneImageError}
          isRegenerating={isRegeneratingRoundScene}
          currentRound={resultSceneRound}
          label="结果场景"
          onRefresh={() => fetchRoundSceneImage(resultSceneRound, "result")}
          onRetryGeneration={() =>
            fetchRoundSceneImage(resultSceneRound, "result", { retry: true })
          }
          onRegenerate={regenerateRoundSceneImage}
        />
      )}

      {sceneImageDisplayMode === "event-fallback" && eventSceneImage && (
        <RoundSceneImageDisplay
          compact={isDailyTimeline && phase === "options"}
          sceneImage={eventSceneImage}
          isLoading={isLoadingRoundSceneImage}
          error={roundSceneError}
          retryable={!reviewFailure}
          announceError={announceSceneImageError}
          isRegenerating={isRegeneratingRoundScene}
          currentRound={resultSceneRound}
          label="事件场景"
          onRefresh={() => fetchRoundSceneImage(resultSceneRound, "event")}
          onRetryGeneration={() =>
            fetchRoundSceneImage(resultSceneRound, "event", { retry: true })
          }
          onRegenerate={regenerateRoundSceneImage}
        />
      )}

      {sceneImageDisplayMode === "current" && currentRoundSceneImage && (
        <RoundSceneImageDisplay
          compact={isDailyTimeline && phase === "options"}
          sceneImage={currentRoundSceneImage}
          isLoading={isLoadingRoundSceneImage}
          error={roundSceneError}
          retryable={!reviewFailure}
          announceError={announceSceneImageError}
          isRegenerating={isRegeneratingRoundScene}
          currentRound={currentRound}
          onRefresh={() =>
            fetchRoundSceneImage(
              currentRound,
              phase === "options"
                ? "event"
                : phase === "result" || phase === "summary"
                  ? "result"
                  : undefined,
            )
          }
          onRetryGeneration={() =>
            fetchRoundSceneImage(
              currentRound,
              phase === "options"
                ? "event"
                : phase === "result" || phase === "summary"
                  ? "result"
                  : undefined,
              { retry: true },
            )
          }
          onRegenerate={regenerateRoundSceneImage}
        />
      )}

      {sceneImageDisplayMode === "none" &&
        (roundSceneError || isLoadingRoundSceneImage) && (
          <RoundSceneImageDisplay
            compact={isDailyTimeline && phase === "options"}
            sceneImage={null}
            isLoading={isLoadingRoundSceneImage}
            error={roundSceneError}
            retryable={!reviewFailure}
            announceError={announceSceneImageError}
            isRegenerating={isRegeneratingRoundScene}
            currentRound={
              phase === "options" ? currentRound : resultSceneRound
            }
            label={phase === "options" ? "事件场景" : "结果场景"}
            onRefresh={() =>
              fetchRoundSceneImage(
                phase === "options" ? currentRound : resultSceneRound,
                phase === "options" ? "event" : "result",
              )
            }
            onRetryGeneration={() =>
              fetchRoundSceneImage(
                phase === "options" ? currentRound : resultSceneRound,
                phase === "options" ? "event" : "result",
                { retry: true },
              )
            }
            onRegenerate={regenerateRoundSceneImage}
          />
        )}
    </>
  ) : null;

  return (
    <>
      {/* ★ URL 参数同步 - 必须在 Suspense 中 */}
      <Suspense fallback={null}>
        <GameIdSync />
      </Suspense>
      <PlayReadingFrame
        contentRef={storyContainerRef}
        playerState={playerState}
        progress={progress}
        isViewingHistory={isViewingHistory}
        hideProgress={Boolean(dailyTransition.active)}
        toolsProps={toolsProps}
      >
        {regenerationFailure && !dailyTransition.active && !isViewingHistory && (
          <section
            role="alert"
            className="mb-6 rounded-2xl border border-amber-300/50 bg-amber-50/80 p-4 text-sm text-amber-950 shadow-sm dark:border-amber-700/50 dark:bg-amber-950/30 dark:text-amber-100"
          >
            <div className="flex items-start gap-2">
              <XCircle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <div className="min-w-0 flex-1">
                <p className="font-medium">
                  {generationFailureSummary(regenerationFailure)}
                </p>
                <p className="mt-1 text-xs opacity-80">
                  失败稿没有保存，也没有改动人物关系；你仍可阅读旧故事。
                </p>
                <div className="mt-3">
                  <GenerationFailureDetails failure={regenerationFailure} />
                </div>
                {regenerationFailure.retryable !== false && (
                  <Button
                    type="button"
                    variant="quiet"
                    size="sm"
                    className="mt-3"
                    onClick={handleCoordinatedRegenerate}
                  >
                    再次生成
                  </Button>
                )}
              </div>
            </div>
          </section>
        )}
        {showStoryConflict ? (
          <section role="alert" className="space-y-4 py-6">
            <p>
              {missingChoiceSource ? "暂时无法确认当前章节的选项" : "当前正文和已保存的章节不一致"}
              ，已暂停选择。重新读取不会生成新故事。
            </p>
            <Button variant="outline" onClick={() => void generateEvent({ restoreOnly: true })}>
              读取已保存的章节
            </Button>
            <Link href="/saves" prefetch={false} className="inline-flex min-h-11 items-center px-4 text-sm underline underline-offset-4">
              查看存档
            </Link>
            <p className="whitespace-pre-wrap leading-8">{storyText}</p>
          </section>
        ) : (
        <>
        {transition && (
          <DailyTransitionLayer
            choiceText={transition.choiceText}
            transitionText={transition.transitionText}
            nextDate={transition.nextDate}
            generation={
              dailyGenerationCommand || INITIAL_DAILY_GENERATION_COMMAND
            }
            onRetry={handleRetryGeneration}
          />
        )}
        {isViewingHistory && currentHistoryRound && displayText.trim() && Number.isFinite(Number(gameId)) ? (
          <StoryListeningExperience
            audioSession={storyAudio}
            key={`history-${currentHistoryRound.day_index ?? `${currentHistoryRound.week}-${currentHistoryRound.round}`}`}
            context={historyReadingContext(Number(gameId), currentHistoryRound, displayText)}
            storyText={displayText}
            options={[]}
            onSelectChoice={() => undefined}
            media={sceneMedia}
            historyNavigation={{
              nextChapter: nextHistoryChapter,
              currentIndex: Math.max(0, (historyChapterNumber ?? 1) - 1),
              total: Math.max(1, historyChapterCount),
              storyDate:
                currentHistoryRound.story_date
                ?? currentHistoryRound.date_info?.date_string
                ?? null,
              onPrevious: handlePreviousHistoryRound,
              onNext: handleNextHistoryRound,
              onBackToCurrent: handleBackToCurrent,
            }}
            onChapterComplete={
              hasNextHistoryRound ? handleNextHistoryRound : undefined
            }
          />
        ) : isDailyTimeline && !isViewingHistory && dailyText.trim() && Number.isFinite(Number(gameId)) ? (
          <StoryListeningExperience
            audioSession={storyAudio}
            key={dailyKey}
            sleepMode={sleepMode}
            deferPlayback={Boolean(transition)}
            provisional={!confirmed}
            context={{
              source_type: "current_story",
              game_id: Number(gameId),
              week: progress?.week ?? playerState?.timeline?.week_number ?? null,
              round_number: currentRound ?? null,
              stage: "event",
              attempt_id: `${playerState?.timeline?.current_date}-${playerState?.timeline?.day_index}`,
              day_index: playerState?.timeline?.day_index ?? 0,
              story_date: playerState?.timeline?.current_date ?? null,
              text_hash: "pending-client-hash",
              text: dailyText,
            }}
            storyText={dailyText}
            options={options}
            onSelectChoice={handleChoice}
            media={sceneMedia}
          />
        ) : transition ? null : (
        <PlayPhaseContent
          phase={phase}
          isViewingHistory={isViewingHistory}
          displayText={displayText}
          historyPosition={
            currentHistoryRound
              ? {
                  week: currentHistoryRound.week,
                  round: currentHistoryRound.round,
                }
              : null
          }
          onBackToCurrent={handleBackToCurrent}
          loading={{
            visible: shouldRenderGameplayLoading,
            phase: processingMessage,
            operation: gameplayOperation,
            delayed: isGameplayDelayed,
            transport: gameplayTransport,
            onAction: handleGameplayLoadingAction,
          }}
          media={sceneMedia}
          roundSummary={roundSummary}
          options={options}
          choiceSourceKey={JSON.stringify([
            gameId, currentEvent?.save_branch, currentEvent?.event_id, currentEvent?.revision,
          ])}
          onSelectChoice={handleChoice}
          onCustomChoice={isDailyTimeline ? undefined : handleCustomChoice}
          isDailyTimeline={isDailyTimeline}
          result={{
            currentRound: (roundInfo?.current_round as number) || 0,
            roundsPerWeek: (roundInfo?.rounds_per_week as number) || 3,
            isPrefetching,
            onContinue: handleContinueToNextRound,
          }}
          weeklySummary={{
            text: summaryText,
            onContinue: handleContinueAfterSummary,
          }}
          inlineError={{
            visible:
              hasInlineStoryError &&
              !pageFeedbackType &&
              !hasCompetingSurfaceOpen,
            onRetry: handleRetryGeneration,
          }}
        />
        )}

        {!transition && isDailyTimeline && !isViewingHistory && Number(gameId) > 0 && (
          <StoryVideoPanel
            key={gameId}
            gameId={Number(gameId)}
            eventId={phase === "options" ? currentEvent?.event_id : undefined}
            revision={currentEvent?.revision ?? 1}
          />
        )}

        {!transition && currentEvent?.delivery_notice && phase === "options" && !isViewingHistory && (
          <aside
            aria-live="polite"
            className="mt-5 border-t border-[var(--border-default)] pt-3 text-xs leading-5 text-[var(--text-secondary)]"
          >
            <p className="font-medium text-[var(--text-primary)]">
              {currentEvent.delivery_notice.summary}
            </p>
            <p>{currentEvent.delivery_notice.reason}</p>
            {currentEvent.delivery_notice.retryable && (
              <Button
                type="button"
                variant="quiet"
                size="sm"
                className="mt-1 h-auto min-h-0 px-0 py-1 text-xs"
                onClick={handleCoordinatedRegenerate}
              >
                重新生成
              </Button>
            )}
          </aside>
        )}
        </>
        )}

      </PlayReadingFrame>

      {/* Chat bar */}
      {!dailyTransition.active && <ChatBar
        gameId={gameId}
        onRegenerate={handleCoordinatedRegenerate}
        storyText={storyText}
        onRewriteComplete={handleRewriteComplete}
        isStoryBusy={
          shouldRenderGameplayLoading || collectionPanelOpen || historyPanelOpen
        }
        isViewingHistory={isViewingHistory}
        showLauncher={false}
        command={assistantCommand}
        onCommandHandled={consumeAssistantCommand}
        onSurfaceOpenChange={setAssistantSurfaceOpen}
        isDailyTimeline={isDailyTimeline}
        className="play-chat-surface"
      />}

      {/* ★ 历史回顾抽屉 */}
      <RoundHistoryDrawer
        open={historyPanelOpen}
        onOpenChange={handleHistoryOpenChange}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          restorePanelOpener(historyReturnFocusRef);
        }}
        roundHistory={roundHistory}
        historyStatus={historyStatus}
        selectedIndex={historyRoundIndex}
        onSelect={(index) => {
          storyAudio.prepare();
          void handleSelectHistoryRound(index);
        }}
        onBackToCurrent={() => {
          storyAudio.prepare();
          handleBackToCurrent();
          handleHistoryOpenChange(false);
        }}
        isViewingHistory={isViewingHistory}
      />

      {/* ★ 收集面板 */}
      <Sheet modal open={collectionPanelOpen} onOpenChange={handleCollectionOpenChange}>
        <SheetContent
          side="right"
          showCloseButton={false}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            restorePanelOpener(collectionReturnFocusRef);
          }}
          className="z-[70] w-full max-w-[min(100vw,34rem)] p-0 sm:w-[34rem]"
          overlayClassName="bg-transparent"
        >
          <SheetTitle className="sr-only">收集</SheetTitle>
          <SheetClose asChild>
            <Button
              type="button"
              variant="quiet"
              size="icon-touch"
              className="absolute right-3 top-3 z-10"
              aria-label="关闭收集"
            >
              <X className="h-4 w-4" />
            </Button>
          </SheetClose>
          <CollectionPanel gameId={gameId || 0} />
        </SheetContent>
      </Sheet>

      {/* A single page-level feedback owner prevents fixed notices from overlapping. */}
      {pageFeedbackType && pageFeedbackMessage && (
        <div className="play-feedback fixed left-1/2 z-[80] w-[min(28rem,calc(100vw-2rem))] -translate-x-1/2">
          <FeedbackNotice
            tone={
              pageFeedbackType === "success"
                ? "success"
                : pageFeedbackType === "loading"
                  ? "info"
                  : "danger"
            }
          >
            <span className="flex items-center gap-2">
              {pageFeedbackType === "success" ? (
                <><CheckCircle2 className="h-4 w-4" /> {pageFeedbackMessage}</>
              ) : pageFeedbackType === "loading" ? (
                <><Loader2 className="h-4 w-4 animate-spin" /> {pageFeedbackMessage}</>
              ) : (
                <><XCircle className="h-4 w-4" /> {pageFeedbackMessage}</>
              )}
            </span>
          </FeedbackNotice>
        </div>
      )}
    </>
  );
}
