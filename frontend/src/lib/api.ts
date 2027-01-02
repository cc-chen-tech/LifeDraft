/**
 * API client for the game backend
 */

import type {
  DailyChapterLength,
  GameListItem,
  CurrentEventData,
  GameEvent,
  CharacterSettings,
  StoryOrigin,
  EffectValues,
  StoryVoiceReadingRequest,
  StoryVoiceReadingResponse,
  VoiceReadingProgress,
  VoiceReadingJobResponse,
  VoiceReadingSettingsResponse,
  VoiceReadingSettingsUpdateRequest,
  VoiceUploadConsentRequest,
  VoicePreviewResponse,
  SpeechControls,
  GameStateResponse,
  CollectionImageStatus,
  CollectionResponse,
  OwnedPublicStory,
  PublicStory,
  PublicStoryList,
} from './types';
import type { components } from '@/types/api-generated';
import { resolveApiBase } from './apiBase';
import { type ChoiceSource, choiceSourceDigest, storyBranchHeaders, storySourceDigest } from './storySource';
import { createSSEOperationId } from './sse';
import { reportDiagnostic } from './remote-log';
import { openMembership, QUOTA_EXHAUSTED } from './membership';

const API_BASE = resolveApiBase();
export const LIFE_SUMMARY_REQUEST_TIMEOUT_MS = 30_000;
export const STORY_VOICE_JOB_REQUEST_TIMEOUT_MS = 20_000;
export const CHARACTER_GENERATION_REQUEST_TIMEOUT_MS = 60_000;

export interface PortraitImageGenerationJob {
  job_id: number;
  game_id: number;
  status: 'queued' | 'running' | 'succeeded' | 'failed';
  image_id: number | null;
  attempt_count: number;
  error_code?: string | null;
  error_message?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface PortraitCandidateState {
  batch_id: number;
  job_id: number;
  game_id: number;
  mode: string;
  origin_revision?: number | null;
  status: string;
  completed_count: number;
  selected_image_id: number | null;
  slots: Array<{ slot_index: number; image_id: number | null; status: string; error_code?: string | null }>;
  error_code?: string | null;
  error_message?: string | null;
}

/**
 * 401 重定向防抖：防止并发请求竞态导致多次重定向
 * 一旦触发登出，后续 401 不再重复处理
 */
let isRedirectingTo401 = false;

function handle401Redirect() {
  // 清除 localStorage 中的游戏状态
  localStorage.removeItem('gameId');
  localStorage.removeItem('gameState');

  if (isRedirectingTo401) return; // 已在处理中，只跳过重复跳转
  isRedirectingTo401 = true;

  console.warn('[API] Session expired or invalid, redirecting to home...');
  // 跳转到首页（如果不是已经在首页）
  if (typeof window !== 'undefined' && window.location.pathname !== '/') {
    window.location.href = '/';
  }
  
  // 3 秒后重置标志，允许后续重新触发（以防跳转失败）
  setTimeout(() => { isRedirectingTo401 = false; }, 3000);
}

export function shouldRetryApiResponse(status: number, url: string, attemptIndex: number): boolean {
  if (url.includes('/voice-reading/') || url.includes('/story-video/')) return false;
  if (isCharacterGenerationMutation(url)) return false;
  if (isChoiceMutation(url) || isSnapshotWrite(url) || /^\/games\/\d+\/(?:summary|ending)$/.test(url)) return false;
  if (isImageGenerationMutation(url)) return false;
  if (status === 502 || status === 504) return true;
  // P-修复：只重试可重试的 5xx（500/502/503/504），501 等无意义重试。
  if (status === 500 || status === 503) return true;
  if (status !== 401) return false;
  return attemptIndex === 0;
}

export function shouldRetryApiError(url: string, attemptIndex: number, retries: number): boolean {
  if (url.includes('/voice-reading/') || url.includes('/story-video/')) return false;
  if (isCharacterGenerationMutation(url)) return false;
  if (isChoiceMutation(url) || isSnapshotWrite(url) || /^\/games\/\d+\/(?:summary|ending)$/.test(url)) return false;
  if (isImageGenerationMutation(url)) return false;
  return attemptIndex < retries - 1;
}

// A response can be lost after the snapshot has already become the new head.
function isSnapshotWrite(url: string): boolean {
  return /^\/games\/\d+\/(?:save(?:-point)?|confirm-save-point)\/?(?:\?|$)/.test(url);
}

function isChoiceMutation(url: string): boolean {
  return url.endsWith('/choice-sync') || url.endsWith('/custom-choice-sync');
}

function isCharacterGenerationMutation(url: string): boolean {
  return [
    '/character/story-origin',
    '/character/setting',
    '/character/relationship',
    '/character/relationships-summary',
  ].includes(url);
}

function isImageGenerationMutation(url: string): boolean {
  if (url.includes('/collection/')) {
    return url.includes('/generate-image') || url.includes('/regenerate-image');
  }

  if (!url.includes('/images/')) return false;
  if (url.includes('/images/scene/')) return true;

  return [
    '/images/generate',
    '/images/character/candidates',
    '/images/character/selection',
    '/images/character/generate-async',
    '/images/character/regenerate-async',
    '/images/character/regenerate-fresh-async',
    '/images/player',
    '/images/regenerate',
    '/images/regenerate-fresh',
    '/images/opening-illustration',
    '/images/scene/generate',
    '/images/scene/regenerate',
  ].some((path) => url === path || url.startsWith(`${path}?`) || url.startsWith(`${path}/`));
}

function sleepWithSignal(ms: number, signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) {
    return Promise.reject(new DOMException('The operation was aborted.', 'AbortError'));
  }

  return new Promise<void>((resolve, reject) => {
    const handleAbort = () => {
      clearTimeout(timeoutId);
      reject(new DOMException('The operation was aborted.', 'AbortError'));
    };
    const timeoutId = setTimeout(() => {
      signal?.removeEventListener('abort', handleAbort);
      resolve();
    }, ms);
    signal?.addEventListener('abort', handleAbort, { once: true });
  });
}

/**
 * L-03: Fetch with retry mechanism for transient failures
 * Implements exponential backoff for server errors (5xx)
 */
