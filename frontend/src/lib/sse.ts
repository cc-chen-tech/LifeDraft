/**
 * Server-Sent Events (SSE) streaming utilities
 */

import { reportDiagnostic } from './remote-log';
import { QUOTA_EXHAUSTED, quotaExhausted } from './membership';
import { storyBranchHeaders } from './storySource';
import type { components } from '@/types/api-generated';

export type ConnectionStatus = "connecting" | "connected" | "reconnecting" | "error" | null;
export type StreamActivityKind = "status" | "story" | "complete" | "error";

export interface GenerationFailurePayload {
  message: string;
  error?: string;
  code?: string;
  summary?: string;
  detail?: string;
  retryable?: boolean;
  attempts_used?: number;
  quality_level?: string;
  operation_id?: string;
}

export interface StreamStatusPayload {
  phase: string;
  heartbeat?: boolean;
  cached_count?: number;
  message?: string;
  attempt?: number;
  max_attempts?: number;
  quality_level?: string;
  operation_id?: string;
  requested_intent?: "ensure_current" | "replace_current";
  resolved_mode?: "return_existing" | "generate_missing" | "replace_current";
}

export interface StreamCallbacks {
  onStory?: (text: string) => void;
  onChunk?: (chunk: string) => void;
  onEventId?: (eventId: number) => void;
  onStatus?: (status: StreamStatusPayload) => void;
  onComplete?: (data: Record<string, unknown>) => void;
  onError?: (error: Error | GenerationFailurePayload) => void;
  onConnectionStatus?: (status: ConnectionStatus) => void;
  onReconnecting?: (attempt: number, maxRetries: number) => void;
  onActivity?: (kind: StreamActivityKind) => void;
}

