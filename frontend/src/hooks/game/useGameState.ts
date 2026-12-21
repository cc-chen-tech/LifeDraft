"use client";

import { useState, useCallback, useEffect, useRef } from "react";
import { useGameStore } from "@/stores/useGameStore";
import { useSceneImageStore } from "@/stores/useSceneImageStore";
import { fetchPersistedEventSnapshot } from "./eventRecovery";
import { createSSEOperationId, streamRegenerate, type GenerationFailurePayload } from "@/lib/sse";
import api from "@/lib/api";
import type { EventOption, StoryDeliveryNotice } from "@/lib/types";
import type { Phase } from "./usePhaseManager";
import {
  INITIAL_DAILY_GENERATION_COMMAND,
  isCompleteClientEvent,
  replacementResume,
  type DailyGenerationCommandState,
  type DailyGenerationMode,
} from "./dailyGenerationCommand";

// SSE and a saved JSON snapshot may serialize keys in different orders.
// Array order is significant because a choice is submitted by index.
function optionSnapshot(options: EventOption[] | undefined) {
  return JSON.stringify(options, (_, value: unknown) => {
    if (!value || typeof value !== "object" || Array.isArray(value)) return value;
    const fields = value as Record<string, unknown>;
    return Object.fromEntries(Object.keys(fields).sort().map(key => [key, fields[key]]));
  });
}

interface ToastState {
  type: "success" | "error" | "loading";
  message: string;
}

interface UseGameStateParams {
  gameId: number | null;
  isGameOver: boolean;
  setPhase: (phase: Phase | ((prev: Phase) => Phase)) => void;
  setStoryText: (text: string) => void;
  appendStoryText: (text: string) => void;
  setCurrentEvent: (event: { story: string; options: EventOption[]; event_id?: string; revision?: number; story_date?: string; delivery_notice?: StoryDeliveryNotice } | null) => void;
  setOptions: (options: EventOption[]) => void;
  setProcessing: (processing: boolean, message?: string) => void;
  generatingRef: React.MutableRefObject<boolean>;
  prefetchAbortRef: React.MutableRefObject<AbortController | null>;
  prefetchResultRef: React.MutableRefObject<{
    story: string;
    options: EventOption[];
    event: { story: string; options: EventOption[] } | null;
  } | null>;
  prefetchingRef: React.MutableRefObject<boolean>;
  setIsPrefetching: (prefetching: boolean) => void;
  generateEventRef: React.MutableRefObject<(
    options?: { resume?: boolean; userInitiated?: boolean }
  ) => Promise<void>>;
  syncPlayerState: () => Promise<unknown>;
  dailyGenerationFlightRef?: React.MutableRefObject<Promise<void> | null>;
  setDailyGenerationCommand?: React.Dispatch<React.SetStateAction<DailyGenerationCommandState>>;
}

/**
 * Hook for managing game state persistence and transitions.
 * Handles save, continue, and regenerate operations.
 */