async function fetchWithRetry(
  url: string, 
  options: RequestInit & { timeout?: number }, 
  retries = 3
): Promise<{ response: Response; cleanup: () => void }> {
  const { timeout, ...fetchOptions } = options;
  const externalSignal = fetchOptions.signal;
  // A lost response can follow a committed save. Replaying these POSTs
  // would create another game or preset, whereas their list GETs are safe.
  const creatingSave = fetchOptions.method === 'POST' && (url === '/games' || url === '/presets');
  // Both DELETE and paid collection operations can finish after the client disconnects.
  // Reconcile by reading the receipt or list, never by replaying a write.
  const singleAttempt = creatingSave || url === '/membership/redeem' ||
    ((url.startsWith('/collection/') || url.startsWith('/story-imports')) &&
     !!fetchOptions.method && fetchOptions.method !== 'GET');
  let lastError: Error | null = null;
  
  for (let i = 0; i < retries; i++) {
    if (externalSignal?.aborted) {
      throw new DOMException('The operation was aborted.', 'AbortError');
    }
    const controller = new AbortController();
    const timeoutId = timeout ? setTimeout(() => controller.abort(), timeout) : null;
    const abortFromExternalSignal = () => controller.abort();
    externalSignal?.addEventListener('abort', abortFromExternalSignal, { once: true });
    let cleanedUp = false;
    const cleanup = () => {
      if (cleanedUp) return;
      cleanedUp = true;
      if (timeoutId) clearTimeout(timeoutId);
      externalSignal?.removeEventListener('abort', abortFromExternalSignal);
    };
    
    try {
      const response = await fetch(`${API_BASE}${url}`, {
        ...fetchOptions,
        signal: controller.signal,
        headers: {
          'Content-Type': 'application/json',
          ...fetchOptions?.headers,
        },
        credentials: 'include',
      });
      
      if (response.ok || singleAttempt || !shouldRetryApiResponse(response.status, url, i)) {
        // Keep the timeout and caller signal linked until fetchJson finishes
        // consuming the body. Aborting only the header fetch is insufficient.
        return { response, cleanup };
      }

      // Server error - will retry
      cleanup();
      lastError = new Error(`Server error: ${response.status}`);
      console.warn(`[API] Server error (${response.status}), attempt ${i + 1}/${retries}`);
    } catch (error) {
      cleanup();
      
      // Don't retry on abort
      if (error instanceof Error && error.name === 'AbortError') {
        throw error;
      }
      
      lastError = error instanceof Error ? error : new Error(String(error));
      console.warn(`[API] Request failed, attempt ${i + 1}/${retries}:`, error);
      
      // On last retry, or for endpoints that need immediate fallback, throw immediately.
      if (singleAttempt || !shouldRetryApiError(url, i, retries)) {
        throw lastError;
      }
    }
    
    // Exponential backoff: 1s, 2s, 4s, ...
    await sleepWithSignal(Math.pow(2, i) * 1000, externalSignal || undefined);
  }
  
  throw lastError || new Error('Max retries exceeded');
}

async function fetchJson<T>(url: string, options?: RequestInit & { timeout?: number }): Promise<T> {
  const { response, cleanup } = await fetchWithRetry(url, options || {});

  try {
    if (!response.ok) {
      const error = await response.json().catch((bodyError: unknown) => {
        if (
          options?.signal?.aborted ||
          (bodyError instanceof Error && bodyError.name === 'AbortError')
        ) {
          throw bodyError;
        }
        return { message: response.statusText };
      });
      const detail = error.detail;
      let errorMessage = error.message || response.statusText || 'Request failed';
      let errorCode: string | undefined;
      let retryable: boolean | undefined;
      if (typeof detail === 'string') {
        errorMessage = detail;
      } else if (detail && typeof detail === 'object') {
        const detailRecord = detail as Record<string, unknown>;
        errorCode = typeof detailRecord.code === 'string' ? detailRecord.code : undefined;
        retryable = typeof detailRecord.retryable === 'boolean' ? detailRecord.retryable : undefined;
        const detailParts = [detailRecord.error, detailRecord.message]
          .filter((part): part is string => typeof part === 'string' && part.trim().length > 0);
        if (detailParts.length > 0) {
          errorMessage = detailParts.join(': ');
        }
      }

      // ★ 401 未授权 - 对于 /auth/me 这是正常的未登录状态，不显示错误日志
      if (response.status === 401 && url === '/auth/me') {
        // 静默处理，不显示错误日志
        throw Object.assign(new Error(errorMessage), {
          status: response.status,
          code: errorCode,
          retryable,
        });
      }

      // ★ 401 未授权 - 收集面板请求静默处理，不触发重定向
      if (response.status === 401 && url.includes('/collection/')) {
        console.warn(`[API] Collection API 401 — cookie may not have been forwarded: ${url}`);
        throw Object.assign(new Error(errorMessage || 'Authentication required'), {
          status: response.status,
          code: errorCode,
          retryable,
        });
      }

      // A background membership check or poll can finish after the reader
      // has resumed a different game. It must not clear or redirect that game.
      if (response.status === 401 && url.startsWith('/story-imports') &&
          (options?.method ?? 'GET') === 'GET') {
        throw Object.assign(new Error(errorMessage), { status: response.status });
      }

      // A failed optional video lookup must not interrupt the active game session.
      if (response.status === 401 && url.startsWith('/story-video/')) {
        throw Object.assign(new Error(errorMessage), { status: response.status });
      }

      if (response.status === 401 && url.includes('/voice-reading/')) {
        console.warn(`[API] Voice reading API 401 — falling back without redirect: ${url}`);
        throw Object.assign(new Error(error.message || 'Authentication required'), {
          status: response.status,
          code: errorCode,
          retryable,
        });
      }

      // Missing optional assets and a first listen are expected lookup misses.
      // Preserve the status for fallback without reporting a playback failure.
      if (response.status === 404 && (
        url.includes('/images/scene/') ||
        url === '/voice-reading/history-cast-cache' || url === '/voice-reading/current-cache' ||
        (url.startsWith('/voice-reading/progress?') && (options?.method ?? 'GET') === 'GET')
      )) {
        throw Object.assign(new Error(errorMessage), {
          status: response.status,
          code: errorCode,
          retryable,
        });
      }

      if (response.status === 402 && errorCode === QUOTA_EXHAUSTED) {
        openMembership();
        throw Object.assign(new Error(errorMessage), { status: 402, code: errorCode });
      }
      if (url === '/membership/redeem' && response.status === 400) {
        throw Object.assign(new Error(errorMessage), { status: 400 });
      }
      reportDiagnostic(errorCode ?? 'api_http_failed', { phase: 'http', httpStatus: response.status,
        requestId: response.headers?.get('X-Request-ID') ?? undefined,
        operationId: response.headers?.get('X-Operation-ID') ?? undefined });
      console.error(`[API Error] ${url} failed with ${response.status}:`, errorMessage);

      // ★ 401 未授权 - 使用防竞态的重定向处理
      if (response.status === 401) {
        handle401Redirect();
      }

      throw Object.assign(new Error(errorMessage), {
        status: response.status,
        code: errorCode,
        retryable,
        retryAfterMs: (() => {
          const value = response.headers?.get('Retry-After');
          if (!value) return undefined;
          const seconds = Number(value);
          const milliseconds = Number.isFinite(seconds) ? seconds * 1000 : Date.parse(value) - Date.now();
          return Number.isFinite(milliseconds) ? Math.max(0, milliseconds) : undefined;
        })(),
      });
    }

    return await response.json();
  } finally {
    cleanup();
  }
}