export function parseSSEStream(reader: ReadableStreamDefaultReader<Uint8Array>, callbacks: StreamCallbacks, diagnostic: { gameId?: number; operationId?: string; requestId?: string } = {}): Promise<void> {
  const decoder = new TextDecoder();
  let buffer = '';
  let currentEventType: string | null = null;
  let completeData: Record<string, unknown> | null = null;
  let isCompleteReceived = false;
  let isErrorReceived = false;
  let isResolved = false;
  let pendingEventId: number | null = null;
  let completeActivityEmitted = false;
  let errorActivityEmitted = false;

  const emitCompleteActivity = () => {
    if (completeActivityEmitted) return;
    completeActivityEmitted = true;
    callbacks.onActivity?.("complete");
  };

  const emitErrorActivity = () => {
    if (errorActivityEmitted) return;
    errorActivityEmitted = true;
    callbacks.onActivity?.("error");
  };

  return new Promise((resolve, reject) => {
    function safeResolve() {
      if (!isResolved) {
        isResolved = true;
        resolve();
      }
    }

    function pump(): Promise<void> {
      return reader!.read().then(({ done, value }) => {
        if (done) {
          // Stream ended - use the last complete event data if received
          console.log('[SSE] Stream ended, isCompleteReceived:', isCompleteReceived, 'completeData keys:', Object.keys(completeData || {}));
          if (isErrorReceived) {
            safeResolve();
          } else if (isCompleteReceived && completeData) {
            callbacks.onComplete?.(completeData);
          } else if (!isCompleteReceived) {
            reportDiagnostic('sse_incomplete', { ...diagnostic, phase: 'stream' });
            const error = new Error('Stream ended without complete event');
            callbacks.onError?.(error);
            reject(error);
            return;
          }
          safeResolve();
          return;
        }

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';

        for (const line of lines) {
          const trimmed = line.trim();
          if (trimmed.startsWith('id: ')) {
            const eventId = Number.parseInt(trimmed.slice(4), 10);
            pendingEventId = Number.isFinite(eventId) ? eventId : null;
            continue;
          }
          // Parse event type from event: line
          if (trimmed.startsWith('event: ')) {
            currentEventType = trimmed.slice(7);
            continue;
          }
          if (trimmed.startsWith('data: ')) {
            const data = line.trimStart().slice(6).replace(/\r$/, '');
            if (data.trim() === '[DONE]') {
              // [DONE] marker - resolve with any stored complete data
              if (!isResolved) {
                if (isErrorReceived) {
                  safeResolve();
                  return;
                }
                emitCompleteActivity();
                if (completeData) {
                  callbacks.onComplete?.(completeData);
                } else {
                  callbacks.onComplete?.({});
                }
                safeResolve();
              }
              return;
            }
            if (isErrorReceived || isCompleteReceived) {
              currentEventType = null;
              pendingEventId = null;
              continue;
            }
            let parsed: unknown;
            try {
              parsed = JSON.parse(data);
            } catch {
              // If not JSON, treat as plain text chunk (for story)
              if (data && currentEventType !== 'complete') {
                callbacks.onActivity?.("story");
                callbacks.onChunk?.(data);
                callbacks.onStory?.(data);
              }
              parsed = undefined;
            }

            if (parsed !== undefined) {
              const parsedRecord = parsed !== null && typeof parsed === 'object'
                ? parsed as Record<string, unknown>
                : null;
              // Handle complete event (either from event: line or type field in data)
              if (
                currentEventType === 'complete' ||
                parsedRecord?.type === 'complete' ||
                parsedRecord?.event === 'complete'
              ) {
                const completePayload = parsedRecord?.data ?? parsed;
                const parsedComplete = completePayload !== null && typeof completePayload === 'object'
                  ? completePayload as Record<string, unknown>
                  : {};
                completeData = parsedComplete;
                isCompleteReceived = true;
                emitCompleteActivity();
                console.log('[SSE] Complete event received, data keys:', Object.keys(completeData || {}));
                currentEventType = null;
                // Callback failures are transport failures, not JSON parse failures.
                callbacks.onComplete?.(parsedComplete);
                safeResolve();
                void reader.cancel().catch(() => undefined);
                return;
              }

              // ★ Handle error events from backend
              if (
                currentEventType === 'error' ||
                parsedRecord?.type === 'error' ||
                parsedRecord?.event === 'error'
              ) {
                const rawError = parsedRecord?.summary ?? parsedRecord?.error ?? parsedRecord?.message;
                const errorMsg = typeof rawError === 'string' ? rawError : 'Unknown server error';
                reportDiagnostic(typeof parsedRecord?.code === 'string' ? parsedRecord.code : 'sse_generation_failed', { ...diagnostic, phase: 'generation', operationId: typeof parsedRecord?.operation_id === 'string' ? parsedRecord.operation_id : diagnostic.operationId });
                isErrorReceived = true;
                emitErrorActivity();
                callbacks.onError?.(
                  parsedRecord
                    ? { ...parsedRecord, message: errorMsg } as GenerationFailurePayload
                    : { message: errorMsg }
                );
                currentEventType = null;
                pendingEventId = null;
                void reader.cancel().catch(() => undefined);
                safeResolve();
                return;
              }

              // Handle status updates (support both formats: {type: "status", status: {...}} and {phase: "..."})
              if (currentEventType === 'status' || parsedRecord?.type === 'status') {
                const rawStatus = parsedRecord?.status ?? parsedRecord;
                const statusData = rawStatus !== null && typeof rawStatus === 'object'
                  ? rawStatus as StreamStatusPayload
                  : { phase: '' };
                callbacks.onActivity?.("status");
                // A keepalive extends the connection, never the story state.
                // Older servers can repeat a numbered retry as a heartbeat.
                if (statusData.heartbeat !== true) callbacks.onStatus?.(statusData);
                currentEventType = null;
                // P-修复：status 事件也会消费掉前面 id: 行的 event id，
                // 必须在此重置，否则下一个 data 行会带出陈旧 id 污染重连游标。
                pendingEventId = null;
                continue;
              }

              // Handle story chunks
              // 如果是字符串，直接使用；如果是对象，尝试提取内容字段
              const chunk = typeof parsed === 'string'
                ? parsed
                : [
                    parsedRecord?.content,
                    parsedRecord?.text,
                    parsedRecord?.chunk,
                    parsedRecord?.story,
                  ].find((value): value is string => typeof value === 'string');
              if (chunk) {
                callbacks.onActivity?.("story");
                callbacks.onChunk?.(chunk);
                callbacks.onStory?.(chunk);
              }
            }
            if (pendingEventId !== null) {
              callbacks.onEventId?.(pendingEventId);
              pendingEventId = null;
            }
            // Reset event type after processing data line
            currentEventType = null;
          }
        }

        return pump();
      }).catch((error) => {
        if (error?.name !== 'AbortError') reportDiagnostic('sse_read_failed', { ...diagnostic, phase: 'stream' });
        callbacks.onError?.(error);
        reject(error);
      });
    }

    pump();
  });
}

