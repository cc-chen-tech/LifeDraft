"use client";

import { useImageStore } from "@/stores/useImageStore";
import { useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { useSceneImageStore } from "@/stores/useSceneImageStore";
import { useGameStore } from "@/stores/useGameStore";
import { useEventStore } from "@/stores/useEventStore";
import { prepareGameSnapshot, savedChapterLength, useSessionStore } from "@/stores/useSessionStore";
import { useHydration } from "@/hooks/useHydration";
import { games } from "@/lib/api";
import type { EventOption } from "@/lib/types";
import {
  resolveRecoveredGenerationFailure,
  resolveRecoveredView,
} from "@/lib/sessionRecovery";

// Import sub-hooks
import { usePhaseManager, Phase, ConnectionStatus } from "./game/usePhaseManager";
import { useEventGenerator } from "./game/useEventGenerator";
import { useChoiceHandler } from "./game/useChoiceHandler";
import { useGameState } from "./game/useGameState";
import { useHistoryViewer } from "./game/useHistoryViewer";
import type { NarrativeLoadingOperation } from "@/components/narrative-loading/NarrativeLoadingState";
import {
  INITIAL_DAILY_GENERATION_COMMAND,
  type DailyGenerationCommandState,
} from "./game/dailyGenerationCommand";

// Re-export types for backwards compatibility
export type { Phase, ConnectionStatus };

const RESTORE_TIMEOUT_MS = 15_000;

function isNotFoundError(err: unknown): boolean {
  const error = err as { status?: number; message?: string } | null;
  const message = String(error?.message || "");
  return error?.status === 404 || message.includes("404") || message.toLowerCase().includes("not found");
}

/**
 * Custom hook that manages all game logic for the play page.
 * Composes multiple sub-hooks for better maintainability.
 * External API remains unchanged for backwards compatibility.
 */
export function usePlayGame() {
  const sceneReferenceId = useImageStore(s => s.selectedImageId);
  const router = useRouter();
  const {
    gameId,
    playerState,
    progress,
    roundInfo,
    storyText,
    currentEvent,
    isGameOver,
    appendStoryText,
    setStoryText,
    setCurrentEvent,
    setGameOver,
    syncPlayerState,
    // ★ 场景插画
    roundSceneImages,
    currentRoundSceneImage,
    eventSceneImage,  // ★ 事件插画
    resultSceneImage,  // ★ 结果插画
    isLoadingRoundSceneImage,
    roundSceneError,
    isRegeneratingRoundScene,
    roundSceneRegenerateError,
    fetchRoundSceneImage,
    fetchAllRoundSceneImages,
    regenerateRoundSceneImage,
    setEventSceneImage,  // ★ 设置事件插画
    setResultSceneImage,  // ★ 设置结果插画
    // ★ 历史场景插画
    historySceneImage,
    isLoadingHistoryImage,
    isGeneratingHistoryImage,
    isRegeneratingHistoryImage,
    fetchHistorySceneImage,
    generateHistorySceneImage,
    regenerateHistorySceneImage,
    setHistorySceneImage,
  } = useGameStore();

  const hydrated = useHydration();

  const [transientOptions, setOptions] = useState<EventOption[]>([]);
  const [isPrefetching, setIsPrefetching] = useState(false);
  const [loadingOperation, setLoadingOperation] = useState<NarrativeLoadingOperation>("event");
  const [loadingIdentity, setLoadingIdentity] = useState(0);
  const [dailyGenerationCommand, setDailyGenerationCommand] =
    useState<DailyGenerationCommandState>(INITIAL_DAILY_GENERATION_COMMAND);

  // Story container ref for scrolling
  const storyContainerRef = useRef<HTMLDivElement>(null);
  
  // Refs defined once and passed to sub-hooks
  const abortRef = useRef<AbortController | null>(null);
  const runTokenRef = useRef(0);
  const generatingRef = useRef(false);
  const isRetryingRef = useRef(false);
  const pollingRef = useRef(false);
  const prefetchAbortRef = useRef<AbortController | null>(null);
  const prefetchResultRef = useRef<{
    story: string;
    options: EventOption[];
    event: { story: string; options: EventOption[] } | null;
  } | null>(null);
  const prefetchingRef = useRef(false);
  const generateEventRef = useRef<(
    options?: { resume?: boolean; userInitiated?: boolean }
  ) => Promise<void>>(async () => {});
  const dailyGenerationFlightRef = useRef<Promise<void> | null>(null);

  // ===== Phase Manager =====
  const {
    phase,
    setPhase,
    phaseRef,
    connectionStatus,
    setConnectionStatus,
    reconnectAttempt,
    setReconnectAttempt,
    transport,
    setTransport,
    setProcessing,
  } = usePhaseManager();

  // ===== Game State (called early to get setters) =====
  const {
    isSaving,
    saveToast,
    regenerateToast,
    regenerationFailure,
    summaryText,
    roundSummary,
    endingData,
    setSummaryText,
    setRoundSummary,
    setRegenerationFailure,
    handleSave,
    handleContinueAfterSummary,
    handleContinueToNextRound,
    handleRegenerate,
    handleDailyStoryAction,
  } = useGameState({
    gameId,
    isGameOver,
    setPhase,
    setStoryText,
    appendStoryText,
    setCurrentEvent,
    setOptions,
    setProcessing,
    generatingRef,
    prefetchAbortRef,
    prefetchResultRef,
    prefetchingRef,
    setIsPrefetching,
    generateEventRef,
    syncPlayerState,
    dailyGenerationFlightRef,
    setDailyGenerationCommand,
  });

  useEffect(() => {
    if (phase !== "options" && phase !== "generating" && phase !== "error") {
      setRegenerationFailure(null);
    }
  }, [phase, setRegenerationFailure]);

  useEffect(() => {
    const persistedFailure = resolveRecoveredGenerationFailure(playerState);
    if (persistedFailure) setRegenerationFailure(persistedFailure);
  }, [playerState, setRegenerationFailure]);

  // ===== Event Generator =====
  const {
    generateEvent,
    recoverEventGeneration,
  } = useEventGenerator({
    gameId,
    phaseRef,
    setPhase,
    setConnectionStatus,
    setReconnectAttempt,
    setTransport,
    setLoadingOperation,
    setLoadingIdentity,
    setProcessing,
    setOptions,
    setStoryText,
    appendStoryText,
    setCurrentEvent,
    setGameOver,
    setRoundSummary,
    setRegenerationFailure,
    setIsPrefetching,
    runTokenRef,
    abortRef,
    generatingRef,
    isRetryingRef,
    setDailyGenerationCommand,
    pollingRef,
    prefetchAbortRef,
    prefetchResultRef,
    prefetchingRef,
  });
  
  // Keep the late-bound callback current without mutating refs during render.
  useEffect(() => {
    generateEventRef.current = generateEvent;
  }, [generateEvent]);

  useEffect(() => {
    // Drop the previous day's success while the settled save is being read.
    const startTransition = () => setDailyGenerationCommand({
      ...INITIAL_DAILY_GENERATION_COMMAND,
      mode: "generate_missing",
      status: "starting",
    });
    const generateNextDay = () => {
      generatingRef.current = false;
      phaseRef.current = "loading";
      void generateEvent();
    };
    window.addEventListener("story2:daily-settlement", startTransition);
    window.addEventListener("story2:generate-next-day", generateNextDay);
    return () => {
      window.removeEventListener("story2:daily-settlement", startTransition);
      window.removeEventListener("story2:generate-next-day", generateNextDay);
    };
  }, [generateEvent, phaseRef]);

  // ===== Choice Handler =====
  const {
    handleChoice,
    handleCustomChoice,
    recoverChoiceGeneration,
  } = useChoiceHandler({
    gameId,
    visibleEvent: currentEvent,
    onStoryConflict: () => {
      const message = "章节版本已变化，请读取已保存的章节。";
      setDailyGenerationCommand({
        ...INITIAL_DAILY_GENERATION_COMMAND,
        status: "failed",
        failure: { code: "STORY_VERSION_CONFLICT", summary: message, message, retryable: true },
      });
    },
    runTokenRef,
    abortRef,
    generatingRef,
    setPhase,
    setConnectionStatus,
    setReconnectAttempt,
    setTransport,
    setLoadingOperation,
    setLoadingIdentity,
    setProcessing,
    appendStoryText,
    setCurrentEvent,
    setGameOver,
    setSummaryText,
    setRoundSummary,
    setOptions,
    setStoryText,
  });

  // ===== History Viewer =====
  const {
    showHistory,
    setShowHistory,
    roundHistory,
    historyStatus,
    historyRoundIndex,
    isViewingHistory,
    historyDisplayText,
    displayText,  // ★ 实际显示的文本（历史模式下显示历史，否则显示当前）
    // ★ 历史场景图片
    currentHistoryRound,
    historyChapterNumber,
    historyChapterCount,
    hasPreviousHistoryRound,
    hasNextHistoryRound,
    handleOpenHistory,
    handleSelectHistoryRound,
    handlePreviousHistoryRound,
    handleNextHistoryRound,
    handleBackToCurrent,
    handleGenerateHistoryImage,
    handleRegenerateHistoryImage,
  } = useHistoryViewer({
    playerState,
    storyText,
    currentEvent,
    phaseRef,
    setPhase,
    setOptions,
    generatingRef,
    gameId,
    fetchHistorySceneImage,
    generateHistorySceneImage,
    regenerateHistorySceneImage,
    setHistorySceneImage,
  });

  // ===== Session Recovery (remains in main hook) =====
  const [failedRestore, setFailedRestore] = useState<{ gameId: number | null } | null>(null);
  const restoreFailed = failedRestore !== null && failedRestore.gameId === gameId;
  const restoredActiveId = useRef<number | null>(null);
  const redirectCheckedRef = useRef(false);
  const activeRecoveryEpochRef = useRef(0);

  // GameIdSync handles subsequent navigations, but is only mounted inside the
  // game. Resolve an explicit deep link before either startup request can run.
  useEffect(() => {
    if (!hydrated) return;
    const target = Number(new URLSearchParams(window.location.search).get("gameId"));
    const session = useGameStore.getState();
    if (Number.isSafeInteger(target) && target > 0 && target !== session.gameId) {
      session.setGameId(target);
    }
  }, [hydrated]);

  useEffect(() => {
    if (!hydrated || restoreFailed || useGameStore.getState().gameId !== gameId) return;

    const recoveryEpoch = activeRecoveryEpochRef.current + 1;
    activeRecoveryEpochRef.current = recoveryEpoch;
    const recoveryController = new AbortController();
    const recoveryStartGameId = gameId;
    const isCurrentRecovery = () =>
      !recoveryController.signal.aborted &&
      activeRecoveryEpochRef.current === recoveryEpoch &&
      useGameStore.getState().gameId === recoveryStartGameId;

    let deadline: ReturnType<typeof setTimeout> | undefined;
    const attemptRecovery = async () => {
      if (!gameId) {
        if (redirectCheckedRef.current) {
          console.warn("[play] No gameId after a checked session, skipping active recovery");
          return;
        }
        console.warn("[play] No gameId in localStorage, attempting server-side recovery...");

        try {
          deadline = setTimeout(() => {
            if (!isCurrentRecovery()) return;
            recoveryController.abort();
            setFailedRestore({ gameId: null });
          }, RESTORE_TIMEOUT_MS);
          const state = await games.getActive(recoveryController.signal);
          if (!isCurrentRecovery()) return;
          if (state && state.game_id) {
            console.log("[play] ✅ Recovered active game from server:", state.game_id);

            const { playerState, event, storyText } = prepareGameSnapshot(state);
            // Consume this complete snapshot once, only for the game we just restored.
            restoredActiveId.current = state.game_id;
            useSessionStore.setState({
              gameId: state.game_id,
              playerState,
              progress: state.progress,
              roundInfo: state.round_info,
              constraintLevel: state.constraint_level || "expert",
              dailyChapterLength: savedChapterLength(state.daily_chapter_length),
            });
            useEventStore.setState({
              currentEvent: event
                ? {
                    ...event,
                    story: event.story || storyText,
                  }
                : null,
              storyText,
            });

            console.log("[play] State restored, will continue game");
            return;
          }
        } catch (err) {
          if (!isCurrentRecovery()) return;
          const error = err as { status?: number };
          if (error.status === 404) {
            console.log("[play] No active game on server, redirecting to home");
          } else if (error.status === 401) {
            // The API client already handles expired sessions.
            return;
          } else if (!error.status || error.status >= 500 || error.status === 429) {
            setFailedRestore({ gameId: null });
            return;
          }
        } finally {
          clearTimeout(deadline);
        }

        if (isCurrentRecovery()) router.replace("/");
      } else {
        console.log("[play] gameId exists:", gameId);
        redirectCheckedRef.current = true;
      }
    };

    void attemptRecovery();
    return () => {
      clearTimeout(deadline);
      recoveryController.abort();
      if (activeRecoveryEpochRef.current === recoveryEpoch) {
        activeRecoveryEpochRef.current += 1;
      }
    };
  }, [hydrated, gameId, router, restoreFailed]);

  // ===== Initial Load =====
  const lastInitializedGameIdRef = useRef<number | null>(null);
  const initializationEpochRef = useRef(0);

  useEffect(() => {
    if (!hydrated || restoreFailed || useGameStore.getState().gameId !== gameId) return;

    if (gameId === lastInitializedGameIdRef.current) {
      return;
    }

    if (!gameId) {
      console.warn("[play] No gameId, cannot initialize");
      return;
    }

    const currentPhase = phaseRef.current;
    if (currentPhase !== "loading" && currentPhase !== "error") {
      return;
    }

    lastInitializedGameIdRef.current = gameId;
    const initializationEpoch = initializationEpochRef.current + 1;
    initializationEpochRef.current = initializationEpoch;
    const initialRunToken = runTokenRef.current;
    const initializedGameId = gameId;
    abortRef.current?.abort();
    const initializationController = new AbortController();
    abortRef.current = initializationController;
    const isCurrentInitialization = () =>
      !initializationController.signal.aborted &&
      abortRef.current === initializationController &&
      initializationEpochRef.current === initializationEpoch &&
      runTokenRef.current === initialRunToken &&
      useGameStore.getState().gameId === initializedGameId;

    let deadline: ReturnType<typeof setTimeout> | undefined;
    const doInit = async () => {
      try {
        const alreadyRestored = restoredActiveId.current === initializedGameId;
        restoredActiveId.current = null;
        if (!alreadyRestored) {
          // Only bound the initial read. A story stream can legitimately take longer.
          deadline = setTimeout(() => {
            if (!isCurrentInitialization()) return;
            initializationController.abort();
            setFailedRestore({ gameId: initializedGameId });
          }, RESTORE_TIMEOUT_MS);
          await useGameStore.getState().syncState({
            gameId: initializedGameId,
            signal: initializationController.signal,
          });
          clearTimeout(deadline);
        }
        if (!isCurrentInitialization()) return;
        const state = useGameStore.getState();
        const recoveredView = resolveRecoveredView({
          eventStory: state.currentEvent?.story,
          eventOptions: state.currentEvent?.options,
          playerState: state.playerState,
          progress: state.progress,
          roundInfo: state.roundInfo,
        });

        if (recoveredView.phase === "options" && state.currentEvent?.options?.length) {
          // 有选项，直接展示
          setOptions(state.currentEvent.options);
          if (!state.storyText && state.currentEvent.story) {
            setStoryText(state.currentEvent.story);
          }
          setPhase("options");
        } else if (
          recoveredView.phase === "result" ||
          recoveredView.phase === "summary" ||
          recoveredView.phase === "ending"
        ) {
          setStoryText(recoveredView.story);
          setRoundSummary(recoveredView.roundSummary || null);
          setSummaryText(recoveredView.summaryText);
          setOptions([]);
          setPhase(recoveredView.phase);
        } else if (recoveredView.phase === "generating") {
          if (recoveredView.story) {
            setStoryText(recoveredView.story);
          }
          phaseRef.current = "generating";
          setPhase("generating");
          if (!isCurrentInitialization()) return;
          await generateEvent({ resume: true });
        } else if (recoveredView.phase === "failed") {
          if (state.playerState?.timeline?.version === 2) {
            const failure = resolveRecoveredGenerationFailure(state.playerState);
            setDailyGenerationCommand({
              ...INITIAL_DAILY_GENERATION_COMMAND,
              status: "failed",
              mode: "generate_missing",
              operationId: failure?.operation_id ?? null,
              attempt: failure?.attempts_used ?? null,
              failure,
            });
          }
          if (recoveredView.story) {
            setStoryText(recoveredView.story);
          }
          setOptions([]);
          setProcessing(false);
          setTransport("failed");
          setPhase("error");
        } else {
          if (!isCurrentInitialization()) return;
          await generateEvent();
        }
      } catch (err) {
        clearTimeout(deadline);
        if (!isCurrentInitialization()) return;
        if (isNotFoundError(err)) {
          console.warn("[play] Stored game no longer exists, clearing session; retry recovery remains available");
          useGameStore.getState().resetGame();
          setFailedRestore({ gameId: null });
          setProcessing(false);
          setTransport("failed");
          setPhase("error");
          return;
        }
        console.error("[play] Failed to restore game:", err);
        setFailedRestore({ gameId: initializedGameId });
      }
    };

    void doInit();
    return () => {
      clearTimeout(deadline);
      if (abortRef.current === initializationController) {
        initializationController.abort();
        abortRef.current = null;
      }
      if (initializationEpochRef.current === initializationEpoch) {
        lastInitializedGameIdRef.current = null;
        initializationEpochRef.current += 1;
      }
    };
  }, [
    hydrated,
    restoreFailed,
    gameId,
    generateEvent,
    setStoryText,
    setPhase,
    phaseRef,
    runTokenRef,
    setProcessing,
    setRoundSummary,
    setSummaryText,
    setTransport,
  ]);

  // ===== Round Scene Images =====
  const currentRound = (roundInfo?.current_round as number) ?? 0;
  
  // Release the pending scene even when the reader leaves during generation.
  useEffect(() => () => {
    useSceneImageStore.getState().cancelSceneRead();
  }, [gameId, currentRound, phase]);

  // 当轮次变化时，获取当前轮次的场景插画
  // ★ 根据 phase 决定获取哪个 stage 的插画
  useEffect(() => {
    const canFetchScene = phase === 'options' || phase === 'result' || phase === 'summary';
    const hasRenderableStory = Boolean(storyText || currentEvent?.story);
    if (gameId && currentRound >= 0 && canFetchScene && hasRenderableStory) {
      const stage = phase === 'options' ? 'event' : 'result';
      const sceneRound = phase === 'result' || phase === 'summary' ? Math.max(0, currentRound - 1) : currentRound;
      fetchRoundSceneImage(sceneRound, stage);
    }
  }, [gameId, currentRound, phase, storyText, currentEvent, sceneReferenceId, fetchRoundSceneImage]);

  // 初始加载所有场景插画
  useEffect(() => {
    if (gameId) {
      fetchAllRoundSceneImages();
    }
  }, [gameId, fetchAllRoundSceneImages]);
  
  // ★ 场景插画自动生成已由后端 GET 端点处理
  // 当调用 fetchRoundSceneImage 时，如果图片不存在，后端会自动触发生成并返回 202
  // 从生成通知和定时查询获取最终图片

  // ===== Grouped Return Objects =====
  // M-04: Organized return values into logical groups
  const session = {
    gameId,
    playerState,
    progress,
    roundInfo,
    currentEvent,
    isGameOver,
    currentRound,
  };

  // A session refresh can replace the event without going through setOptions.
  // Render the exact list whose indices the choice handler will submit.
  const options = phase === "options" && !isViewingHistory
    ? currentEvent?.options ?? []
    : transientOptions;

  const events = {
    phase,
    storyText,
    options,
    displayText,
    summaryText,
    roundSummary,
    endingData,
    isPrefetching,
  };

  const ui = {
    showHistory,
    isViewingHistory,
    saveToast,
    regenerateToast,
    regenerationFailure,
    dailyGenerationCommand,
    isSaving,
    connectionStatus,
    reconnectAttempt,
    transport,
    loadingOperation,
    loadingIdentity,
  };

  const actions = {
    // Phase & Options
    setPhase,
    setOptions,
    setStoryText,
    setShowHistory,
    // Game flow
    handleChoice,
    handleCustomChoice,
    handleContinueAfterSummary,
    handleContinueToNextRound,
    handleSave,
    handleRegenerate,
    handleDailyStoryAction,
    generateEvent,
    recoverEventGeneration,
    recoverChoiceGeneration,
  };

  const history = {
    roundHistory,
    historyStatus,
    historyRoundIndex,
    historyDisplayText,
    currentHistoryRound,
    historyChapterNumber,
    historyChapterCount,
    hasPreviousHistoryRound,
    hasNextHistoryRound,
    handleOpenHistory,
    handleSelectHistoryRound,
    handlePreviousHistoryRound,
    handleNextHistoryRound,
    handleBackToCurrent,
    handleGenerateHistoryImage,
    handleRegenerateHistoryImage,
  };

  const sceneImages = {
    roundSceneImages,
    currentRoundSceneImage,
    eventSceneImage,
    resultSceneImage,
    historySceneImage,
    isLoadingRoundSceneImage,
    roundSceneError,
    isLoadingHistoryImage,
    isGeneratingHistoryImage,
    isRegeneratingRoundScene,
    isRegeneratingHistoryImage,
    roundSceneRegenerateError,
    fetchRoundSceneImage,
    fetchAllRoundSceneImages,
    regenerateRoundSceneImage,
    setEventSceneImage,
    setResultSceneImage,
  };

  const refs = {
    storyContainerRef,
  };

  const utils = { hydrated, router };

  // Return both grouped and flat APIs for flexibility
  // Flat API maintained for backwards compatibility
  return {
    // ===== Grouped API (M-04) =====
    session,
    events,
    ui,
    actions,
    history,
    sceneImages,
    refs,
    utils,

    // ===== Flat API (backwards compatibility) =====
    // State
    phase,
    options,
    summaryText,
    roundSummary,
    isSaving,
    saveToast,
    regenerateToast,
    regenerationFailure,
    dailyGenerationCommand,
    endingData,
    connectionStatus,
    reconnectAttempt,
    transport,
    loadingOperation,
    loadingIdentity,
    isPrefetching,

    // Store values
    gameId,
    playerState,
    progress,
    roundInfo,
    storyText,
    currentEvent,
    isGameOver,

    // Refs
    storyContainerRef,

    // Actions
    setPhase,
    setOptions,
    setStoryText,

    // Handlers
    handleChoice,
    handleCustomChoice,
    handleContinueAfterSummary,
    handleContinueToNextRound,
    handleSave,
    handleRegenerate,
    handleDailyStoryAction,
    generateEvent,
    recoverEventGeneration,
    recoverChoiceGeneration,

    // History
    showHistory,
    setShowHistory,
    roundHistory,
    historyStatus,
    historyRoundIndex,
    isViewingHistory,
    historyDisplayText,
    displayText,
    currentHistoryRound,
    historyChapterNumber,
    historyChapterCount,
    hasPreviousHistoryRound,
    hasNextHistoryRound,
    handleOpenHistory,
    handleSelectHistoryRound,
    handlePreviousHistoryRound,
    handleNextHistoryRound,
    handleBackToCurrent,
    handleGenerateHistoryImage,
    handleRegenerateHistoryImage,

    // Scene images
    roundSceneImages,
    currentRoundSceneImage,
    eventSceneImage,
    resultSceneImage,
    isLoadingRoundSceneImage,
    roundSceneError,
    isRegeneratingRoundScene,
    roundSceneRegenerateError,
    fetchRoundSceneImage,
    fetchAllRoundSceneImages,
    regenerateRoundSceneImage,
    setEventSceneImage,
    setResultSceneImage,
    historySceneImage,
    isLoadingHistoryImage,
    isGeneratingHistoryImage,
    isRegeneratingHistoryImage,
    currentRound,

    // Utilities
    restoreFailed,
    retryRestore: () => {
      if (!gameId) redirectCheckedRef.current = false;
      setFailedRestore(null);
    },
    hydrated,
    router,
  };
}

// Export grouped return type for consumers who want to use grouped API
export type UsePlayGameReturn = ReturnType<typeof usePlayGame>;
