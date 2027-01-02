"use client";

import { useEffect, useRef } from "react";
import { useGameStore, useSessionStore } from "@/stores/useGameStore";
import { chapterLengthUpdate, type SessionState } from "@/stores/useSessionStore";
import { choiceSourceDigest, matchesChoiceReceiptSource, storySourceDigest } from "@/lib/storySource";
import { streamChoice, streamCustomChoice } from "@/lib/sse";
import { openMembership, quotaExhausted } from "@/lib/membership";
import type { StreamActivityKind } from "@/lib/sse";
import type { EventOption, GameEvent, DailyTimeline } from "@/lib/types";
import type { Phase, ConnectionStatus } from "./usePhaseManager";
import type {
  NarrativeLoadingOperation,
  NarrativeTransportState,
} from "@/components/narrative-loading/NarrativeLoadingState";
import {
  announceDailySettlement,
  handleChoiceComplete,
  handleChoiceError,
  isRecoverableChoiceStreamError,
  parseSSEError,
  type ChoiceHandlers,
} from "./choiceUtils";
import { fetchGameplayStateSnapshot, type GameplayStateSnapshot } from "./eventRecovery";
import { checkWeeklyReceipt } from "./weeklyChoiceReceipt";
import { isCompleteClientEvent } from "./dailyGenerationCommand";
import { originalMenuStillOpen, rejectedChoiceSource } from "./dailyChoiceRejection";
import {
  abortableSleep,
  beginGameplayRun,
  invalidateGameplayRun,
  isAbortError,
} from "./gameplayRun";

export const CHOICE_INACTIVITY_TIMEOUT_MS = 45_000;
export const CHOICE_RECOVERY_POLL_INTERVAL_MS = 5_000;
export const CHOICE_RECOVERY_TIMEOUT_MS = 180_000;
// A daily save is atomic and does not wait for a generated continuation.
const DAILY_CHOICE_RECOVERY_TIMEOUT_MS = 15_000;
const COMPLETED_SESSION_TIMEOUT_MS = 10_000;

function rejectedSaveRead(error: unknown): boolean {
  const status = (error as { status?: unknown } | null)?.status;
  return status === 401 || status === 403 || status === 404 || status === 409;
}

interface UseChoiceHandlerParams {
  gameId: number | null;
  visibleEvent?: GameEvent | null;
  onStoryConflict?: () => void;
  runTokenRef: React.MutableRefObject<number>;
  abortRef: React.MutableRefObject<AbortController | null>;
  generatingRef: React.MutableRefObject<boolean>;
  setPhase: (phase: Phase | ((prev: Phase) => Phase)) => void;
  setConnectionStatus: (status: ConnectionStatus) => void;
  setReconnectAttempt: (attempt: { current: number; max: number } | null) => void;
  setTransport: (transport: NarrativeTransportState) => void;
  setLoadingOperation: (operation: NarrativeLoadingOperation) => void;
  setLoadingIdentity: React.Dispatch<React.SetStateAction<number>>;
  setProcessing: (processing: boolean, message?: string) => void;
  appendStoryText: (text: string) => void;
  setCurrentEvent: (event: GameEvent | null) => void;
  setGameOver: (gameOver: boolean) => void;
  setSummaryText: (text: string) => void;
  setRoundSummary: (summary: string | null) => void;
  setOptions: (options: EventOption[]) => void;
  setStoryText: (text: string) => void;
}

type ChoiceOperation =
  | { kind: "normal"; optionIndex: number; isRetry: boolean; origin?: "sleep" }
  | { kind: "custom"; customText: string };

// A 404 refresh can change the chapter without starting another gameplay run.
// Rehydrating the same event is safe even when it creates a new object.
function bindChoiceSource(event: GameEvent | null) {
  const { gameId, playerState } = useGameStore.getState();
  const branch = playerState?.save_branch;
  let source = event;
  return () => {
    const state = useGameStore.getState();
    if (state.gameId !== gameId) return false;
    const current = state.currentEvent;
    if (!source || !current) return source === current && state.playerState?.save_branch === branch;
    if (current === source) return true;
    if (storySourceDigest(current) !== storySourceDigest(source)) return false;
    source = current; // Compare only once per rehydration, not on every chunk.
    return true;
  };
}