async function sleep(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    throw new DOMException('The operation was aborted.', 'AbortError');
  }

  await new Promise<void>((resolve, reject) => {
    const timeoutId = setTimeout(resolve, ms);
    signal?.addEventListener(
      'abort',
      () => {
        clearTimeout(timeoutId);
        reject(new DOMException('The operation was aborted.', 'AbortError'));
      },
      { once: true }
    );
  });
}

function shouldRetrySSEResponse(status: number): boolean {
  return status === 502 || status === 504 || status >= 500;
}

export function createSSEOperationId(): string {
  return globalThis.crypto?.randomUUID?.() ?? `sse-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

interface ReplacementReplay {
  operationId?: string;
  sourceDigest?: string;
  lastEventId?: number;
  beforeReplay?: () => Promise<void>;
}

async function fetchSSEWithRetry(
  input: RequestInfo | URL,
  init: RequestInit,
  callbacks: StreamCallbacks,
  maxRetries = 3,
  replacement?: ReplacementReplay,
): Promise<Response> {
  let lastError: Error | null = null;
  const operationId = replacement?.operationId ?? createSSEOperationId();
  init = { ...init, headers: { ...init.headers, 'X-Operation-ID': operationId } };
  const match = String(input).match(/\/games\/(\d+)/);
  const gameId = match ? Number(match[1]) : undefined;

  for (let attempt = 0; attempt < maxRetries; attempt++) {
    // Even a lost response header may follow a committed replacement.
    // Only reconnect to that operation, never submit a fresh replacement.
    if (replacement && (attempt > 0 || replacement.lastEventId !== undefined) && !init.signal?.aborted) {
      await replacement.beforeReplay?.();
      init.headers = { ...init.headers, 'Last-Event-ID': String(replacement.lastEventId ?? -1) };
    }
    if (init.signal?.aborted) {
      throw new DOMException('The operation was aborted.', 'AbortError');
    }

    try {
      const response = await fetch(input, init);
      if (response.status === 402) {
        const body = await response.json().catch(() => null);
        if (body?.detail?.code === QUOTA_EXHAUSTED) {
          throw Object.assign(new Error(body.detail.message), { code: QUOTA_EXHAUSTED });
        }
      }
      if (response.ok || !shouldRetrySSEResponse(response.status) || attempt === maxRetries - 1) {
        if (!response.ok) reportDiagnostic('sse_http_failed', { operationId, gameId, phase: 'transport', httpStatus: response.status, attempt: attempt + 1 });
        return response;
      }

      lastError = new Error(`HTTP error! status: ${response.status}`);
      callbacks.onConnectionStatus?.('reconnecting');
      callbacks.onReconnecting?.(attempt + 1, maxRetries);
    } catch (error) {
      if (quotaExhausted(error)) throw error;
      if (init.signal?.aborted || (error instanceof Error && error.name === 'AbortError')) {
        throw error;
      }

      lastError = error instanceof Error ? error : new Error(String(error));
      if (attempt === maxRetries - 1) {
        reportDiagnostic('sse_network_failed', { operationId, gameId, phase: 'transport', attempt: attempt + 1 });
        throw lastError;
      }

      callbacks.onConnectionStatus?.('reconnecting');
      callbacks.onReconnecting?.(attempt + 1, maxRetries);
    }

    await sleep(Math.pow(2, attempt) * 1000, init.signal || undefined);
  }

  throw lastError || new Error('SSE retry exhausted');
}

interface ChoiceStreamOptions {
  sleepMode?: boolean;
  signal?: AbortSignal;
  sourceDigest?: string;
  eventId?: string;
  revision?: number;
  saveBranch?: string;
  lastEventId?: number;
}

function choiceHeaders(options?: ChoiceStreamOptions) {
  return {
    'Content-Type': 'application/json',
    ...storyBranchHeaders(options?.saveBranch, options?.sourceDigest),
    ...(options?.lastEventId === undefined ? {} : { 'Last-Event-ID': String(options.lastEventId) }),
  };
}

export async function streamChoice(
  gameId: number,
  choiceIndex: number,
  callbacks: StreamCallbacks,
  options?: ChoiceStreamOptions
): Promise<void> {
  const response = await fetchSSEWithRetry(`/api/games/${gameId}/choice`, {
    method: 'POST',
    headers: choiceHeaders(options),
    credentials: 'include',
    body: JSON.stringify({
      option_index: choiceIndex,
      ...(options?.sleepMode ? { sleep_mode: true } : {}),
      event_id: options?.eventId,
      revision: options?.revision,
    }),
    signal: options?.signal,
  }, callbacks, 1);

  if (!response.ok) {
    // A denied replay cannot tell us whether the original request committed.
    if (response.status === 403 && options?.sleepMode && options.lastEventId === undefined) {
      const body = await response.json().catch(() => null);
      if (body?.detail?.code === 'SLEEP_MODE_UNAVAILABLE') {
        throw Object.assign(new Error('Sleep mode unavailable'), { code: body.detail.code });
      }
    }
    throw new Error(`HTTP error! status: ${response.status}`);
  }

  const reader = response.body?.getReader();
  if (!reader) {
    throw new Error('No response body');
  }

  return parseSSEStream(reader, callbacks, { gameId, operationId: response.headers?.get('X-Operation-ID') ?? undefined, requestId: response.headers?.get('X-Request-ID') ?? undefined });
}

export async function streamCustomChoice(
  gameId: number,
  customChoice: string,
  callbacks: StreamCallbacks,
  options?: ChoiceStreamOptions
): Promise<void> {
  const response = await fetchSSEWithRetry(`/api/games/${gameId}/custom-choice`, {
    method: 'POST',
    headers: choiceHeaders(options),
    credentials: 'include',
    body: JSON.stringify({
      custom_text: customChoice,
      event_id: options?.eventId,
      revision: options?.revision,
    }),
    signal: options?.signal,
  }, callbacks, 1);

  if (!response.ok) {
    throw new Error(`HTTP error! status: ${response.status}`);
  }

  const reader = response.body?.getReader();
  if (!reader) {
    throw new Error('No response body');
  }

  return parseSSEStream(reader, callbacks, { gameId, operationId: response.headers?.get('X-Operation-ID') ?? undefined, requestId: response.headers?.get('X-Request-ID') ?? undefined });
}

export async function streamGameEvent(
  gameId: number,
  callbacks: StreamCallbacks,
  options?: { signal?: AbortSignal; lastEventId?: number }
): Promise<void> {
  const headers = options?.lastEventId === undefined
    ? undefined
    : { 'Last-Event-ID': String(options.lastEventId) };
  const response = await fetchSSEWithRetry(`/api/games/${gameId}/event`, {
    method: 'GET',
    credentials: 'include',
    headers,
    signal: options?.signal,
  }, callbacks);

  if (!response.ok) {
    throw new Error(`HTTP error! status: ${response.status}`);
  }

  const reader = response.body?.getReader();
  if (!reader) {
    throw new Error('No response body');
  }

  return parseSSEStream(reader, callbacks, { gameId, operationId: response.headers?.get('X-Operation-ID') ?? undefined, requestId: response.headers?.get('X-Request-ID') ?? undefined });
}

export async function streamRegenerate(
  gameId: number,
  callbacks: StreamCallbacks,
  options?: ReplacementReplay & {
    story_context?: string;
    adjustment?: string;
    signal?: AbortSignal;
  }
): Promise<void> {
  const response = await fetchSSEWithRetry(`/api/games/${gameId}/regenerate-stream`, {
    method: 'GET',
    credentials: 'include',
    signal: options?.signal,
    headers: options?.sourceDigest ? { 'X-Story-Source-SHA256': options.sourceDigest } : undefined,
  }, callbacks, 3, options ?? {});

  if (!response.ok) {
    throw new Error(`HTTP error! status: ${response.status}`);
  }

  const reader = response.body?.getReader();
  if (!reader) {
    throw new Error('No response body');
  }

  return parseSSEStream(reader, callbacks, { gameId, operationId: response.headers?.get('X-Operation-ID') ?? undefined, requestId: response.headers?.get('X-Request-ID') ?? undefined });
}

interface RewriteCallbacks {
  onStory: (text: string) => void;
  onStatus: (status: { phase: string }) => void;
  onComplete: (data: unknown) => void;
  onError?: (error: Error) => void;
  onConnectionStatus?: (status: ConnectionStatus) => void;
  onReconnecting?: (attempt: number, maxRetries: number) => void;
}

export async function streamRewrite(
  gameId: number,
  storyContext: string,
  instruction: string,
  segmentToReplace: string,
  language: "zh" | "en",
  callbacks: RewriteCallbacks,
  options?: { signal?: AbortSignal; eventId?: string; revision?: number; requestId?: string; saveBranch?: string }
): Promise<{ completed: boolean; error?: Error }> {
  const request: components["schemas"]["RewriteStoryRequest"] = {
    full_story: storyContext,
    segment_to_replace: segmentToReplace,
    user_instruction: instruction,
    language,
    event_id: options?.eventId,
    revision: options?.revision,
    request_id: options?.requestId,
  };
  const response = await fetchSSEWithRetry(`/api/games/${gameId}/rewrite-stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...storyBranchHeaders(options?.saveBranch) },
    credentials: 'include',
    body: JSON.stringify(request),
    signal: options?.signal,
  }, {
    onConnectionStatus: callbacks.onConnectionStatus,
    onReconnecting: callbacks.onReconnecting,
  });

  if (!response.ok) throw new Error(`HTTP error! status: ${response.status}`);
  const reader = response.body?.getReader();
  if (!reader) throw new Error('No response body');

  let completed = false;
  let error: Error | undefined;
  try {
    await parseSSEStream(reader, {
      ...callbacks,
      onComplete: data => {
        // [DONE] or an empty body only closes the transport.
        const story = data.new_story || data.rewritten_story;
        if (typeof story !== "string" || !story.trim()) return;
        callbacks.onComplete(data);
        completed = true;
      },
      onError: failure => {
        error = failure instanceof Error ? failure : new Error(failure.message);
      },
    }, { gameId });
  } catch (cause) {
    error ??= cause instanceof Error ? cause : new Error("改写未完成，请重试");
  }
  if (error) callbacks.onError?.(error);
  return { completed, error };
}

