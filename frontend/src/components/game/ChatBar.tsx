"use client";

import { useState, useRef, useEffect, useCallback } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet";
import { cn } from "@/lib/utils";
import { LengthIndicator } from "@/components/ui/length-indicator";
import { FeedbackNotice, FormField, Surface } from "@/components/story101";
import { INPUT_LIMITS } from "@/types/input-limits.generated";
import { isWithinInputLimit } from "@/lib/inputLimits";
import { api, type LifeSummaryProgress } from "@/lib/api";
import { hasReadableOptions, storySourceDigest } from "@/lib/storySource";
import { streamRewrite } from "@/lib/sse";
import { useGameStore } from "@/stores/useGameStore";
import type { CurrentEventData, EventOption, StoryDeliveryNotice } from "@/lib/types";
import { resolveDailyTransitionLanguage } from "@/lib/dailyTransition";
import { StoryEditRange, selectionError } from "./StoryEditRange";
import { LifeSummaryPanel, type LifeSummaryData } from "./LifeSummaryPanel";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  MessageCircle,
  X,
  Send,
  Loader2,
  Pencil,
  RotateCcw,
  Save,
  Trash2,
  FileText,
  Check,
} from "lucide-react";

interface ChatMessage {
  role: "user" | "assistant";
  content: string;
}

function normalizeSummaryWeek(value: number | undefined, fallback: number): number {
  const num = Math.trunc(Number(value));
  if (!Number.isFinite(num) || Number.isNaN(num) || num <= 0) {
    return fallback;
  }
  return num;
}

function normalizeSummaryWeeks(startWeek: number | undefined, endWeek: number | undefined): {
  startWeek: number;
  endWeek: number;
} {
  const normalizedStart = normalizeSummaryWeek(startWeek, 1);
  const normalizedEnd = normalizeSummaryWeek(endWeek, normalizedStart);

  return {
    startWeek: normalizedStart,
    endWeek: Math.max(normalizedStart, normalizedEnd),
  };
}

function getRewriteProgressMessage(status: { phase?: string; message?: string }): string {
  const message = status.message?.trim();
  if (message) return message;

  switch (status.phase) {
    case "analyzing":
      return "正在理解改写要求";
    case "rewriting":
      return "正在生成改写文本";
    case "validating":
      return "正在检查故事一致性";
    case "finalizing":
      return "正在整理改写结果";
    default:
      return "正在改写中...";
  }
}

interface ChatBarProps {
  gameId: number | null;
  onSave?: () => void;
  onRegenerate?: () => void;
  storyText?: string;
  onRewriteComplete?: (newStory: string, event?: {
    event_id?: string;
    revision?: number;
    story_date?: string;
    options?: EventOption[];
    delivery_notice?: StoryDeliveryNotice | null;
  }) => void;
  isSaving?: boolean;
  isStoryBusy?: boolean;
  isViewingHistory?: boolean;  // ★ 是否在历史回顾模式
  showLauncher?: boolean;
  command?: ChatBarCommand | null;
  onCommandHandled?: (id: number) => void;
  onSurfaceOpenChange?: (open: boolean) => void;
  isDailyTimeline?: boolean;
  className?: string;
}

export type ChatBarAction = "chat" | "rewrite" | "summary" | "close";

export interface ChatBarCommand {
  id: number;
  action: ChatBarAction;
}

/**
 * ChatBar — 底部固定剧情助手 chat bar
 * - 收起态：小圆按钮
 * - 展开态：快捷操作 + 聊天消息 + 输入框
 * - Mobile-first sticky bottom
 */