interface ChoiceRecoveryTarget {
  ownsRun: () => boolean;
  ownsSource: () => boolean;
  operation: ChoiceOperation;
  baseStory: string;
  choiceText: string;
  eventId?: string;
  revision?: number;
  storyDate?: string;
  saveBranch?: string;
  sourceDigest?: string;
  sourceStory?: string;
  dayIndex?: number;
  optionTexts?: string[];
  sessionExpired?: boolean;
  rejectedSource?: string;
}

/**
 * Handles normal and custom choice streams. Event generation and choice streams
 * receive the same runTokenRef from usePlayGame, so a newer operation owns every
 * callback, timer, and fallback commit regardless of which hook created it.
 */
export function useChoiceHandler({
  gameId,
  visibleEvent,
  onStoryConflict,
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
}: UseChoiceHandlerParams) {
  const watchdogCleanupRef = useRef<(() => void) | null>(null);
  // Undefined permits an initial cursor replay. Null means this run was retired.
  const recoveryTargetRef = useRef<ChoiceRecoveryTarget | null | undefined>(undefined);

  useEffect(() => {
    recoveryTargetRef.current = undefined;
    return () => {
      recoveryTargetRef.current = null;
      watchdogCleanupRef.current?.();
      invalidateGameplayRun(runTokenRef, abortRef);
    };
  }, [abortRef, gameId, runTokenRef]);

  const commitChapterLength = (snapshot: GameplayStateSnapshot, start: SessionState) => {
    const current = useSessionStore.getState();
    if (snapshot.dailyChapterLength === undefined ||
      start.gameId !== gameId || current.gameId !== gameId ||
      start.sessionId !== current.sessionId || start.completedLoad !== current.completedLoad) return;
    const update = chapterLengthUpdate(start, current, snapshot.dailyChapterLength);
    if (update.dailyChapterLength !== undefined) useSessionStore.setState(update);
  };

  const commitSessionFields = (
    snapshot: GameplayStateSnapshot,
    isLive: () => boolean,
    start: SessionState,
  ) => {
    if (!isLive()) return;
    commitChapterLength(snapshot, start);
    if (snapshot.playerState) {
      useSessionStore.setState({ playerState: snapshot.playerState });
      useGameStore.setState({ playerState: snapshot.playerState });
    }
    if (snapshot.progress) {
      useSessionStore.setState({ progress: snapshot.progress });
      useGameStore.setState({ progress: snapshot.progress });
    }
    if (snapshot.roundInfo) {
      useSessionStore.setState({ roundInfo: snapshot.roundInfo });
      useGameStore.setState({ roundInfo: snapshot.roundInfo });
    }
  };

  const finishFailed = (reason?: "choice_not_committed" | "sleep_mode_unavailable") => {
    generatingRef.current = false;
    if (reason) setProcessing(false, reason);
    else setProcessing(false);
    setConnectionStatus("error");
    setReconnectAttempt(null);
    setTransport("failed");
    setPhase("error");
  };

  const lostSource = (target: ChoiceRecoveryTarget) => {
    if (target.ownsSource()) {
      if (!target.rejectedSource) return false;
      const { currentEvent, playerState } = useGameStore.getState();
      if (target.dayIndex != null &&
        originalMenuStillOpen(currentEvent, playerState, target.dayIndex, target.rejectedSource)
      ) return false;
    }
    recoveryTargetRef.current = null;
    onStoryConflict?.();
    finishFailed();
    return true;
  };

  const reconcileChoiceTarget = async (
    target: ChoiceRecoveryTarget,
    run: {
      controller: AbortController;
      isCurrent: () => boolean;
      isLive: () => boolean;
    },
  ): Promise<void> => {
    if (!gameId || !run.isLive()) return;
    const { controller, isLive } = run;
    const isDaily = target.dayIndex != null || Boolean(target.storyDate);
    const deadline = Date.now() + (isDaily ? DAILY_CHOICE_RECOVERY_TIMEOUT_MS : CHOICE_RECOVERY_TIMEOUT_MS);

    const commitRecoveredSnapshot = (
      snapshot: GameplayStateSnapshot,
      start: SessionState,
    ): "complete" | "failed" | "pending" | "conflict" => {
      if (!isLive()) return "pending";
      if (snapshot.playerState?.save_branch !== target.saveBranch) {
        onStoryConflict?.();
        return "failed";
      }
      const playerState = snapshot.playerState as Record<string, unknown> | null;
      const resumeView = playerState?.resume_view;
      const resume = resumeView && typeof resumeView === "object"
        ? resumeView as Record<string, unknown>
        : null;
      const resumePhase = typeof resume?.phase === "string" ? resume.phase : "";
      if (resumePhase === "failed") return "failed";

      // A daily settlement has no round continuation or resume_view. Only
      // advance on the exact committed event/version and option. Another tab
      // may have submitted a different choice or replaced the same day.
      const timeline = snapshot.playerState?.timeline;
      if (timeline?.version === 2 || isDaily) {
        if (timeline?.version !== 2) return "pending";
        if (target.operation.kind !== "normal" || !target.eventId || !target.revision) return "failed";
        if (target.rejectedSource && target.dayIndex != null && timeline.day_index === target.dayIndex) {
          const event = snapshot.event;
          if (!event || snapshot.gameOver ||
            !originalMenuStillOpen(event, snapshot.playerState, target.dayIndex, target.rejectedSource)
          ) {
            onStoryConflict?.();
            return "failed";
          }
          // Reopening an unchanged menu must preserve the live player and progress.
          commitChapterLength(snapshot, start);
          if (!isLive()) return "pending";
          recoveryTargetRef.current = null;
          generatingRef.current = false;
          setProcessing(false);
          setConnectionStatus(null);
          setReconnectAttempt(null);
          setRoundSummary(null);
          setStoryText(event.story);
          setOptions(event.options);
          setTransport("active");
          setPhase("options");
          return "complete";
        }
        const day = snapshot.playerState?.day_history?.at(-1);
        if (target.dayIndex != null && timeline.day_index <= target.dayIndex) return "pending";
        if (!day || day.day_index + 1 !== timeline.day_index) return "pending";
        if (
          day.event_id !== target.eventId || day.revision !== target.revision ||
          day.choice_option_index !== target.operation.optionIndex ||
          (target.dayIndex != null && day.day_index !== target.dayIndex) ||
          (target.storyDate && day.story_date !== target.storyDate) ||
          !target.choiceText || day.choice !== target.choiceText
        ) return target.rejectedSource ? "conflict" : "failed";
        if (target.rejectedSource && target.rejectedSource !== target.sourceDigest) return "conflict";
        if (!matchesChoiceReceiptSource(target, day, "daily")) return "conflict";

        commitSessionFields(snapshot, isLive, start);
        if (!isLive()) return "pending";
        recoveryTargetRef.current = null;
        setProcessing(false);
        setConnectionStatus(null);
        setReconnectAttempt(null);
        setRoundSummary(null);
        setTransport("active");
        generatingRef.current = false;
        const event = snapshot.event;
        if (snapshot.gameOver) {
          setOptions([]);
          setCurrentEvent(null);
          setGameOver(true);
          setPhase("ending");
        } else if (
          event && isCompleteClientEvent(event) && event.story_date === timeline.current_date &&
          event.event_id !== target.eventId
        ) {
          setStoryText(event.story);
          setOptions(event.options);
          const { story, options, event_id, revision, story_date, delivery_notice, save_branch } = event;
          setCurrentEvent({ story, options, event_id, revision, story_date, delivery_notice, save_branch });
          setPhase("options");
        } else {
          announceDailySettlement(timeline, day.transition_text, day.choice);
          setCurrentEvent(null);
          setOptions([]);
          setStoryText("");
          setPhase("loading");
          window.dispatchEvent(new CustomEvent("story2:generate-next-day"));
        }
        return "complete";
      }

      const last = Array.isArray(playerState?.round_history) ? playerState.round_history.at(-1) : null;
      const historyEntry = last && typeof last === "object" ? last as Record<string, unknown> : undefined;
      const status = checkWeeklyReceipt(target, snapshot.event, historyEntry, resume);
      // A 404 may precede either a committed choice or an unprocessed one.
      // Reopen an unchanged event for an explicit click, never replay the write.
      if (target.sessionExpired && status === "pending") {
        const event = snapshot.event;
        if (!event || snapshot.gameOver || !isCompleteClientEvent(event) ||
          event.story !== target.baseStory || event.options.length !== target.optionTexts?.length ||
          !event.options.every((option, i) =>
            typeof option?.text === "string" && option.text.trim() && option.text === target.optionTexts?.[i])
        ) return "failed";
        commitSessionFields(snapshot, isLive, start);
        if (!isLive()) return "pending";
        recoveryTargetRef.current = null;
        generatingRef.current = false;
        setProcessing(false);
        setConnectionStatus(null);
        setReconnectAttempt(null);
        setRoundSummary(null);
        setStoryText(event.story);
        setCurrentEvent(event);
        setOptions(event.options);
        setTransport("active");
        setPhase("options");
        return "complete";
      }
      if (status !== "complete") return status;
      const continuation = typeof historyEntry?.story_continuation === "string"
        ? historyEntry.story_continuation.trim()
        : "";
      const resumeStory = typeof resume?.story_text === "string"
        ? resume.story_text.trim()
        : "";
      const visibleResume = resumePhase === "result" || resumePhase === "summary" || resumePhase === "ending";
      if (!continuation && !resumeStory && !visibleResume && !snapshot.gameOver) {
        return "pending";
      }

      const recoveredStory = resumeStory || (
        continuation
          ? `${target.baseStory}\n\n--- 主角选择了：${target.choiceText} ---\n\n${continuation}`
          : target.baseStory
      );
      commitSessionFields(snapshot, isLive, start);
      if (!isLive()) return "pending";
      if (recoveredStory.trim()) setStoryText(recoveredStory);
      setOptions([]);
      setCurrentEvent(null);
      setProcessing(false);
      setConnectionStatus(null);
      setReconnectAttempt(null);
      generatingRef.current = false;
      setRoundSummary(
        typeof resume?.round_summary === "string" && resume.round_summary.trim()
          ? resume.round_summary
          : null,
      );

      if (snapshot.gameOver || resumePhase === "ending") {
        setGameOver(true);
        setPhase("ending");
      } else if (resumePhase === "summary") {
        setSummaryText(typeof resume?.summary_text === "string" ? resume.summary_text : "");
        setPhase("summary");
      } else {
        setPhase("result");
      }
      setTransport("active");
      return "complete";
    };

    setTransport("polling");
    setProcessing(true, "fallback");
    setConnectionStatus(null);
    setReconnectAttempt(null);

    while (isLive()) {
      if (lostSource(target)) return;
      const remainingRequestTime = deadline - Date.now();
      if (remainingRequestTime <= 0) break;
      try {
        const start = useSessionStore.getState();
        const snapshot = target.rejectedSource
          ? await fetchGameplayStateSnapshot(gameId, controller.signal, remainingRequestTime, "saved-choice")
          : await fetchGameplayStateSnapshot(gameId, controller.signal, remainingRequestTime);
        if (!isLive() || lostSource(target)) return;
        const result = commitRecoveredSnapshot(snapshot, start);
        if (result === "complete") return;
        if (result === "failed" || result === "conflict") {
          if (result === "conflict") {
            // Unconfirmed stream text must not outlive a different source's settlement.
            recoveryTargetRef.current = null;
            setStoryText(target.baseStory);
            onStoryConflict?.();
          }
          finishFailed();
          return;
        }
      } catch (error) {
        if (!isLive() || isAbortError(error) || lostSource(target)) return;
        if (rejectedSaveRead(error)) {
          onStoryConflict?.();
          finishFailed();
          return;
        }
        console.warn("[choiceRecovery] Read-only snapshot failed:", error);
      }

      if (!isLive()) return;
      const remaining = Math.max(0, deadline - Date.now());
      if (remaining <= 0) break;
      try {
        await abortableSleep(
          Math.min(CHOICE_RECOVERY_POLL_INTERVAL_MS, remaining),
          controller.signal,
        );
      } catch (error) {
        if (!isLive() || isAbortError(error)) return;
        throw error;
      }
    }

    if (isLive()) finishFailed();
  };

  const startChoice = async (
    operation: ChoiceOperation,
  ): Promise<void> => {
    if (!gameId) return;

    // Only the same pending choice can reuse its source and replay cursor.
    const replay = operation.kind === "normal" && operation.isRetry;
    const pending = replay ? recoveryTargetRef.current : undefined;
    if (pending === null || (replay && useGameStore.getState().gameId !== gameId)) return;
    if (replay && pending) {
      if (!pending.ownsRun() || pending.operation.kind !== "normal" ||
          pending.operation.optionIndex !== operation.optionIndex) return;
      if (visibleEvent !== undefined && !bindChoiceSource(visibleEvent)()) return;
      if (lostSource(pending)) return;
    }

    setLoadingOperation("choice");
    watchdogCleanupRef.current?.();
    const run = beginGameplayRun(runTokenRef, abortRef);
    const { controller, isCurrent, isLive } = run;
    const { playerState, storyText, currentEvent: storedEvent } = useGameStore.getState();
    const currentEvent = visibleEvent === undefined ? storedEvent : visibleEvent;
    const recoveryTarget: ChoiceRecoveryTarget = pending ? { ...pending, ownsRun: isLive } : {
      ownsRun: isLive,
      ownsSource: bindChoiceSource(currentEvent),
      operation,
      baseStory: storyText ?? "",
      choiceText: operation.kind === "custom"
        ? operation.customText
        : currentEvent?.options?.[operation.optionIndex]?.text ?? "",
      eventId: currentEvent?.event_id,
      revision: currentEvent?.revision,
      storyDate: currentEvent?.story_date,
      saveBranch: currentEvent?.save_branch,
      sourceDigest: choiceSourceDigest(currentEvent),
      sourceStory: currentEvent?.story,
      dayIndex: playerState?.timeline?.day_index,
      optionTexts: currentEvent?.options?.map(option => option.text),
    };
    const { baseStory, choiceText, eventId, revision, saveBranch, sourceDigest } = recoveryTarget;
    recoveryTargetRef.current = recoveryTarget;
    const logPrefix = operation.kind === "normal" ? "handleChoice" : "handleCustomChoice";

    setLoadingIdentity((identity) => identity + 1);
    setTransport("active");
    generatingRef.current = true;
    setPhase("choosing");
    setConnectionStatus(null);
    setReconnectAttempt(null);

    let inactivityTimer: ReturnType<typeof setTimeout> | null = null;
    let terminal = false;
    let streamCompleted = false;
    let errorHandled = false;
    let errorHandlingPromise: Promise<void> | null = null;
    let sseSucceeded = false;
    let storyChunkReceived = false;
    const hadRetryRef = { current: false };

    const clearWatchdog = () => {
      if (inactivityTimer !== null) {
        clearTimeout(inactivityTimer);
        inactivityTimer = null;
      }
    };
    watchdogCleanupRef.current = clearWatchdog;
    controller.signal.addEventListener("abort", clearWatchdog, { once: true });

    const guard = <Args extends unknown[]>(callback: (...args: Args) => void) =>
      (...args: Args) => {
        if (!isLive()) return;
        callback(...args);
      };

    const handlers: ChoiceHandlers = {
      setProcessing: guard(setProcessing),
      setConnectionStatus: guard(setConnectionStatus as (status: ConnectionStatus) => void),
      setReconnectAttempt: guard(setReconnectAttempt),
      setRoundSummary: guard(setRoundSummary),
      setSummaryText: guard(setSummaryText),
      setCurrentEvent: guard(setCurrentEvent),
      setGameOver: guard(setGameOver),
      setOptions: guard(setOptions),
      setStoryText: guard(setStoryText),
      setPhase: guard(setPhase),
      generatingRef,
      hadRetryRef,
      isCurrentRun: isCurrent,
      setTransport: guard(setTransport),
      gameId,
      choiceText,
      syncChoiceProgress: (nextTimeline) => refreshCompletedSession(nextTimeline),
      signal: controller.signal,
    };

    const recover = async (error: unknown): Promise<void> => {
      if (!isLive() || isAbortError(error) || lostSource(recoveryTarget)) return;
      clearWatchdog();

      if (quotaExhausted(error)) {
        // No choice was committed. Return to the exact menu, without replaying
        // the decision or sending a second request via the sync fallback.
        recoveryTargetRef.current = null;
        generatingRef.current = false;
        setProcessing(false);
        setConnectionStatus(null);
        setReconnectAttempt(null);
        setTransport("active");
        setPhase("options");
        openMembership();
        return;
      }

      if (operation.kind === "normal" && !operation.isRetry && recoveryTarget.dayIndex != null) {
        const sleepDenied = operation.origin === "sleep" && error instanceof Error &&
          "code" in error && error.code === "SLEEP_MODE_UNAVAILABLE";
        const source = sleepDenied ? sourceDigest : rejectedChoiceSource(error, currentEvent, operation.optionIndex);
        if (source) {
          recoveryTarget.rejectedSource = source;
          if (lostSource(recoveryTarget)) return;
          if (storyChunkReceived) setStoryText(baseStory);
          finishFailed(sleepDenied ? "sleep_mode_unavailable" : "choice_not_committed");
          return;
        }
      }

      if ((error as { code?: unknown } | null)?.code === "STALE_EVENT_REVISION") {
        // Chunks preceding a rejected settlement were never committed.
        recoveryTargetRef.current = null;
        if (storyChunkReceived) setStoryText(baseStory);
        onStoryConflict?.();
        finishFailed();
        return;
      }

      const errorMessage = parseSSEError(error);
      const isSessionExpired = errorMessage.includes("404") ||
        errorMessage.includes("No active game session");
      const shouldReconcileReadOnly = isSessionExpired || (
        errorMessage.includes("choice_already_processed") ||
        errorMessage.includes("event_already_settled") ||
        errorMessage.includes("No current event") ||
        isRecoverableChoiceStreamError(errorMessage)
      );
      if (shouldReconcileReadOnly) {
        recoveryTarget.sessionExpired = isSessionExpired;
        await reconcileChoiceTarget(recoveryTarget, run);
        return;
      }

      await handleChoiceError(
        error,
        gameId,
        handlers,
        {
          ...(operation.kind === "normal"
            ? { optionIndex: operation.optionIndex }
            : { customText: operation.customText }),
          isRetry: operation.kind === "normal" ? operation.isRetry : false,
          sseSucceeded,
          baseStoryText: baseStory,
          source: { event_id: eventId, revision, save_branch: saveBranch, sourceDigest },
          signal: controller.signal,
          allowSyncFallback: false,
        },
        logPrefix,
      );
    };

    const dispatchError = (error: unknown): Promise<void> => {
      if (!isLive() || isAbortError(error)) return Promise.resolve();
      if (errorHandled) return errorHandlingPromise ?? Promise.resolve();
      errorHandled = true;
      terminal = true;
      clearWatchdog();
      errorHandlingPromise = recover(error);
      return errorHandlingPromise;
    };

    const armWatchdog = () => {
      clearWatchdog();
      if (!isLive() || terminal) return;
      inactivityTimer = setTimeout(() => {
        inactivityTimer = null;
        if (!isLive() || terminal) return;
        void dispatchError(new Error("Timeout waiting for choice stream activity"));
      }, CHOICE_INACTIVITY_TIMEOUT_MS);
    };

    const touchActivity = () => {
      if (!isLive() || terminal) return;
      setTransport("active");
      setReconnectAttempt(null);
      armWatchdog();
    };

    const applyCompleteOnlyStoryFallback = (data: Record<string, unknown>) => {
      if (!isLive()) return;
      const completeStory =
        typeof data.event_description === "string"
          ? data.event_description.trim()
          : typeof data.story_continuation === "string"
            ? data.story_continuation.trim()
            : "";
      if (!completeStory) return;
      const trimmedBaseStory = baseStory.trim();
      setStoryText(trimmedBaseStory ? `${trimmedBaseStory}\n\n${completeStory}` : completeStory);
    };

    const refreshCompletedSession = async (nextTimeline?: DailyTimeline) => {
      // The acknowledgement moves the calendar immediately. If the read
      // detects a rewind, undo only this run's optimistic update.
      const advanced = nextTimeline?.version === 2 && playerState && playerState.save_branch === saveBranch
        ? { ...playerState, timeline: nextTimeline, current_event_data: null, resume_view: null }
        : null;
      if (advanced && isLive()) {
        useSessionStore.setState({ playerState: advanced });
        useGameStore.setState({ playerState: advanced });
      }
      // Completion has intentionally cleared the event. A later read may
      // replace that settled state while this confirmation is in flight.
      recoveryTarget.ownsSource = bindChoiceSource(useGameStore.getState().currentEvent);
      const conflict = () => {
        if (advanced && useSessionStore.getState().playerState === advanced) {
          useSessionStore.setState({ playerState });
        }
        if (advanced && useGameStore.getState().playerState === advanced) {
          useGameStore.setState({ playerState });
        }
        recoveryTargetRef.current = recoveryTarget;
        if (nextTimeline) setStoryText(baseStory);
        onStoryConflict?.();
        finishFailed();
        return false;
      };
      try {
        const start = useSessionStore.getState();
        const snapshot = await fetchGameplayStateSnapshot(gameId, controller.signal, COMPLETED_SESSION_TIMEOUT_MS);
        if (!isLive() || lostSource(recoveryTarget)) return false;
        if (snapshot.playerState?.save_branch !== saveBranch) return conflict();
        if (!nextTimeline || snapshot.playerState?.timeline?.day_index === nextTimeline.day_index) {
          commitSessionFields(snapshot, isLive, start);
        }
      } catch (error) {
        if (!isLive() || isAbortError(error) || lostSource(recoveryTarget)) return false;
        if (rejectedSaveRead(error)) return conflict();
        console.warn("[choiceComplete] Read-only state refresh failed:", error);
      }
      return true;
    };

    const acceptFrame = () => {
      if (!isLive() || terminal) return false;
      if (!lostSource(recoveryTarget)) return true;
      terminal = true;
      controller.abort();
      return false;
    };

    const callbacks = {
      onActivity: (kind: StreamActivityKind) => {
        if (!acceptFrame()) return;
        // A heartbeat alone still proves this choice reached the stream.
        if (kind === "status") sseSucceeded = true;
        if (kind === "complete" || kind === "error") {
          clearWatchdog();
          return;
        }
        touchActivity();
      },
      onStory: (text: string) => {
        if (!acceptFrame()) return;
        sseSucceeded = true;
        storyChunkReceived = true;
        touchActivity();
        appendStoryText(text);
      },
      onStatus: (status: { phase: string }) => {
        if (!acceptFrame()) return;
        sseSucceeded = true;
        touchActivity();
        if (status.phase === "retry") {
          hadRetryRef.current = true;
          setStoryText(baseStory);
          setProcessing(true, "retrying");
          return;
        }
        setProcessing(true, status.phase === "retrying" ? "retrying" : status.phase);
      },
      onConnectionStatus: (status: ConnectionStatus) => {
        if (!acceptFrame()) return;
        setConnectionStatus(status);
        if (status === "reconnecting") {
          setTransport("reconnecting");
          return;
        }
        setReconnectAttempt(null);
      },
      onReconnecting: (attempt: number, maxRetries: number) => {
        if (!acceptFrame()) return;
        setTransport("reconnecting");
        setReconnectAttempt({ current: attempt, max: maxRetries });
      },
      onComplete: (data: Record<string, unknown>) => {
        if (!acceptFrame()) return;
        terminal = true;
        streamCompleted = true;
        sseSucceeded = true;
        clearWatchdog();
        if (!storyChunkReceived) applyCompleteOnlyStoryFallback(data);
        if (handleChoiceComplete(data, handlers)) {
          recoveryTargetRef.current = null;
        }
      },
      onError: (error: unknown) => {
        if (!isLive() || streamCompleted || isAbortError(error)) return;
        clearWatchdog();
        void dispatchError(error);
      },
    };

    armWatchdog();
    try {
      // A retry may have lost even the first frame after a successful commit.
      const options = {
        signal: controller.signal, eventId, revision, saveBranch, sourceDigest,
        ...(recoveryTarget.operation.kind === "normal" && recoveryTarget.operation.origin === "sleep"
          ? { sleepMode: true } : {}),
        ...(replay ? { lastEventId: -1 } : {}),
      };
      if (operation.kind === "normal") {
        await streamChoice(gameId, operation.optionIndex, callbacks, options);
      } else {
        await streamCustomChoice(gameId, operation.customText, callbacks, options);
      }
      if (!isLive()) return;
      if (errorHandlingPromise) await errorHandlingPromise;
      if (!isLive() || streamCompleted || errorHandled) return;
      await dispatchError(new Error("Choice stream ended without complete event"));
    } catch (error) {
      if (!isLive() || isAbortError(error) || streamCompleted) return;
      await dispatchError(error);
    }
  };

  const handleChoice = (optionIndex: number, isRetry = false, origin?: "sleep") =>
    startChoice({ kind: "normal", optionIndex, isRetry, origin });

  const handleCustomChoice = (customText: string) =>
    startChoice({ kind: "custom", customText });

  const recoverChoiceGeneration = async (): Promise<void> => {
    if (!gameId || !recoveryTargetRef.current) return;
    setLoadingOperation("choice");
    watchdogCleanupRef.current?.();
    const run = beginGameplayRun(runTokenRef, abortRef);
    generatingRef.current = true;
    setPhase("choosing");
    await reconcileChoiceTarget(recoveryTargetRef.current, run);
  };

  return { handleChoice, handleCustomChoice, recoverChoiceGeneration };
}