/**
 * Stream opening story generation
 */
export async function streamOpeningStory(
  characterSettings: Record<string, unknown>,
  playerName: string,
  lifeVision: string,
  language: string,
  callbacks: {
    onStory?: (text: string) => void;
    onComplete?: (data: unknown) => void;
    onError?: (error: { message: string }) => void;
  },
  options?: { signal?: AbortSignal; enableReconnect?: boolean }
): Promise<void> {
  const response = await fetchSSEWithRetry('/api/character/opening-story', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
    body: JSON.stringify({
      character_settings: characterSettings,
      player_name: playerName,
      life_vision: lifeVision,
      language: language,
    }),
    signal: options?.signal,
  }, {});

  if (!response.ok) {
    throw new Error(`HTTP error! status: ${response.status}`);
  }

  const reader = response.body?.getReader();
  if (!reader) {
    throw new Error('No response body');
  }

  let streamedText = '';
  return parseSSEStream(reader, {
    onStory: (text) => {
      streamedText += text;
      callbacks.onStory?.(text);
    },
    onComplete: (data) => {
      const fullStory = typeof data.full_story === 'string' ? data.full_story : '';
      if (!streamedText.trim() && !fullStory.trim()) {
        throw new Error('Opening story stream completed without story text');
      }
      callbacks.onComplete?.(data);
    },
    onError: (error) => callbacks.onError?.({ message: error.message || 'Stream error' }),
  });
}