export function ChatBar({
  gameId,
  onSave,
  onRegenerate,
  storyText = "",
  onRewriteComplete,
  isSaving = false,
  isStoryBusy = false,
  isViewingHistory = false,
  showLauncher = true,
  command = null,
  onCommandHandled,
  onSurfaceOpenChange,
  isDailyTimeline = false,
  className,
}: ChatBarProps) {
  const [isExpanded, setIsExpanded] = useState(false);
  const [isRewriteOpen, setIsRewriteOpen] = useState(false);
  const [rewriteInstruction, setRewriteInstruction] = useState("");
  const [rewriteSelection, setRewriteSelection] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const [chatHistory, setChatHistory] = useState<ChatMessage[]>([]);
  const [isSummaryOpen, setIsSummaryOpen] = useState(false);
  const [lifeSummary, setLifeSummary] = useState<LifeSummaryData | null>(null);
  const [lifeSummaryError, setLifeSummaryError] = useState<{
    message: string;
    action: "reload" | "retry";
  } | null>(null);
  const [isSending, setIsSending] = useState(false);
  const [summaryProgress, setSummaryProgress] = useState<LifeSummaryProgress | null>(null);
  const summaryRequest = useRef<AbortController | null>(null);
  const sessionId = useGameStore(state => state.sessionId);
  const summaryBranch = useGameStore(state =>
    (state.currentEvent ? state.currentEvent.save_branch : state.playerState?.save_branch) ?? "original"
  );
  const summaryEventId = useGameStore(state => state.currentEvent?.event_id);
  const summaryDate = useGameStore(state => state.currentEvent?.story_date);
  const [isGeneratingSummary, setIsGeneratingSummary] = useState(false);
  const [isRewriting, setIsRewriting] = useState(false);
  const [rewriteProgressMessage, setRewriteProgressMessage] = useState("");
  const [rewriteToast, setRewriteToast] = useState<{
    type: "success" | "error" | "loading";
    message: string;
  } | null>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  const chatEndRef = useRef<HTMLDivElement>(null);
  const rewriteAbortRef = useRef<AbortController | null>(null);
  const rewriteRequestRef = useRef<{ key: string; id: string } | null>(null);
  const rewriteSourceRef = useRef<{
    gameId: number | null;
    storyText: string;
    eventId?: string;
    revision?: number;
    storyDate?: string;
    saveBranch?: string;
    digest?: string;
    language: "zh" | "en";
    hasEvent: boolean;
  } | null>(null);
  const handledCommandIdRef = useRef<number | null>(null);
  const surfaceReturnFocusRef = useRef<HTMLElement | null>(null);
  const reportedSurfaceOpenRef = useRef(false);

  const fullStoryOverLimit = !isWithinInputLimit(
    storyText,
    INPUT_LIMITS.fullStory,
  );
  const rewriteDisabled =
    isViewingHistory ||
    isStoryBusy ||
    !storyText.trim() ||
    fullStoryOverLimit;

  const openRewrite = useCallback(() => {
    const { currentEvent, playerState } = useGameStore.getState();
    const source = {
      gameId, storyText, eventId: currentEvent?.event_id, revision: currentEvent?.revision,
      storyDate: currentEvent?.story_date,
      saveBranch: currentEvent?.save_branch,
      digest: currentEvent && hasReadableOptions(currentEvent.options) ? storySourceDigest(currentEvent) : undefined,
      language: resolveDailyTransitionLanguage(playerState),
      hasEvent: Boolean(currentEvent),
    };
    if (JSON.stringify(source) !== JSON.stringify(rewriteSourceRef.current)) {
      setRewriteInstruction("");
      setRewriteSelection(null);
      setRewriteToast(null);
      rewriteRequestRef.current = null;
    }
    rewriteSourceRef.current = source;
    setIsRewriteOpen(true);
  }, [gameId, storyText]);

  const captureSurfaceReturnFocus = useCallback(() => {
    const activeElement = document.activeElement;
    if (
      activeElement instanceof HTMLElement &&
      activeElement !== document.body
    ) {
      surfaceReturnFocusRef.current = activeElement;
    }
  }, []);

  const reportUnifiedSurfaceOpen = useCallback(
    (open: boolean) => {
      if (showLauncher || reportedSurfaceOpenRef.current === open) return;
      reportedSurfaceOpenRef.current = open;
      onSurfaceOpenChange?.(open);
    },
    [onSurfaceOpenChange, showLauncher],
  );

  const restoreSurfaceFocus = useCallback(() => {
    const returnTarget = surfaceReturnFocusRef.current;
    surfaceReturnFocusRef.current = null;
    queueMicrotask(() => returnTarget?.focus());
  }, []);

  const closeAssistantSurfaces = useCallback(() => {
    if (!showLauncher && isRewriting) {
      setIsExpanded(false);
      setIsSummaryOpen(false);
      return;
    }

    const activeElement = document.activeElement;
    const focusIsInsideAssistantSurface =
      activeElement instanceof HTMLElement &&
      [
        document.querySelector('[data-testid="chat-bar-panel"]'),
        document.querySelector('[data-testid="inline-rewrite-sheet"]'),
        document.querySelector('[data-testid="life-summary-panel"]'),
      ].some((surface) => surface?.contains(activeElement));
    const shouldRestoreFocus =
      !showLauncher &&
      focusIsInsideAssistantSurface &&
      Boolean(surfaceReturnFocusRef.current);

    if (!shouldRestoreFocus) {
      surfaceReturnFocusRef.current = null;
    }
    setIsExpanded(false);
    setIsRewriteOpen(false);
    setIsSummaryOpen(false);
    if (shouldRestoreFocus) restoreSurfaceFocus();
  }, [isRewriting, restoreSurfaceFocus, showLauncher]);

  const unifiedSurfaceOpen =
    !showLauncher && (isExpanded || isRewriteOpen || isSummaryOpen);

  useEffect(() => {
    reportUnifiedSurfaceOpen(unifiedSurfaceOpen);
  }, [reportUnifiedSurfaceOpen, unifiedSurfaceOpen]);

  useEffect(
    () => () => {
      if (!reportedSurfaceOpenRef.current) return;
      reportedSurfaceOpenRef.current = false;
      onSurfaceOpenChange?.(false);
    },
    [onSurfaceOpenChange],
  );

  useEffect(() => {
    if (isExpanded && inputRef.current) {
      inputRef.current.focus();
    }
  }, [isExpanded]);

  // Auto-scroll to bottom when new messages appear
  useEffect(() => {
    chatEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [chatHistory]);

  useEffect(() => {
    if (!isStoryBusy && !isViewingHistory) return;

    closeAssistantSurfaces();
  }, [closeAssistantSurfaces, isStoryBusy, isViewingHistory]);

  // Closing the panel keeps the current request available. Leaving its save or
  // chapter detaches the poller and invalidates even a late, non-abortable reply.
  useEffect(() => {
    setIsSummaryOpen(false);
    setLifeSummary(null);
    setLifeSummaryError(null);
    setIsGeneratingSummary(false);
    setSummaryProgress(null);
    return () => {
      summaryRequest.current?.abort();
      summaryRequest.current = null;
    };
  }, [gameId, sessionId, summaryBranch, summaryEventId, summaryDate, storyText]);

  const handleGenerateSummary = useCallback(async () => {
    if (!gameId || isStoryBusy) return;

    reportUnifiedSurfaceOpen(true);
    setIsSummaryOpen(true);
    if (summaryRequest.current) return;
    const request = new AbortController();
    summaryRequest.current = request;
    setSummaryProgress(null);
    setLifeSummary(null);

    setLifeSummaryError(null);
    setIsGeneratingSummary(true);
    
    try {
      const result = await api.gameplay.generateSummary(gameId, { weeks: null }, {
        saveBranch: summaryBranch,
        signal: request.signal,
        onProgress: (progress) => {
          if (!request.signal.aborted) setSummaryProgress(progress);
        },
      });
      if (request.signal.aborted) return;
      const summaryData = result as { summary_text?: string; summary?: string; start_week?: number; end_week?: number };
      const summaryText = summaryData.summary_text || summaryData.summary || "暂无总结内容";
      const { startWeek, endWeek } = normalizeSummaryWeeks(
        summaryData.start_week,
        summaryData.end_week
      );

      setLifeSummary({ text: summaryText, startWeek, endWeek });
    } catch (err) {
      if (request.signal.aborted) return;
      console.error("Generate summary failed:", err);
      const detail = err instanceof Error ? err.message : "";
      if (detail === "stale_life_summary" || detail === "life_summary_not_found") {
        const reason = detail === "stale_life_summary" ? "存档进度已更新" : "总结任务已失效";
        setLifeSummaryError({ message: reason + "，请重新读取存档后再生成总结。", action: "reload" });
      } else {
        setLifeSummaryError({ message: "生成总结时出了点问题，请稍后再试。", action: "retry" });
      }
    } finally {
      if (summaryRequest.current === request) {
        summaryRequest.current = null;
        setIsGeneratingSummary(false);
      }
    }
  }, [gameId, isStoryBusy, reportUnifiedSurfaceOpen, summaryBranch]);

  useEffect(() => {
    if (!command || handledCommandIdRef.current === command.id) return;

    handledCommandIdRef.current = command.id;
    onCommandHandled?.(command.id);
    if (command.action === "close") {
      closeAssistantSurfaces();
      return;
    }

    if (isStoryBusy || isViewingHistory) return;
    if (command.action === "rewrite" && rewriteDisabled) return;

    reportUnifiedSurfaceOpen(true);
    captureSurfaceReturnFocus();

    if (command.action === "chat") {
      setIsRewriteOpen(false);
      setIsSummaryOpen(false);
      setIsExpanded(true);
      return;
    }

    setIsExpanded(false);
    if (command.action === "rewrite") {
      setIsSummaryOpen(false);
      openRewrite();
      return;
    }

    setIsRewriteOpen(false);
    void handleGenerateSummary();
  }, [
    captureSurfaceReturnFocus,
    closeAssistantSurfaces,
    command,
    onCommandHandled,
    handleGenerateSummary,
    openRewrite,
    isStoryBusy,
    isViewingHistory,
    reportUnifiedSurfaceOpen,
    rewriteDisabled,
  ]);

  const handleSend = useCallback(async () => {
    const text = message.trim();
    if (
      !text ||
      !gameId ||
      isSending ||
      !isWithinInputLimit(text, INPUT_LIMITS.storyDialogue)
    ) return;

    // Add user message
    const userMsg: ChatMessage = { role: "user", content: text };
    setChatHistory((prev) => [...prev, userMsg]);
    setMessage("");
    setIsSending(true);

    const tryChat = async (isRetry = false): Promise<void> => {
      try {
        const result = await api.story.chat(gameId, { message: text });
        const assistantMsg: ChatMessage = {
          role: "assistant",
          content: result.reply || "抱歉，暂时无法回答。",
        };
        setChatHistory((prev) => [...prev, assistantMsg]);
      } catch (err) {
        const error = err as { status?: number; message?: string };
        const errorMsg = String(error.message || "");
        // If session expired (404 or "No active game session"), try to restore and retry once
        const isSessionExpired = error.status === 404 || 
          errorMsg.includes("404") || 
          errorMsg.includes("No active game session");
        
        if (!isRetry && isSessionExpired && useGameStore.getState().gameId === gameId) {
          console.log("[ChatBar] Session expired, attempting to restore...");
          try {
            // A successful read can restore chat without owning the current chapter.
            const restored = await useGameStore.getState().syncState();
            if (!restored || useGameStore.getState().gameId !== gameId) throw err;
            console.log("[ChatBar] Session restored, retrying chat...");
            return tryChat(true);
          } catch (restoreErr) {
            console.error("[ChatBar] Failed to restore session:", restoreErr);
          }
        }
        console.error("Chat failed:", err);
        setChatHistory((prev) => [
          ...prev,
          { role: "assistant", content: "抱歉，出了点问题，请稍后再试。" },
        ]);
      }
    };

    await tryChat();
    setIsSending(false);
    // Re-focus input
    setTimeout(() => inputRef.current?.focus(), 100);
  }, [message, gameId, isSending]);

  const showRewriteToast = useCallback((type: "success" | "error" | "loading", message: string) => {
    setRewriteToast({ type, message });
    if (type !== "loading") {
      setTimeout(() => setRewriteToast(null), 3000);
    }
  }, []);

  useEffect(() => {
    return () => { rewriteAbortRef.current?.abort(); };
  }, [gameId, storyText, isViewingHistory, isStoryBusy]);

  const handleRewrite = useCallback(async (): Promise<void> => {
    const instruction = rewriteInstruction.trim();
    if (
      !instruction || !gameId || rewriteDisabled || isRewriting || rewriteAbortRef.current ||
      !isWithinInputLimit(instruction, INPUT_LIMITS.rewriteInstruction) ||
      selectionError(storyText, rewriteSelection)
    ) return;

    const source = rewriteSourceRef.current;
    const isCurrent = () => {
      const state = useGameStore.getState();
      return source && source.gameId === gameId && source.storyText === storyText &&
        (state.gameId === null || state.gameId === gameId) &&
        Boolean(state.currentEvent) === source.hasEvent &&
        state.currentEvent?.story_date === source.storyDate &&
        state.currentEvent?.save_branch === source.saveBranch &&
        state.currentEvent?.event_id === source.eventId &&
        state.currentEvent?.revision === source.revision &&
        (!source.digest || (state.currentEvent && storySourceDigest(state.currentEvent) === source.digest)) &&
        (!source.eventId || state.storyText === storyText);
    };
    const stale = "故事版本已更新，请刷新后重新选择要改写的内容。";
    if (!source || !isCurrent()) {
      showRewriteToast("error", stale);
      return;
    }

    const controller = new AbortController();
    rewriteAbortRef.current = controller;
    const key = JSON.stringify([source, instruction, rewriteSelection]);
    if (rewriteRequestRef.current?.key !== key) {
      const id = globalThis.crypto?.randomUUID?.() ?? `edit-${Date.now()}-${Math.random().toString(36).slice(2)}`;
      rewriteRequestRef.current = { key, id };
    }
    const requestId = rewriteRequestRef.current.id;
    setIsRewriting(true);
    setRewriteProgressMessage("正在准备改写...");
    showRewriteToast("loading", "正在准备改写...");

    const submitRewrite = () => streamRewrite(
      gameId, storyText, instruction, rewriteSelection ?? "", source.language,
      {
        // Draft chunks may still fail validation or persistence.
        onStory: () => {},
        onStatus: status => {
          if (controller.signal.aborted) return;
          const message = getRewriteProgressMessage(status);
          setRewriteProgressMessage(message);
          showRewriteToast("loading", message);
        },
        onComplete: data => {
          if (controller.signal.aborted) return;
          const payload = data as {
            request_id?: string;
            persisted?: boolean;
            new_story?: string;
            rewritten_story?: string;
            event?: CurrentEventData;
          };
          const story = payload.new_story || payload.rewritten_story;
          const event = payload.event;
          if (
            !isCurrent() || !story || !event || payload.persisted === false ||
            (payload.request_id && payload.request_id !== requestId) ||
            event.event_description !== story ||
            !hasReadableOptions(event.options) || event.options.length < 2 ||
            (source.storyDate && event.story_date !== source.storyDate) ||
            (source.eventId && (event.event_id !== source.eventId ||
              event.revision !== (source.revision ?? 1) + 1))
          ) {
            showRewriteToast("error", stale);
            return;
          }
          onRewriteComplete?.(story, event);
          rewriteSourceRef.current = {
            ...source, storyText: story, eventId: event?.event_id, revision: event?.revision,
            storyDate: event.story_date, hasEvent: true,
            digest: storySourceDigest({ ...event, story, options: event.options, save_branch: source.saveBranch }),
          };
          rewriteRequestRef.current = null;
          setRewriteInstruction("");
          setRewriteSelection(null);
          showRewriteToast("success", "故事已改写");
          if (showLauncher) setIsRewriteOpen(false);
        },
        onReconnecting: (attempt, maxRetries) => {
          if (controller.signal.aborted) return;
          const message = `连接中断，正在重试 ${attempt}/${maxRetries}`;
          setRewriteProgressMessage(message);
          showRewriteToast("loading", message);
        },
      },
      {
        signal: controller.signal,
        eventId: source.eventId,
        saveBranch: source.saveBranch,
        revision: source.eventId ? source.revision ?? 1 : undefined,
        requestId: source.hasEvent ? requestId : undefined,
      },
    );

    try {
      const result = await submitRewrite().catch(async (err: Error) => {
        if (controller.signal.aborted || !/(404|No active game session)/.test(err.message)) throw err;
        showRewriteToast("loading", "恢复会话中...");
        const restored = await useGameStore.getState().syncState();
        if (
          restored !== "applied" || !source.digest || !source.eventId || source.revision === undefined ||
          !isCurrent() || controller.signal.aborted
        ) throw new Error(stale);
        return submitRewrite();
      });
      if (!controller.signal.aborted && !result.completed) {
        showRewriteToast("error", result.error?.message || "改写未完成，请重试");
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        const conflict = error instanceof Error && error.message.includes("status: 409");
        showRewriteToast("error", conflict || !isCurrent() ? stale : "改写失败，请重试");
      }
    } finally {
      if (rewriteAbortRef.current === controller) {
        rewriteAbortRef.current = null;
        setIsRewriting(false);
        setRewriteProgressMessage("");
      }
    }
  }, [
    gameId, isRewriting, onRewriteComplete, rewriteDisabled, rewriteInstruction,
    rewriteSelection, showLauncher, showRewriteToast, storyText,
  ]);

  if (!gameId || isStoryBusy || isViewingHistory) return null;

  const storyBusyTitle = "故事生成完成后可用";
  const storyActionDisabled = isViewingHistory || isStoryBusy;
  const summaryDisabled = isGeneratingSummary || isSending || isStoryBusy;

  const rewriteSheet = (
    <Sheet
      open={isRewriteOpen}
      onOpenChange={(open) => {
        if (!open && !showLauncher && isRewriting) return;
        setIsRewriteOpen(open);
      }}
    >
      <SheetContent
        side="bottom"
        data-testid="inline-rewrite-sheet"
        showCloseButton={false}
        overlayClassName="z-[60]"
        className="z-[61] max-h-[88dvh] gap-0 overflow-y-auto rounded-t-[var(--radius-overlay)] border-[var(--border-default)] bg-[var(--surface-overlay)] p-0"
        onCloseAutoFocus={(event) => {
          if (!showLauncher) {
            event.preventDefault();
            if (surfaceReturnFocusRef.current) restoreSurfaceFocus();
          }
        }}
      >
        <SheetHeader className="border-b border-[var(--border-default)] px-5 py-4 pr-16 text-left">
          <SheetTitle className="text-[var(--text-primary)]">故事调整</SheetTitle>
          <SheetDescription className="text-[var(--text-secondary)]">
            告诉我你希望如何修改这段故事
          </SheetDescription>
        </SheetHeader>
        <Button
          type="button"
          variant="quiet"
          size="icon-touch"
          className="absolute right-3 top-3"
          aria-label="关闭故事调整"
          aria-busy={!showLauncher && isRewriting ? true : undefined}
          disabled={!showLauncher && isRewriting}
          onClick={() => setIsRewriteOpen(false)}
        >
          <X className="h-4 w-4" />
        </Button>

        <div className="space-y-4 px-5 pb-[max(1.25rem,var(--safe-area-inset-bottom))] pt-5">
          <StoryEditRange
            story={storyText}
            selection={rewriteSelection}
            onChange={setRewriteSelection}
            disabled={isRewriting}
          />
          <FormField
            id="story-rewrite-instruction"
            label="改写要求"
            description="说明想保留和调整的部分。"
            error={
              isWithinInputLimit(rewriteInstruction, INPUT_LIMITS.rewriteInstruction)
                ? undefined
                : `改写要求不能超过 ${INPUT_LIMITS.rewriteInstruction} 字`
            }
          >
            {({ describedBy, invalid }) => (
              <>
                <Textarea
                  id="story-rewrite-instruction"
                  value={rewriteInstruction}
                  onChange={(e) => setRewriteInstruction(e.target.value)}
                  placeholder="描述你想要的修改，例如：让场景更温暖、增加对话或调整节奏"
                  surface="filled"
                  controlSize="touch"
                  className="min-h-[120px] text-sm"
                  disabled={isRewriting}
                  aria-invalid={invalid}
                  aria-describedby={[
                    describedBy,
                    "story-rewrite-instruction-count",
                  ].filter(Boolean).join(" ")}
                />
                <LengthIndicator
                  id="story-rewrite-instruction-count"
                  value={rewriteInstruction}
                  limit={INPUT_LIMITS.rewriteInstruction}
                  announce={false}
                />
              </>
            )}
          </FormField>
          <Button
            type="button"
            variant="narrative"
            size="touch"
            onClick={() => handleRewrite()}
            disabled={
              !rewriteInstruction.trim() ||
              isRewriting ||
              rewriteDisabled ||
              Boolean(selectionError(storyText, rewriteSelection)) ||
              !isWithinInputLimit(rewriteInstruction, INPUT_LIMITS.rewriteInstruction)
            }
            className="w-full"
          >
            {isRewriting ? (
              <Loader2 className="w-4 h-4 mr-2 animate-spin" />
            ) : (
              <Pencil className="w-4 h-4 mr-2" />
            )}
            改写故事
          </Button>
          {!showLauncher && rewriteToast && (
            <FeedbackNotice
              tone={
                rewriteToast.type === "success"
                  ? "success"
                  : rewriteToast.type === "loading"
                    ? "info"
                    : "danger"
              }
            >
              <span
                className="flex items-center gap-2"
                data-testid={
                  rewriteToast.type === "loading"
                    ? "rewrite-progress-message"
                    : undefined
                }
              >
                {rewriteToast.type === "success" ? (
                  <Check className="h-4 w-4" />
                ) : rewriteToast.type === "loading" ? (
                  <Loader2 className="h-4 w-4 animate-spin" />
                ) : (
                  <X className="h-4 w-4" />
                )}
                {rewriteToast.type === "loading" && rewriteProgressMessage
                  ? rewriteProgressMessage
                  : rewriteToast.message}
              </span>
            </FeedbackNotice>
          )}
        </div>
      </SheetContent>
    </Sheet>
  );

  const rewriteToastNode = rewriteToast && showLauncher && (
    <div className="play-feedback fixed left-1/2 z-[80] w-[min(28rem,calc(100vw-2rem))] -translate-x-1/2">
      <FeedbackNotice
        tone={
          rewriteToast.type === "success"
            ? "success"
            : rewriteToast.type === "loading"
              ? "info"
              : "danger"
        }
      >
        <span className="flex items-center gap-2">
        {rewriteToast.type === "success" ? (
          <Check className="h-4 w-4" />
        ) : rewriteToast.type === "loading" ? (
          <Loader2 className="h-4 w-4 animate-spin" />
        ) : (
          <X className="h-4 w-4" />
        )}
          <span className="text-sm font-medium">{rewriteToast.message}</span>
        </span>
      </FeedbackNotice>
    </div>
  );

  const lifeSummaryPanel = isSummaryOpen && (
    <LifeSummaryPanel
      summary={lifeSummary}
      isLoading={isGeneratingSummary}
      error={lifeSummaryError?.message ?? null}
      progress={summaryProgress}
      onReload={lifeSummaryError?.action === "reload" ? () => window.location.reload() : undefined}
      onRetry={() => void handleGenerateSummary()}
      onClose={() => {
        setIsSummaryOpen(false);
        if (!showLauncher) restoreSurfaceFocus();
      }}
      className={className}
    />
  );

  if (!isExpanded) {
    if (!showLauncher) {
      return (
        <>
          {rewriteSheet}
          {lifeSummaryPanel}
          {rewriteToastNode}
        </>
      );
    }

    return (
      <>
        <div
          data-testid="chat-bar-launcher"
          className={cn(
            "fixed bottom-4 right-4 z-50 flex flex-wrap justify-end items-center gap-2 pointer-events-none animate-in fade-in duration-200",
            "max-w-[calc(100vw-2rem)]",
            className
          )}
        >
          <Button
            size="sm"
            variant="outline"
            className="h-10 px-3 text-xs shadow-lg bg-card/95 backdrop-blur-sm pointer-events-auto"
            onClick={() => onRegenerate?.()}
            disabled={storyActionDisabled}
            title={
              isStoryBusy
                ? storyBusyTitle
                : isViewingHistory
                ? "历史回顾模式下不可用"
                : "重新生成当前故事"
            }
          >
            <RotateCcw className="w-3 h-3 mr-1" />
            {isDailyTimeline ? "重新生成今天" : "重新生成"}
          </Button>
          <Button
            size="sm"
            variant="outline"
            data-testid="rewrite-button"
            className="h-10 px-3 text-xs shadow-lg bg-card/95 backdrop-blur-sm pointer-events-auto"
            onClick={() => openRewrite()}
            disabled={rewriteDisabled}
            title={
              isStoryBusy
                ? storyBusyTitle
                : isViewingHistory
                ? "历史回顾模式下不可用"
                : !storyText.trim()
                ? "暂无可改写的故事"
                : fullStoryOverLimit
                ? `当前故事超过 ${INPUT_LIMITS.fullStory} 字，无法提交改写`
                : "改写当前故事"
            }
          >
            <Pencil className="w-3 h-3 mr-1" />
            {isDailyTimeline ? "改写今天" : "改写"}
          </Button>
          <Button
            size="sm"
            variant="outline"
            className="h-10 px-3 text-xs shadow-lg bg-card/95 backdrop-blur-sm pointer-events-auto"
            onClick={() => void handleGenerateSummary()}
            disabled={summaryDisabled}
            title={isStoryBusy ? storyBusyTitle : "生成人生总结"}
          >
            {isGeneratingSummary ? (
              <Loader2 className="w-3 h-3 mr-1 animate-spin" />
            ) : (
              <FileText className="w-3 h-3 mr-1" />
            )}
            人生总结
          </Button>
          <Button
            size="icon"
            aria-label="打开聊天"
            className="h-12 w-12 rounded-full shadow-lg bg-primary hover:bg-primary/90 pointer-events-auto"
            onClick={() => setIsExpanded(true)}
          >
            <MessageCircle className="w-5 h-5" />
          </Button>
        </div>
        {rewriteSheet}
        {lifeSummaryPanel}
        {rewriteToastNode}
      </>
    );
  }

  return (
    <Surface asChild variant="overlay">
    <div
      data-testid="chat-bar-panel"
      data-presentation={showLauncher ? "legacy" : "unified"}
      className={cn(
        "fixed left-4 right-4 z-[70] max-w-md p-3 safe-area-pb sm:left-auto sm:w-[min(28rem,calc(100vw-2rem))]",
        showLauncher ? "bottom-4" : "play-chat-surface",
        className
      )}
    >
      {/* Quick actions row */}
      <div className="flex items-center gap-2 mb-2">
        {!showLauncher && (
          <h2 className="text-sm font-medium text-[var(--text-primary)]">
            剧情助手
          </h2>
        )}
        {showLauncher && (
          <>
        <Button
          size="sm"
          variant="outline"
          className="text-xs touch-target"
          onClick={onSave}
          disabled={isSaving}
        >
          {isSaving ? (
            <Loader2 className="w-3 h-3 mr-1 animate-spin" />
          ) : (
            <Save className="w-3 h-3 mr-1" />
          )}
          保存
        </Button>

        <Button
          size="sm"
          variant="outline"
          data-testid="rewrite-button"
          className="text-xs touch-target"
          onClick={() => openRewrite()}
          disabled={rewriteDisabled}
          title={
            isStoryBusy
              ? storyBusyTitle
              : isViewingHistory
              ? "历史回顾模式下不可用"
              : !storyText.trim()
              ? "暂无可改写的故事"
              : fullStoryOverLimit
              ? `当前故事超过 ${INPUT_LIMITS.fullStory} 字，无法提交改写`
              : undefined
          }
        >
          <Pencil className="w-3 h-3 mr-1" />
          {isDailyTimeline ? "改写今天" : "改写"}
        </Button>

        <Button
          size="sm"
          variant="outline"
          className="text-xs touch-target"
          onClick={() => {
            console.log("[ChatBar] Triggering SSE regeneration...");
            onRegenerate?.();
          }}
          disabled={storyActionDisabled}
          title={
            isStoryBusy
              ? storyBusyTitle
              : isViewingHistory
              ? "历史回顾模式下不可用"
              : undefined
          }
        >
          <RotateCcw className="w-3 h-3 mr-1" />
          {isDailyTimeline ? "重新生成今天" : "重新生成"}
        </Button>

        <Button
          size="sm"
          variant="outline"
          className="text-xs touch-target"
          onClick={() => void handleGenerateSummary()}
          disabled={summaryDisabled}
          title={isStoryBusy ? storyBusyTitle : "生成人生总结"}
        >
          {isGeneratingSummary ? (
            <Loader2 className="w-3 h-3 mr-1 animate-spin" />
          ) : (
            <FileText className="w-3 h-3 mr-1" />
          )}
          人生总结
        </Button>
          </>
        )}

        <div className="flex-1" />

        {chatHistory.length > 0 && (
          <Button
            size={showLauncher ? "icon" : "icon-touch"}
            variant={showLauncher ? "ghost" : "quiet"}
            className={cn(showLauncher && "h-8 w-8 text-muted-foreground")}
            onClick={() => setChatHistory([])}
            aria-label="清空对话"
            title="清空对话"
          >
            <Trash2 className="w-3.5 h-3.5" />
          </Button>
        )}

        <Button
          size={showLauncher ? "icon" : "icon-touch"}
          variant={showLauncher ? "ghost" : "quiet"}
          className={cn(showLauncher && "h-8 w-8")}
          onClick={() => {
            setIsExpanded(false);
            if (!showLauncher) restoreSurfaceFocus();
          }}
          aria-label="关闭剧情助手"
          title="关闭剧情助手"
        >
          <X className="w-4 h-4" />
        </Button>
      </div>

      {/* Chat messages */}
      {chatHistory.length > 0 && (
        <div className="max-h-[200px] overflow-y-auto mb-2 space-y-2 px-1">
          {chatHistory.map((msg, i) => (
            <div
              key={i}
              data-slot={showLauncher ? undefined : "chat-message"}
              className={cn(
                "text-sm",
                showLauncher
                  ? "max-w-[85%] rounded-lg px-3 py-2"
                  : "max-w-none rounded-none border-b border-[var(--border-default)] bg-transparent px-0 py-3",
                msg.role === "user"
                  ? showLauncher
                    ? "ml-auto bg-primary/20 text-foreground"
                    : "text-[var(--text-primary)]"
                  : showLauncher
                    ? "bg-secondary text-muted-foreground prose prose-sm prose-invert max-w-none"
                    : "prose-story max-w-none text-[var(--text-secondary)]",
              )}
            >
              {msg.role === "user" ? (
                msg.content
              ) : (
                <ReactMarkdown remarkPlugins={[remarkGfm]}>
                  {msg.content}
                </ReactMarkdown>
              )}
            </div>
          ))}
          {(isSending || isGeneratingSummary) && (
            <div
              className={cn(
                "flex items-center gap-2 text-sm",
                showLauncher
                  ? "max-w-[85%] rounded-lg bg-secondary px-3 py-2 text-muted-foreground"
                  : "max-w-none rounded-none border-b border-[var(--border-default)] bg-transparent px-0 py-3 text-[var(--text-secondary)]",
              )}
            >
              <Loader2 className="w-3 h-3 animate-spin" />
              {isGeneratingSummary ? "正在生成总结..." : "思考中..."}
            </div>
          )}
          <div ref={chatEndRef} />
        </div>
      )}

      {/* Input row */}
      <FormField
        id="story-assistant-question"
        label="剧情助手问题"
        error={
          isWithinInputLimit(message, INPUT_LIMITS.storyDialogue)
            ? undefined
            : `问题不能超过 ${INPUT_LIMITS.storyDialogue} 字`
        }
      >
        {({ describedBy, invalid }) => (
          <>
            <div className="flex gap-2">
              <Input
                id="story-assistant-question"
                ref={inputRef}
                value={message}
                onChange={(e) => setMessage(e.target.value)}
                placeholder="向剧情助手提问..."
                surface={showLauncher ? "default" : "filled"}
                controlSize={showLauncher ? "default" : "touch"}
                className={cn("flex-1 text-sm", showLauncher && "h-10 bg-secondary border-border")}
                disabled={isSending}
                aria-invalid={invalid}
                aria-describedby={[
                  describedBy,
                  "story-assistant-question-count",
                ].filter(Boolean).join(" ")}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !e.nativeEvent.isComposing && message.trim()) {
                    handleSend();
                  }
                }}
              />
              <Button
                type="button"
                size={showLauncher ? "icon" : "icon-touch"}
                variant={showLauncher ? "default" : "narrative"}
                className={cn(showLauncher && "h-10 w-10")}
                disabled={
                  !message.trim() ||
                  isSending ||
                  !isWithinInputLimit(message, INPUT_LIMITS.storyDialogue)
                }
                onClick={handleSend}
                aria-label="发送消息"
                title="发送消息"
              >
                {isSending ? (
                  <Loader2 className="w-4 h-4 animate-spin" />
                ) : (
                  <Send className="w-4 h-4" />
                )}
              </Button>
            </div>
            <LengthIndicator
              id="story-assistant-question-count"
              value={message}
              limit={INPUT_LIMITS.storyDialogue}
              announce={false}
            />
          </>
        )}
      </FormField>
      {rewriteSheet}
      {lifeSummaryPanel}
      {rewriteToastNode}
    </div>
    </Surface>
  );
}