export function useGameState({
  gameId,
  isGameOver,
  setPhase,
  setStoryText,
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
}: UseGameStateParams) {
  // Save state
  const [isSaving, setIsSaving] = useState(false);
  const [saveToast, setSaveToast] = useState<"success" | "error" | null>(null);

  // Regenerate toast state
  const [regenerateToast, setRegenerateToast] = useState<ToastState | null>(null);
  const [regenerationFailure, setRegenerationFailure] = useState<GenerationFailurePayload | null>(null);

  useEffect(() => {
    if (regenerateToast?.type !== "success") return;
    const timeout = window.setTimeout(() => setRegenerateToast(null), 2000);
    return () => window.clearTimeout(timeout);
  }, [regenerateToast]);

  // Summary state
  const [summaryText, setSummaryText] = useState("");
  const [roundSummary, setRoundSummary] = useState<string | null>(null);

  // Ending data
  const [endingData] = useState<Record<string, unknown> | null>(null);

  // Regenerate abort controller
  const regenerateAbortRef = useRef<AbortController | null>(null);
  const localDailyGenerationFlightRef = useRef<Promise<void> | null>(null);
  const [localDailyGenerationCommand, setLocalDailyGenerationCommand] = useState(
    INITIAL_DAILY_GENERATION_COMMAND,
  );
  const activeDailyGenerationFlightRef =
    dailyGenerationFlightRef || localDailyGenerationFlightRef;
  const updateDailyGenerationCommand =
    setDailyGenerationCommand || setLocalDailyGenerationCommand;

  useEffect(() => () => {
    regenerateAbortRef.current?.abort();
    regenerateAbortRef.current = null;
    activeDailyGenerationFlightRef.current = null;
  }, [gameId, activeDailyGenerationFlightRef]);

  const startGenerationAfterSync = useCallback(async () => {
    if (!gameId) return;
    try {
      await api.gameplay.acknowledgeResumeView(gameId);
      await syncPlayerState();
      await generateEventRef.current();
    } catch (err) {
      console.error("[continue] Failed to acknowledge saved view:", err);
      setProcessing(false);
      setPhase("error");
    }
  }, [gameId, syncPlayerState, generateEventRef, setProcessing, setPhase]);

  // Save game
  const handleSave = async () => {
    setIsSaving(true);
    setSaveToast(null);
    try {
      await useGameStore.getState().saveGame();
      setSaveToast("success");
      setTimeout(() => setSaveToast(null), 2000);
    } catch (err) {
      console.error("Save failed:", err);
      setSaveToast("error");
      setTimeout(() => setSaveToast(null), 3000);
    } finally {
      setIsSaving(false);
    }
  };

  // Continue after summary
  const handleContinueAfterSummary = useCallback(() => {
    setSummaryText("");
    if (isGameOver) {
      setPhase("ending");
    } else {
      setCurrentEvent(null);
      setStoryText("");
      generatingRef.current = false;
      setPhase("loading");
      void startGenerationAfterSync();
    }
  }, [isGameOver, setPhase, setCurrentEvent, setStoryText, generatingRef, startGenerationAfterSync]);

  // Continue to next round
  const handleContinueToNextRound = useCallback(() => {
    console.log(`[handleContinueToNextRound] User clicked continue button`);
    setRoundSummary(null);

    // Exact resume semantics require the user acknowledgement to reach the
    // backend before the next event can exist. Discard any legacy prefetched
    // value created by older clients.
    prefetchResultRef.current = null;
    console.log("[handleContinueToNextRound] Acknowledging result before generation...");
    setCurrentEvent(null);
    setStoryText("");
    generatingRef.current = false;

    // Cancel ongoing prefetch
    if (prefetchingRef.current) {
      prefetchAbortRef.current?.abort();
      prefetchingRef.current = false;
    }

    setPhase("loading");
    void startGenerationAfterSync();
  }, [setRoundSummary, prefetchResultRef, setStoryText, setCurrentEvent, setPhase, generatingRef, prefetchingRef, prefetchAbortRef, startGenerationAfterSync]);

  // Regenerate - now uses SSE streaming
  const performDailyReplacement = useCallback(async () => {
    if (!gameId) return;
    console.log("[handleRegenerate] Starting SSE regeneration...");

    // Show loading toast
    setRegenerateToast({ type: "loading", message: "正在重新生成..." });
    setRegenerationFailure(null);
    const previousEvent = useGameStore.getState().currentEvent;
    const resume = replacementResume(gameId);
    const source = JSON.stringify([previousEvent?.event_id, previousEvent?.story_date, previousEvent?.revision]);
    const previousOperation = window.sessionStorage.getItem(resume.operationKey);
    const resumeRequested = previousOperation && window.sessionStorage.getItem(resume.sourceKey) === source;
    const operationId = resumeRequested ? previousOperation : createSSEOperationId();
    if (!resumeRequested) resume.clear();
    const stored = window.sessionStorage.getItem(resume.cursorKey);
    let lastEventId = stored === null ? null : Number.parseInt(stored, 10);
    if (!Number.isSafeInteger(lastEventId)) lastEventId = null;
    window.sessionStorage.setItem(resume.sourceKey, source);
    window.sessionStorage.setItem(resume.operationKey, operationId);

    const markReplacementFailed = (summary: string, code?: string) => {
      updateDailyGenerationCommand((current) => ({
        ...current,
        status: "failed",
        mode: "replace_current",
        failure: {
          ...(code ? { code } : {}),
          message: summary,
          summary,
          retryable: true,
        },
      }));
    };

    // Restore one complete event. A partially streamed candidate and old
    // choices never constitute a saved replacement.
    const showPreservedEvent = () => {
      const current = useGameStore.getState().currentEvent;
      const event = current?.story.trim() && current.options?.length ? current : previousEvent;
      if (!event?.story.trim() || !event.options?.length) {
        setPhase("error");
        return;
      }
      setStoryText(event.story);
      setOptions(event.options);
      setCurrentEvent(event);
      setPhase("options");
    };

    // Cancel ongoing prefetch
    if (prefetchingRef.current) {
      prefetchAbortRef.current?.abort();
      prefetchingRef.current = false;
    }
    prefetchResultRef.current = null;
    setIsPrefetching(false);

    // Cancel any previous regeneration
    regenerateAbortRef.current?.abort();
    const controller = new AbortController();
    regenerateAbortRef.current = controller;
    const owner = useGameStore.getState().gameId;
    const isLive = () => !controller.signal.aborted && controller === regenerateAbortRef.current
      && useGameStore.getState().gameId === owner;

    const sameSource = (event: typeof previousEvent) =>
      event?.event_id === previousEvent?.event_id
      && event?.revision === previousEvent?.revision
      && event?.story_date === previousEvent?.story_date
      && event?.story === previousEvent?.story
      && optionSnapshot(event?.options) === optionSnapshot(previousEvent?.options);
    const requestSavedVersion = (summary = "章节版本未确认，请读取已保存的章节。") => {
      resume.clear();
      generatingRef.current = false;
      setProcessing(false);
      setRegenerateToast(null);
      setOptions([]);
      setPhase("error");
      markReplacementFailed(summary, "STORY_VERSION_CONFLICT");
      controller.abort();
    };

    // A later revision might be another tab's edit. Never apply it as our
    // response or retry a paid replacement against it without confirmation.
    const verifySavedSource = async () => {
      const saved = await fetchPersistedEventSnapshot(gameId, controller.signal, 10_000).catch(() => null);
      if (!isLive()) return controller.abort();
      if (!saved?.options.length || saved.gameOver || !sameSource(saved)
          || !sameSource(useGameStore.getState().currentEvent)) {
        requestSavedVersion();
      }
    };
    const beforeReplay = async () => {
      if (!isLive()) return controller.abort();
      // Legacy weekly replacements cannot replay a cursor.
      if (!previousEvent?.story_date) return requestSavedVersion();
      await verifySavedSource();
    };

    generatingRef.current = true;
    setPhase("generating");
    setProcessing(true, "regenerating");

    // ★ 定义重试逻辑
    const attemptRegenerate = async (isRetry: boolean = false) => {
      return new Promise<void>((resolve, reject) => {
        if (!isLive()) return resolve();
        controller.signal.addEventListener("abort", () => resolve(), { once: true });
        let terminal = false;
        streamRegenerate(
          gameId,
          {
            onEventId: (eventId) => {
              if (terminal || !isLive()) return;
              lastEventId = eventId;
              window.sessionStorage.setItem(resume.cursorKey, String(eventId));
            },
            onStatus: (status) => {
              if (terminal || !isLive()) return;
              const progressPhase = status.phase === "retry"
                && typeof status.attempt === "number"
                && typeof status.max_attempts === "number"
                ? `retry:${status.attempt}/${status.max_attempts}`
                : status.phase;
              setProcessing(true, progressPhase);
              updateDailyGenerationCommand((current) => ({
                ...current,
                status: "running",
                mode: status.resolved_mode === "generate_missing"
                  ? "generate_missing"
                  : "replace_current",
                operationId: status.operation_id || current.operationId,
                attempt: typeof status.attempt === "number" ? status.attempt : current.attempt,
                maxAttempts: typeof status.max_attempts === "number"
                  ? status.max_attempts
                  : current.maxAttempts,
                failure: null,
              }));
            },
            onComplete: (data) => {
              if (terminal) return;
              terminal = true;
              if (!isLive()) return resolve();
              setProcessing(false);
              generatingRef.current = false;

              const eventData = data as {
                event_id?: string;
                revision?: number;
                story_date?: string;
                event_description?: string;
                story?: string;
                options?: EventOption[];
                delivery_notice?: StoryDeliveryNotice;
              };

              const receivedOptions = eventData.options || [];
              const finalStory = eventData.event_description || eventData.story || "";
              const current = useGameStore.getState().currentEvent;
              const followsSource = !previousEvent?.story_date || (
                previousEvent.story_date === eventData.story_date
                && previousEvent.event_id === eventData.event_id
                && (previousEvent.revision === undefined || previousEvent.revision + 1 === eventData.revision)
              );
              if (sameSource(current) && followsSource && receivedOptions.length > 0 && finalStory.trim()) {
                setStoryText(finalStory);
                setOptions(receivedOptions);
                setCurrentEvent({
                  story: finalStory,
                  options: receivedOptions,
                  ...(eventData.event_id ? { event_id: eventData.event_id } : {}),
                  ...(typeof eventData.revision === "number" ? { revision: eventData.revision } : {}),
                  ...(eventData.story_date ? { story_date: eventData.story_date } : {}),
                  ...(eventData.delivery_notice ? { delivery_notice: eventData.delivery_notice } : {}),
                });
                setPhase("options");
                setRoundSummary(null);
                setRegenerationFailure(null);
                updateDailyGenerationCommand((current) => ({
                  ...current,
                  status: "succeeded",
                  mode: "replace_current",
                  failure: null,
                }));
                resume.clear();
                // 后端只会在原子替换成功后删除旧配图；此时再刷新前端图片状态。
                useSceneImageStore.getState().clearCurrentRoundImages();
                console.log("[handleRegenerate] Regeneration complete!");
                
                // Show success toast (auto-hide after 2s)
                setRegenerateToast({ type: "success", message: "已生成新故事" });
                resolve();
              } else {
                showPreservedEvent();
                setRegenerateToast({ type: "error", message: "生成失败，请重试" });
                markReplacementFailed("生成失败，请重试");
                resume.clear();
                reject(new Error("Incomplete replacement event"));
              }
            },
            onError: async (err) => {
              if (terminal) return;
              terminal = true;
              if (!isLive()) return resolve();
              // ★ 确保错误对象有 message 属性
              const errorMsg = err?.message || "重新生成失败，请重试";
              console.error("[handleRegenerate] SSE error:", err, "message:", errorMsg);
              
              if (!(err instanceof Error) && err.code === "STALE_EVENT_REVISION") {
                requestSavedVersion();
                return resolve();
              }

              const recoverableTransport = err instanceof Error && (
                errorMsg.includes("Stream ended")
                || (errorMsg.includes("404") && errorMsg.includes("No active game session"))
                || errorMsg.toLowerCase().includes("network")
                || errorMsg.toLowerCase().includes("failed to fetch")
                || errorMsg.toLowerCase().includes("terminated")
              );
              if (recoverableTransport) {
                if (isRetry) return requestSavedVersion();
                await attemptRegenerate(true).then(resolve, reject);
                return;
              }

              // A failed operation cannot authorize a different tab's successful edit.
              // Check the snapshot before exposing either the old choices or a retry.
              resume.clear();
              await verifySavedSource();
              if (!isLive()) return resolve();
              setProcessing(false);
              generatingRef.current = false;

              const structuredFailure = !(err instanceof Error) && err.code
                ? err as GenerationFailurePayload
                : null;
              if (structuredFailure) {
                setRegenerationFailure(structuredFailure);
              }
              const commandFailure: GenerationFailurePayload = structuredFailure || {
                message: errorMsg,
                summary: errorMsg,
                retryable: true,
              };
              updateDailyGenerationCommand((current) => ({
                ...current,
                status: "failed",
                mode: "replace_current",
                operationId: commandFailure.operation_id || current.operationId,
                failure: commandFailure,
              }));
              showPreservedEvent();

              // 显示简化的错误消息
              const displayMsg = structuredFailure?.summary || (errorMsg.includes("404")
                ? "会话已过期，请刷新页面" 
                : errorMsg.length > 50 
                  ? "重新生成失败，请重试"
                  : errorMsg);
              setRegenerateToast({ type: "error", message: displayMsg });
              reject(new Error(errorMsg));
            },
          },
          {
            signal: controller.signal,
            operationId,
            beforeReplay,
            ...(lastEventId === null
              ? ((isRetry || resumeRequested) ? { lastEventId: -1 } : {})
              : { lastEventId }),
          }
        ).catch((err) => {
          // A stream read failure also calls onError. Only its owner may
          // resume the request or finish the replacement.
          if (terminal) return;
          if (!isLive() || err?.name === "AbortError") return resolve();
          terminal = true;
          // The request may have committed even if no response reached us.
          requestSavedVersion("重新生成失败");
        });
      });
    };

    // 执行重新生成
    try {
      await attemptRegenerate();
    } catch {
      // 错误已在 attemptRegenerate 中处理
    }
  }, [gameId, prefetchingRef, prefetchAbortRef, prefetchResultRef, setIsPrefetching, setStoryText, setOptions, setCurrentEvent, setPhase, setProcessing, generatingRef, setRoundSummary, updateDailyGenerationCommand]);

  const handleDailyStoryAction = useCallback((): Promise<void> => {
    if (activeDailyGenerationFlightRef.current) {
      return activeDailyGenerationFlightRef.current;
    }

    const currentEvent = useGameStore.getState().currentEvent;
    const mode: DailyGenerationMode = isCompleteClientEvent(currentEvent)
      ? "replace_current"
      : "generate_missing";
    updateDailyGenerationCommand({
      ...INITIAL_DAILY_GENERATION_COMMAND,
      status: "starting",
      mode,
    });

    const operation = mode === "replace_current"
      ? performDailyReplacement()
      : (async () => {
          setRegenerationFailure(null);
          setPhase("loading");
          await generateEventRef.current({ userInitiated: true });
        })();
    const trackedOperation = operation.finally(() => {
      if (activeDailyGenerationFlightRef.current === trackedOperation) {
        activeDailyGenerationFlightRef.current = null;
      }
    });
    activeDailyGenerationFlightRef.current = trackedOperation;
    return trackedOperation;
  }, [
    activeDailyGenerationFlightRef,
    generateEventRef,
    performDailyReplacement,
    setPhase,
    updateDailyGenerationCommand,
  ]);

  const handleRegenerate = handleDailyStoryAction;

  // Fetch ending when game ends
  // Note: ending fetch is handled by the main hook based on phase

  return {
    // State
    isSaving,
    saveToast,
    regenerateToast,
    regenerationFailure,
    dailyGenerationCommand: setDailyGenerationCommand
      ? undefined
      : localDailyGenerationCommand,
    summaryText,
    roundSummary,
    endingData,
    // Setters
    setSummaryText,
    setRoundSummary,
    setRegenerateToast,
    setRegenerationFailure,
    // Handlers
    handleSave,
    handleContinueAfterSummary,
    handleContinueToNextRound,
    handleRegenerate,
    handleDailyStoryAction,
  };
}