// Only idempotent reads needed to start a chapter share this policy. Keep
// synthesis, preferences writes, and job polling on their own retry paths.
async function fetchVoicePlaybackInput<T>(url: string, signal?: AbortSignal): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await fetchJson<T>(url, { signal, timeout: 10_000 });
    } catch (error) {
      const failure = error as { status?: number; retryAfterMs?: number } | null;
      const transient = failure?.status === 502 || failure?.status === 503 || failure?.status === 504 ||
        error instanceof TypeError || (error instanceof Error && error.name === 'AbortError');
      if (signal?.aborted || !transient || attempt >= 2) throw error;
      await sleepWithSignal(Math.max(1000 * 2 ** attempt, failure?.retryAfterMs ?? 0), signal);
    }
  }
}

interface SceneReadOptions {
  signal?: AbortSignal;
  retry?: boolean;
  lookupOnly?: boolean;
}

function fetchSceneImage(
  gameId: number, roundNumber: number, week?: number, stage?: string, options?: SceneReadOptions,
) {
  const params = new URLSearchParams();
  if (stage !== undefined) params.set('stage', stage);
  if (week !== undefined) params.set('week', String(week));
  if (options?.lookupOnly) params.set('lookup_only', 'true');
  else if (options?.retry) params.set('retry', 'true');
  const query = params.toString();
  return fetchJson<{
    scene_id: number;
    week: number;
    round_number: number;
    story_date?: string;
    day_index?: number;
    stage: string;
    image_url: string;
    scene_description: string;
    referenced_images?: number[];
    created_at: string;
  }>(`/images/scene/${gameId}/${roundNumber}${query ? `?${query}` : ''}`, {
    signal: options?.signal,
    timeout: 15_000,
  });
}

export type LifeSummaryProgress = components['schemas']['LifeSummaryProgress'];
type LifeSummaryResult = components['schemas']['LifeSummaryResult'];
type LifeSummaryResponse = LifeSummaryProgress | LifeSummaryResult;

type EndingResult = {
  player_name?: string;
  ending_name: string;
  summary: string;
  achievements: { list: string[] };
  final_stats: { energy: number; mood: number };
};

async function awaitReview<T extends object>(
  result: T | LifeSummaryProgress,
  pollUrl: (job: string) => string,
  signal?: AbortSignal,
  onProgress?: (progress: LifeSummaryProgress) => void,
): Promise<T> {
  let previous = '';
  let advancedAt = Date.now();
  let job: string | undefined;
  while (result && typeof result === 'object' && 'status' in result) {
    if (result.status === 'failed' || !result.job_id || (job && result.job_id !== job)) {
      throw new Error('life_summary_incomplete');
    }
    job = result.job_id;
    const current = `${result.status}/${result.completed_parts}/${result.total_parts}`;
    if (current !== previous) {
      advancedAt = Date.now();
      previous = current;
      onProgress?.(result);
    } else if (Date.now() - advancedAt > 180_000) {
      throw new Error('life_summary_stalled');
    }
    await sleepWithSignal(1000, signal);
    result = await fetchJson<T | LifeSummaryProgress>(pollUrl(encodeURIComponent(job)), {
      signal, timeout: LIFE_SUMMARY_REQUEST_TIMEOUT_MS, method: 'GET', cache: 'no-store',
    });
  }
  return result;
}

async function getEnding(gameId: number, signal?: AbortSignal, saveBranch?: string): Promise<EndingResult> {
  const url = `/games/${gameId}/ending`;
  const initial = await fetchJson<EndingResult | LifeSummaryProgress>(url, {
    signal, timeout: LIFE_SUMMARY_REQUEST_TIMEOUT_MS, cache: 'no-store',
    headers: { Prefer: 'respond-async', ...(saveBranch ? storyBranchHeaders(saveBranch) : {}) },
  });
  return awaitReview<EndingResult>(initial, job => `${url}?job_id=${job}`, signal);
}

async function generateSummary(
  gameId: number,
  data: { weeks?: number | null },
  options: { signal?: AbortSignal; saveBranch?: string; onProgress?: (progress: LifeSummaryProgress) => void } = {},
): Promise<LifeSummaryResult> {
  const url = `/games/${gameId}/summary`;
  const request = { timeout: LIFE_SUMMARY_REQUEST_TIMEOUT_MS, signal: options.signal };
  const initial = await fetchJson<LifeSummaryResponse>(url, {
    ...request, method: 'POST', body: JSON.stringify(data),
    headers: { Prefer: 'respond-async', ...(options.saveBranch ? storyBranchHeaders(options.saveBranch) : {}) },
  });
  const result = await awaitReview<LifeSummaryResult>(
    initial, job => `${url}/${job}`, options.signal, options.onProgress,
  );
  const text = result?.summary_text || (result as { summary?: string })?.summary;
  if (typeof text !== 'string' || !text.trim()) throw new Error('life_summary_incomplete');
  return { ...result, summary_text: text };
}

function requestCollectionImage(
  url: string,
  operationId = createSSEOperationId(),
  saveBranch?: string,
  edits?: { feedback?: string; image_id?: number; image_fingerprint?: string },
) {
  return fetchJson<{ success: boolean; data?: { job_id?: string; image_id?: number } }>(url, {
    method: 'POST',
    headers: { ...storyBranchHeaders(saveBranch), Prefer: 'respond-async', 'X-Operation-ID': operationId },
    timeout: 12_000,
    body: edits ? JSON.stringify(edits) : undefined,
  });
}

export type ImportStatus = components["schemas"]["ImportStatus"];
export type PriorChapter = components["schemas"]["PriorChapter"];

export const api = {
  storyImports: {
    access: () => fetchJson<components["schemas"]["ImportAccess"]>('/story-imports', { cache: 'no-store' }),
    start: (source: string | File, key: string) =>
      fetchJson<ImportStatus>('/story-imports', {
        method: 'POST', timeout: 120_000,
        headers: {
          'Content-Type': typeof source === 'string' ? 'application/json' : 'application/pdf',
          'X-Import-Id': key,
        },
        body: typeof source === 'string' ? JSON.stringify({ url: source }) : source,
      }),
    status: (id: string) => fetchJson<ImportStatus>(`/story-imports/${id}`, { cache: 'no-store' }),
    retry: (id: string) => fetchJson<ImportStatus>(`/story-imports/${id}/retry`, { method: 'POST' }),
    cancel: (id: string) => fetchJson<ImportStatus>(`/story-imports/${id}`, { method: 'DELETE' }),
  },
  plaza: {
    list: (q = '', offset = 0, limit = 20) => {
      const params = new URLSearchParams({ offset: String(offset), limit: String(limit) });
      if (q.trim()) params.set('q', q.trim());
      return fetchJson<PublicStoryList>(`/plaza?${params.toString()}`, { cache: 'no-store' });
    },
    get: (publicId: string) =>
      fetchJson<PublicStory>(`/plaza/${encodeURIComponent(publicId)}`, { cache: 'no-store' }),
    mine: () => fetchJson<OwnedPublicStory[]>('/plaza/mine', { cache: 'no-store' }),
    setPublication: (gameId: number, enabled: boolean) =>
      fetchJson<OwnedPublicStory>(`/plaza/mine/${gameId}`, {
        method: 'PUT',
        body: JSON.stringify({ enabled }),
      }),
  },
  // Invitation-only membership
  membership: {
    status: (signal?: AbortSignal) =>
      fetchJson<components['schemas']['MembershipStatus']>('/membership', { cache: 'no-store', signal, timeout: 10000 }),
    redeem: (code: string) =>
      fetchJson<components['schemas']['RedemptionResult']>('/membership/redeem', {
        method: 'POST', body: JSON.stringify({ code }), timeout: 12000,
      }),
  },
  // Auth
  auth: {
    register: (data: { display_name: string }) =>
      fetchJson<{ user: { user_id: number; public_id: string; display_name: string; private_id: string }; token: string }>('/auth/register', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    login: (data: { private_id: string }) =>
      fetchJson<{ user: { user_id: number; public_id: string; display_name: string; private_id: string }; token: string }>('/auth/login', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    logout: () =>
      fetchJson<void>('/auth/logout', { method: 'POST' }),
    me: () =>
      fetchJson<{ user_id: number; public_id: string; display_name: string; private_id: string }>('/auth/me'),
  },

  // Games
  games: {
    priorChapters: (gameId: number, signal?: AbortSignal) =>
      fetchJson<PriorChapter[]>(`/games/${gameId}/prior-chapters`, { cache: 'no-store', signal }),
    list: () =>
      fetchJson<GameListItem[]>('/games'),
    create: (data: { player_name: string; life_vision?: string; character_settings?: CharacterSettings; language?: string; constraint_level?: string }) =>
      fetchJson<GameStateResponse>('/games', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    load: (gameId: number) =>
      fetchJson<GameStateResponse>(`/games/${gameId}`),
    save: (gameId: number) =>
      fetchJson<{ success: boolean }>(`/games/${gameId}/save`, { method: 'POST' }),
    delete: (gameId: number) =>
      fetchJson<{ success: boolean }>(`/games/${gameId}`, { method: 'DELETE' }),
    getActive: (signal?: AbortSignal) =>
      fetchJson<GameStateResponse>('/games/active', { signal }),
    updateSettings: (gameId: number, data: {
      constraint_level?: string;
      daily_chapter_length?: DailyChapterLength;
    }) =>
      fetchJson<{ success: boolean; message: string }>(`/games/${gameId}/settings`, {
        method: 'PATCH',
        body: JSON.stringify(data),
        timeout: data.daily_chapter_length ? 10_000 : undefined,
      }),
    patchCharacterSettings: (
      gameId: number,
      characterSettings: CharacterSettings,
      identity?: { player_name?: string; life_vision?: string },
    ) =>
      fetchJson<{ success: boolean; message: string }>(`/games/${gameId}/character-settings`, {
        method: 'PATCH',
        body: JSON.stringify({ character_settings: characterSettings, ...identity }),
      }),
    replaceStoryOrigin: (
      gameId: number,
      data: { expected_revision: number; story_origin: StoryOrigin },
    ) =>
      fetchJson<{
        success: boolean;
        story_origin: StoryOrigin;
        timeline: import('./types').DailyTimeline;
        character_settings: CharacterSettings;
      }>(`/games/${gameId}/story-origin`, {
        method: 'PATCH',
        body: JSON.stringify(data),
      }),
    // Narrative style
    listNarrativeStyles: (gameId: number) =>
      fetchJson<Array<{ style_id: string; style_name: string; description: string }>>(`/games/${gameId}/narrative-style-options`),
    getNarrativeStyle: (gameId: number) =>
      fetchJson<{ style_id: string; style_name: string }>(`/games/${gameId}/narrative-style`),
    updateNarrativeStyle: (gameId: number, styleId: string) =>
      fetchJson<{ success: boolean; message: string }>(`/games/${gameId}/narrative-style`, {
        method: 'PUT',
        body: JSON.stringify({ style_id: styleId }),
      }),
    getEnding,
  },

  // Presets
  presets: {
    list: () =>
      fetchJson<Array<{
        preset_id: number;
        preset_name: string;
        player_name: string;
        life_vision: string;
        created_at: string;
        character_settings: CharacterSettings;
      }>>('/presets'),
    create: (data: { preset_name: string; player_name: string; life_vision?: string; character_settings?: CharacterSettings }) =>
      fetchJson<{ preset_id: number }>('/presets', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    delete: (presetId: number) =>
      fetchJson<{ success: boolean }>(`/presets/${presetId}`, { method: 'DELETE' }),
  },

  // Gameplay
  gameplay: {
    getState: (gameId: number, signal?: AbortSignal) =>
      fetchJson<Omit<GameStateResponse, "game_id">>(`/games/${gameId}`, { signal }),
    generateEvent: (gameId: number, data?: { custom_choices?: string[] }) =>
      fetchJson<{
        story: string;
        options: Array<{ text: string; effects?: EffectValues }>;
      }>(`/games/${gameId}/event-sync`, {
        method: 'POST',
        body: JSON.stringify(data || {}),
      }),
    acknowledgeResumeView: (gameId: number) =>
      fetchJson<{ acknowledged: boolean }>(`/games/${gameId}/resume-view/acknowledge`, {
        method: 'POST',
      }),
    submitChoice: (gameId: number, data: { choice_index: number; custom_choice?: string }) =>
      fetchJson<{
        result: string;
        new_event: CurrentEventData | null;
      }>(`/games/${gameId}/choices`, {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    getEnding,
    generateSummary,
    // Synchronous choice methods (non-streaming)
    makeChoiceSync: (gameId: number, data: ChoiceSource & { option_index: number }, signal?: AbortSignal) =>
      fetchJson<{
        story_continuation: string;
        summary: string;
        effects_applied: Record<string, number>;
        effects_requested?: Record<string, number>;
        resource_warnings?: Array<Record<string, unknown>>;
        need_weekly_summary: boolean;
        weekly_summary?: string;
        game_over?: boolean;
        next_timeline?: import("./types").DailyTimeline;
        transition_text?: string;
      }>(`/games/${gameId}/choice-sync`, {
        method: 'POST',
        headers: storyBranchHeaders(data.save_branch, choiceSourceDigest(data)),
        body: JSON.stringify({ option_index: data.option_index, event_id: data.event_id, revision: data.revision }),
        signal,
      }),
    makeCustomChoiceSync: (gameId: number, data: ChoiceSource & { custom_text: string }, signal?: AbortSignal) =>
      fetchJson<{
        story_continuation: string;
        summary: string;
        effects_applied: Record<string, number>;
        effects_requested?: Record<string, number>;
        resource_warnings?: Array<Record<string, unknown>>;
        need_weekly_summary: boolean;
        weekly_summary?: string;
        game_over?: boolean;
      }>(`/games/${gameId}/custom-choice-sync`, {
        method: 'POST',
        headers: storyBranchHeaders(data.save_branch, choiceSourceDigest(data)),
        body: JSON.stringify({ custom_text: data.custom_text, event_id: data.event_id, revision: data.revision }),
        signal,
      }),
  },

  // Character
  character: {
    generateStoryOrigin: (data: {
      player_name: string;
      life_vision?: string;
      previous_settings?: CharacterSettings;
      feedback?: string | null;
      language?: string;
    }, options?: { signal?: AbortSignal }) =>
      fetchJson<StoryOrigin>('/character/story-origin', {
        method: 'POST',
        body: JSON.stringify(data),
        signal: options?.signal,
        timeout: CHARACTER_GENERATION_REQUEST_TIMEOUT_MS,
      }),
    generateSetting: (data: {
      setting_type: string;
      player_name?: string;
      life_vision?: string;
      previous_settings?: CharacterSettings;
      feedback?: string | null;
      language?: string;
      character_settings?: CharacterSettings
    }, options?: { signal?: AbortSignal }) =>
      fetchJson<Record<string, unknown>>('/character/setting', {
        method: 'POST',
        body: JSON.stringify(data),
        signal: options?.signal,
        timeout: CHARACTER_GENERATION_REQUEST_TIMEOUT_MS,
      }),
    generateRelationship: (data: {
      relationship_type?: string;
      player_name?: string;
      life_vision?: string;
      previous_settings?: CharacterSettings;
      existing_people?: Array<Record<string, unknown>>;
      person_index?: number;
      total_needed?: number;
      feedback?: string | null;
      language?: string;
      character_settings?: CharacterSettings
    }) =>
      fetchJson<{ name: string; relationship: string }>('/character/relationship', {
        method: 'POST',
        body: JSON.stringify(data),
        timeout: CHARACTER_GENERATION_REQUEST_TIMEOUT_MS,
      }),
    generateRelationshipsSummary: (data: {
      character_settings?: CharacterSettings;
      player_name?: string;
      life_vision?: string;
      previous_settings?: CharacterSettings;
      key_people?: Array<Record<string, unknown>>;
      language?: string;
    }) =>
      fetchJson<{ relationships_description: string }>('/character/relationships-summary', {
        method: 'POST',
        body: JSON.stringify(data),
        timeout: CHARACTER_GENERATION_REQUEST_TIMEOUT_MS,
      }),
  },

  // Story
  story: {
    chat: (gameId: number, data: { message: string }) =>
      fetchJson<{ reply: string }>(`/games/${gameId}/chat`, {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    rewrite: (
      gameId: number,
      { save_branch, ...data }: components["schemas"]["RewriteStoryRequest"] & Pick<GameEvent, "save_branch">,
    ) =>
      fetchJson<{ new_story: string; rewritten_story: string; event: CurrentEventData | null; request_id?: string | null }>(`/games/${gameId}/rewrite`, {
        method: 'POST',
        headers: storyBranchHeaders(save_branch),
        body: JSON.stringify(data),
      }),
    regenerate: (gameId: number, data: { story_context?: string; adjustment?: string }, source?: GameEvent) =>
      fetchJson<{
        data: {
          new_story: string;
          event: {
            event_description: string;
            options: Array<{ text: string }>;
          };
        };
      }>(`/games/${gameId}/regenerate`, {
        method: 'POST',
        headers: {
          'X-Operation-ID': createSSEOperationId(),
          ...(source ? { 'X-Story-Source-SHA256': storySourceDigest(source) } : {}),
        },
        body: JSON.stringify(data),
      }),
  },

  // Story voice reading
  voice_reading: {
    getSettings: (signal?: AbortSignal) =>
      fetchVoicePlaybackInput<VoiceReadingSettingsResponse>('/voice-reading/settings', signal),
    getCast: (gameId: number, signal?: AbortSignal) =>
      fetchVoicePlaybackInput<components["schemas"]["StoryCastResponse"]>(`/voice-reading/cast/${gameId}`, signal),
    updateCast: (gameId: number, data: components["schemas"]["StoryCastUpdate"]) =>
      fetchJson<components["schemas"]["StoryCastResponse"]>(`/voice-reading/cast/${gameId}`, {
        method: 'PATCH',
        body: JSON.stringify(data),
      }),
    preview: (voice_id: string, options?: { game_id: number; actor_id: string; as_preset?: boolean } | { speech_controls: SpeechControls }) =>
      fetchJson<VoicePreviewResponse>('/voice-reading/preview', {
        method: 'POST',
        body: JSON.stringify({ voice_id, ...options }),
      }),
    updateSettings: (data: VoiceReadingSettingsUpdateRequest) =>
      fetchJson<VoiceReadingSettingsResponse>('/voice-reading/settings', {
        method: 'PATCH',
        body: JSON.stringify(data),
      }),
    requestReading: (data: StoryVoiceReadingRequest, signal?: AbortSignal) =>
      fetchJson<StoryVoiceReadingResponse>('/voice-reading/read', {
        timeout: 10_000,
        signal,
        method: 'POST',
        body: JSON.stringify(data),
      }),
    lookupCurrent: (data: StoryVoiceReadingRequest, signal?: AbortSignal) =>
      fetchJson<StoryVoiceReadingResponse>('/voice-reading/current-cache', {
        timeout: 2_000,
        signal,
        method: 'POST',
        body: JSON.stringify(data),
      }),
    lookupHistoryCast: (data: StoryVoiceReadingRequest, signal?: AbortSignal) =>
      fetchJson<StoryVoiceReadingResponse>('/voice-reading/history-cast-cache', {
        timeout: STORY_VOICE_JOB_REQUEST_TIMEOUT_MS,
        signal,
        method: 'POST',
        body: JSON.stringify(data),
      }),
    getJob: (jobId: number, signal?: AbortSignal) =>
      fetchJson<VoiceReadingJobResponse>(`/voice-reading/jobs/${jobId}`, {
        timeout: STORY_VOICE_JOB_REQUEST_TIMEOUT_MS,
        headers: { Prefer: 'wait=1' },
        signal,
      }),
    getProgress: (identity: Pick<VoiceReadingProgress, 'game_id' | 'day_index' | 'text_hash' | 'voice_id' | 'speed'> & {
      legacy_text_hash?: string;
    }, signal?: AbortSignal) => {
      const query = new URLSearchParams({
        game_id: String(identity.game_id),
        day_index: String(identity.day_index),
        text_hash: identity.text_hash,
        voice_id: identity.voice_id,
        speed: String(identity.speed),
      });
      if (identity.legacy_text_hash) query.set('legacy_text_hash', identity.legacy_text_hash);
      // Compatibility with servers that do not return progress in /read.
      return fetchJson<VoiceReadingProgress>(`/voice-reading/progress?${query.toString()}`, { signal, timeout: 2_000 });
    },
    updateProgress: (data: VoiceReadingProgress) =>
      fetchJson<VoiceReadingProgress>('/voice-reading/progress', {
        timeout: 5_000,
        method: 'PATCH',
        body: JSON.stringify(data),
      }),
    uploadConsent: (data: VoiceUploadConsentRequest) =>
      fetchJson<{ success: boolean; message: string }>('/voice-reading/upload-consent', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
  },

  // Images
  images: {
    enqueuePortraitCandidates: (gameId: number, mode: 'initial' | 'fresh') =>
      fetchJson<PortraitCandidateState>('/images/character/candidates', {
        method: 'POST', body: JSON.stringify({ game_id: gameId, mode }),
      }),
    getPortraitCandidates: (gameId: number) =>
      fetchJson<PortraitCandidateState | null>(`/images/character/candidates?game_id=${gameId}`),
    retryMissingPortraitSlots: (batchId: number) =>
      fetchJson<PortraitCandidateState>(`/images/character/candidates/${batchId}/retry`, { method: 'POST' }),
    getSelectedPortrait: (gameId: number) =>
      fetchJson<{ game_id: number; image_id: number } | null>(`/images/character/selection?game_id=${gameId}`),
    selectPortrait: (gameId: number, imageId: number) =>
      fetchJson<{ game_id: number; image_id: number }>('/images/character/selection', {
        method: 'PUT', body: JSON.stringify({ game_id: gameId, image_id: imageId }),
      }),
    listByGame: (gameId: number, imageType?: string) =>
      fetchJson<{ images: Array<{ image_id: number; image_url: string; image_type: string; entity_key?: string; entity_name?: string }>; total: number }>(
        `/images/game/${gameId}${imageType ? `?image_type=${imageType}` : ''}`
      ),
    generate: (data: {
      game_id: number;
      image_type: string;
      prompt?: string;
      entity_name?: string;
      description?: string;
      entity_key?: string;
      era?: string;
      extra_context?: Record<string, unknown>; // Intentionally flexible
      feedback?: string;
    }) =>
      fetchJson<{ images: Array<{ image_id: number; image_url: string }>; total: number }>('/images/generate', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    enqueueCharacterPortrait: (data: {
      game_id: number;
      image_type: 'character';
      entity_name: string;
      description: string;
      entity_key: 'player_main';
      era?: string;
      extra_context?: Record<string, unknown>;
      feedback?: string;
    }) =>
      fetchJson<PortraitImageGenerationJob>('/images/character/generate-async', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    getCharacterPortraitJob: (jobId: number) =>
      fetchJson<PortraitImageGenerationJob>(`/images/character/jobs/${jobId}`),
    getLatestCharacterPortraitJob: (gameId: number) =>
      fetchJson<PortraitImageGenerationJob | null>(`/images/character/jobs/latest?game_id=${gameId}`),
    regenerate: (imageId: number, data?: { prompt?: string; feedback?: string }) =>
      fetchJson<{ images: Array<{ image_id: number; image_url: string }>; total: number }>(`/images/regenerate`, {
        method: 'POST',
        body: JSON.stringify({ image_id: imageId, ...data }),
      }),
    enqueueCharacterRegeneration: (imageId: number, feedback: string) =>
      fetchJson<PortraitImageGenerationJob>('/images/character/regenerate-async', {
        method: 'POST',
        body: JSON.stringify({ image_id: imageId, feedback }),
      }),
    regenerateFresh: (imageId: number, data?: { prompt?: string }) =>
      fetchJson<{ images: Array<{ image_id: number; image_url: string }>; total: number }>(`/images/regenerate-fresh`, {
        method: 'POST',
        body: JSON.stringify({ image_id: imageId, ...data }),
      }),
    enqueueCharacterFreshRegeneration: (imageId: number) =>
      fetchJson<PortraitImageGenerationJob>('/images/character/regenerate-fresh-async', {
        method: 'POST',
        body: JSON.stringify({ image_id: imageId }),
      }),
    get: (imageId: number) =>
      fetchJson<{ image_id: number; image_url: string; image_type: string }>(`/images/${imageId}`),
    generatePlayerImage: (data: {
      game_id: number;
      character_settings: CharacterSettings;
      player_name: string;
      life_vision?: string;
    }) =>
      fetchJson<{ image_id: number; image_url: string; image_type: string }>('/images/player', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    generateOpeningIllustration: (data: {
      game_id: number;
      character_settings: CharacterSettings;
      player_name: string;
      opening_story?: string;
      story_text?: string;
      player_image_id?: number;
    }) =>
      fetchJson<{ image_id: number; image_url: string; image_type: string; scene_description: string }>('/images/opening-illustration', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    regenerateOpeningIllustration: (data: {
      game_id: number;
      current_scene_id?: number;
      current_illustration_id?: number;
      story_text: string;
      character_settings: CharacterSettings;
      player_name: string;
      user_prompt: string;
      player_image_id?: number;
    }) =>
      fetchJson<{ image_id: number; image_url: string; image_type: string; scene_description: string }>('/images/opening-illustration/regenerate', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    getRoundSceneImage: (
      gameId: number, roundNumber: number, week?: number, options?: SceneReadOptions,
    ) => fetchSceneImage(gameId, roundNumber, week, undefined, options),
    getRoundSceneImageByStage: (
      gameId: number, roundNumber: number, stage: string, week?: number, options?: SceneReadOptions,
    ) => fetchSceneImage(gameId, roundNumber, week, stage, options),
    getAllRoundSceneImages: (gameId: number) =>
      fetchJson<{
        scenes: Array<{
          scene_id: number;
          week: number;
          round_number: number;
          story_date?: string;
          day_index?: number;
          stage: string;
          image_url: string;
          scene_description: string;
          referenced_images?: number[];
          created_at: string;
        }>;
      }>(`/images/scenes/${gameId}`),
    generateRoundSceneImage: (data: {
      game_id: number;
      round_number: number;
      story_text: string;
      character_settings: CharacterSettings;
      player_name: string;
      player_image_id?: number;
      stage?: string;
      week?: number;
      story_date?: string;
      day_index?: number;
    }) =>
      fetchJson<{
        scene_id: number;
        week: number;
        round_number: number;
        story_date?: string;
        day_index?: number;
        stage: string;
        image_url: string;
        scene_description: string;
        created_at: string;
      }>('/images/scene/generate', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
    regenerateRoundSceneImage: (data: {
      game_id: number;
      round_number: number;
      story_text: string;
      character_settings: CharacterSettings;
      player_name: string;
      user_prompt: string;
      current_scene_id: number;
      player_image_id?: number;
    }) =>
      fetchJson<{
        scene_id: number;
        week: number;
        round_number: number;
        stage: string;
        image_url: string;
        scene_description: string;
        created_at: string;
      }>('/images/scene/regenerate', {
        method: 'POST',
        body: JSON.stringify(data),
      }),
  },

  // Collection
  collection: {
    get: (gameId: number, saveBranch?: string) =>
      fetchJson<CollectionResponse>(`/collection/${gameId}/details`, {
        headers: storyBranchHeaders(saveBranch), timeout: 12000, cache: 'no-store',
      }),
    getStatus: (gameId: number, saveBranch?: string) =>
      fetchJson<{
        characters: Array<{
          character_id: number;
          character_name: string;
          character_type: string;
          relationship: string;
          first_meet_week: number;
          first_meet_round: number;
          image_url?: string;
          is_collected: boolean;
        }>;
        total: number;
        collected: number;
      }>(`/collection/${gameId}`, { headers: storyBranchHeaders(saveBranch), cache: 'no-store' }),
    updateCharacterImage: (characterId: number, data: { image_url: string }, saveBranch?: string) =>
      fetchJson<{ success: boolean }>(`/collection/characters/${characterId}/image`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'PUT',
        body: JSON.stringify(data),
      }),
    getCharacterDetail: (characterId: number, saveBranch?: string) =>
      fetchJson<{
        character_id: number;
        character_name: string;
        character_type: string;
        relationship: string;
        first_meet_week: number;
        first_meet_round: number;
        image_url?: string;
        is_collected: boolean;
        events: Array<{
          event_id: number;
          week: number;
          round: number;
          description: string;
        }>;
      }>(`/collection/characters/${characterId}`, { headers: storyBranchHeaders(saveBranch), cache: 'no-store' }),
    getImageJob: (gameId: number, jobId: string, saveBranch?: string) =>
      fetchJson<CollectionImageStatus>(`/collection/${gameId}/image-jobs/${encodeURIComponent(jobId)}`, {
        headers: storyBranchHeaders(saveBranch),
        timeout: 12000, cache: 'no-store',
      }),
    // Character image generation
    generateCharacterImage: (gameId: number, name: string, operationId?: string, saveBranch?: string) =>
      requestCollectionImage(`/collection/${gameId}/characters/${encodeURIComponent(name)}/generate-image`, operationId, saveBranch),
    regenerateCharacterImage: (gameId: number, name: string, feedback?: string, imageId?: number, operationId?: string, saveBranch?: string, imageFingerprint?: string) =>
      requestCollectionImage(`/collection/${gameId}/characters/${encodeURIComponent(name)}/regenerate-image`, operationId, saveBranch, { feedback, image_id: imageId, image_fingerprint: imageFingerprint }),
    // Character description generation
    generateCharacterDescription: (gameId: number, name: string, saveBranch?: string) =>
      fetchJson<{ description: string; success: boolean }>(`/collection/${gameId}/characters/${encodeURIComponent(name)}/generate-description`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'POST', timeout: 120_000,
      }),
    // Item image generation
    generateItemImage: (gameId: number, itemName: string, operationId?: string, saveBranch?: string) =>
      requestCollectionImage(`/collection/${gameId}/items/${encodeURIComponent(itemName)}/generate-image`, operationId, saveBranch),
    regenerateItemImage: (gameId: number, itemName: string, feedback?: string, operationId?: string, saveBranch?: string, imageFingerprint?: string) =>
      requestCollectionImage(`/collection/${gameId}/items/${encodeURIComponent(itemName)}/regenerate-image`, operationId, saveBranch, { feedback, image_fingerprint: imageFingerprint }),
    // Item description generation
    generateItemDescription: (gameId: number, itemName: string, saveBranch?: string) =>
      fetchJson<{ description: string; success: boolean }>(`/collection/${gameId}/items/${encodeURIComponent(itemName)}/generate-description`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'POST', timeout: 120_000,
      }),
    // Landmark image generation
    generateLandmarkImage: (gameId: number, landmarkName: string, operationId?: string, saveBranch?: string) =>
      requestCollectionImage(`/collection/${gameId}/landmarks/${encodeURIComponent(landmarkName)}/generate-image`, operationId, saveBranch),
    // Landmark description generation
    generateLandmarkDescription: (gameId: number, landmarkName: string, saveBranch?: string) =>
      fetchJson<{ description: string; success: boolean }>(`/collection/${gameId}/landmarks/${encodeURIComponent(landmarkName)}/generate-description`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'POST', timeout: 120_000,
      }),
    // Entity recognition
    recognizeEntities: (gameId: number, data: { entity_types?: string[]; min_appearances?: number }, saveBranch?: string) =>
      fetchJson<{
        items: Array<{
          name: string;
          description: string;
          category: string;
          importance: "critical" | "important" | "normal";
          appear_count: number;
          appear_contexts: string[];
        }>;
        characters: Array<{
          name: string;
          description: string;
          category: string;
          importance: "critical" | "important" | "normal";
          appear_count: number;
          appear_contexts: string[];
        }>;
        landmarks: Array<{
          name: string;
          description: string;
          category: string;
          importance: "critical" | "important" | "normal";
          appear_count: number;
          appear_contexts: string[];
        }>;
      }>(`/collection/${gameId}/recognize-entities`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'POST',
        body: JSON.stringify(data),
        timeout: 180000, // 3分钟超时，实体识别可能需要较长时间
      }),
    // Add recognized entities
    addEntities: (gameId: number, data: {
      automatic?: boolean;
      items?: Array<{ name: string; description: string; category: string; importance: string }>;
      characters?: Array<{ name: string; description: string; category: string; importance: string }>;
      landmarks?: Array<{ name: string; description: string; category: string; importance: string }>;
    }, saveBranch?: string) =>
      fetchJson<{
        message: string;
        added_items: string[];
        added_characters: string[];
        added_landmarks: string[];
      }>(`/collection/${gameId}/add-entities`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'POST', timeout: 12_000,
        body: JSON.stringify(data),
      }),
    // Create character manually
    createCharacter: (gameId: number, data: { name: string }, saveBranch?: string) =>
      fetchJson<{
        success: boolean;
        character: {
          name: string;
          role: string;
          relationship_desc: string;
          affinity: number;
          image_generated: boolean;
        };
      }>(`/collection/${gameId}/characters/create`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'POST', timeout: 12_000,
        body: JSON.stringify(data),
      }),
    // Create item manually
    createItem: (gameId: number, data: { name: string; generate_description?: boolean }, saveBranch?: string) =>
      fetchJson<{
        message: string;
        item: {
          name: string;
          description: string;
          importance: "critical" | "important" | "normal";
          category: "weapon" | "tool" | "keepsake" | "treasure" | "document" | "other";
          acquired_week: number;
          acquired_context: string;
          is_key_item: boolean;
          image_url?: string | null;
          image_generated: boolean;
          description_generated: boolean;
          metadata?: Record<string, unknown>; // Intentionally flexible for item metadata
        };
      }>(`/collection/${gameId}/items/create`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'POST', timeout: 120_000,
        body: JSON.stringify(data),
      }),
    // Create landmark manually
    createLandmark: (gameId: number, data: { name: string }, saveBranch?: string) =>
      fetchJson<{
        success: boolean;
        landmark: {
          name: string;
          description: string;
          category: "building" | "nature" | "room" | "area" | "other";
          importance: "critical" | "important" | "normal";
          first_appear_week: number;
          appear_count: number;
          last_appear_week: number;
          context: string;
          is_key_location: boolean;
          image_generated: boolean;
        };
      }>(`/collection/${gameId}/landmarks/create`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'POST', timeout: 12_000,
        body: JSON.stringify(data),
      }),
    // Delete entities
    deleteItem: (gameId: number, itemName: string, saveBranch?: string) =>
      fetchJson<{ message: string; success: boolean }>(`/collection/${gameId}/items/${encodeURIComponent(itemName)}`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'DELETE', timeout: 12000,
      }),
    deleteCharacter: (gameId: number, characterName: string, saveBranch?: string) =>
      fetchJson<{ message: string; success: boolean }>(`/collection/${gameId}/characters/${encodeURIComponent(characterName)}`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'DELETE', timeout: 12000,
      }),
    deleteLandmark: (gameId: number, landmarkName: string, saveBranch?: string) =>
      fetchJson<{ message: string; success: boolean }>(`/collection/${gameId}/landmarks/${encodeURIComponent(landmarkName)}`, {
        headers: storyBranchHeaders(saveBranch),
        method: 'DELETE', timeout: 12000,
      }),
  },
};

export default api;

// Named exports for convenience
export const { gameplay, games } = api;

export const storyVideoApi = {
  get(gameId: number, signal?: AbortSignal) {
    return fetchJson<components['schemas']['StoryVideoResponse']>(
      `/story-video/${gameId}`, { signal, timeout: 30_000 },
    );
  },
  create(gameId: number, scene: components['schemas']['StoryVideoRequest']) {
    return fetchJson<components['schemas']['StoryVideoResponse']>(
      `/story-video/${gameId}`,
      { method: 'POST', body: JSON.stringify(scene), timeout: 30_000 },
    );
  },
};
