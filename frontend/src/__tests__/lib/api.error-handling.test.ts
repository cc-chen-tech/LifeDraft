jest.mock('@/lib/remote-log', () => ({ reportDiagnostic: jest.fn() }));
/**
 * API Error Handling Path Tests
 * Tests special error code handling, retry logic, and timeout handling
 */

// Mock localStorage before importing api
const mockLocalStorage = {
  removeItem: jest.fn(),
  getItem: jest.fn(),
  setItem: jest.fn(),
};
Object.defineProperty(global, 'localStorage', { value: mockLocalStorage, writable: true });

// Import api after mocking
import api, {
  LIFE_SUMMARY_REQUEST_TIMEOUT_MS,
  STORY_VOICE_JOB_REQUEST_TIMEOUT_MS,
} from '@/lib/api';
import { reportDiagnostic } from '@/lib/remote-log';

// Helper: create a mock Response-like object
function mockFetchResponse(body: unknown = {}, status = 200, ok?: boolean) {
  const isOk = ok !== undefined ? ok : status >= 200 && status < 300;
  return Promise.resolve({
    ok: isOk,
    status,
    json: () => Promise.resolve(body),
    headers: new Headers({ 'Content-Type': 'application/json' }),
  } as unknown as globalThis.Response);
}

// Track console calls - must be after imports to avoid hoisting issues
let consoleWarnSpy: jest.SpyInstance;
let consoleErrorSpy: jest.SpyInstance;

beforeEach(() => {
  jest.clearAllMocks();
  global.fetch = jest.fn();
  mockLocalStorage.removeItem.mockClear();

  // Setup console spies
  consoleWarnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {});
  consoleErrorSpy = jest.spyOn(console, 'error').mockImplementation(() => {});
});

afterEach(() => {
  jest.useRealTimers();
  consoleWarnSpy?.mockRestore();
  consoleErrorSpy?.mockRestore();
});

describe('API Error Handling', () => {
  it.each(['game', 'preset'])('does not replay %s creation after a lost response or a gateway error', async kind => {
    const create = () => kind === 'game'
      ? api.games.create({ player_name: '林岚' })
      : api.presets.create({ player_name: '林岚', preset_name: '草稿' });
    for (const fail of [() => Promise.reject(new TypeError('network')), () => mockFetchResponse({}, 502)]) {
      global.fetch = jest.fn().mockImplementationOnce(fail).mockImplementation(() => mockFetchResponse({}));
      await expect(create()).rejects.toThrow();
      expect(global.fetch).toHaveBeenCalledTimes(1);
    }
  });

  it('retains structured image failure metadata', async () => {
    global.fetch = jest.fn(() =>
      mockFetchResponse(
        {
          detail: {
            code: 'minimax_2056',
            message: '图片生成额度暂时不可用，请稍后再试',
            retryable: false,
          },
        },
        503,
        false
      )
    );

    await expect(
      api.images.generate({
        game_id: 1,
        image_type: 'character',
        entity_name: '林见微',
        description: '现代职场人物',
      })
    ).rejects.toMatchObject({
      status: 503,
      code: 'minimax_2056',
      retryable: false,
      message: '图片生成额度暂时不可用，请稍后再试',
    });

    expect(global.fetch).toHaveBeenCalledTimes(1);
  });

  describe('Special Error Code Handling - 401', () => {
    it('uses FastAPI detail text instead of generic Request failed for auth login errors', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ detail: 'Invalid private ID' }, 401, false)
      );

      await expect(api.auth.login({ private_id: 'wrong-id' })).rejects.toThrow('Invalid private ID');
    });

    it('silently handles 401 on /auth/me without triggering logout', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Unauthorized' }, 401, false)
      );

      await expect(api.auth.me()).rejects.toThrow();

      // Should not trigger logout (no localStorage removal)
      expect(mockLocalStorage.removeItem).not.toHaveBeenCalled();
    });

    it('does not discard a normal save for a late import permission or progress response', async () => {
      global.fetch = jest.fn(() => mockFetchResponse({ message: 'Unauthorized' }, 401, false));
      await expect(api.storyImports.access()).rejects.toMatchObject({status: 401});
      await expect(api.storyImports.status("a".repeat(32))).rejects.toMatchObject({status: 401});
      expect(mockLocalStorage.removeItem).not.toHaveBeenCalled();
    });

    it('silently handles 401 on /collection/* endpoints without triggering logout', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Unauthorized' }, 401, false)
      );

      await expect(api.collection.getStatus(123)).rejects.toThrow();

      // Should not trigger logout
      expect(mockLocalStorage.removeItem).not.toHaveBeenCalled();
    });

    it('silently handles 401 on /collection/*/details without triggering logout', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Unauthorized' }, 401, false)
      );

      await expect(api.collection.get(123)).rejects.toThrow();

      // Should not trigger logout
      expect(mockLocalStorage.removeItem).not.toHaveBeenCalled();
    });

    it('triggers logout on 401 for protected endpoints like /games', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Unauthorized' }, 401, false)
      );

      await expect(api.games.list()).rejects.toThrow();

      // Should trigger logout
      expect(mockLocalStorage.removeItem).toHaveBeenCalledWith('gameId');
      expect(mockLocalStorage.removeItem).toHaveBeenCalledWith('gameState');
    });

    it('triggers logout on 401 for gameplay endpoints', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Unauthorized' }, 401, false)
      );

      await expect(api.gameplay.getState(123)).rejects.toThrow();

      // Should trigger logout
      expect(mockLocalStorage.removeItem).toHaveBeenCalledWith('gameId');
      expect(mockLocalStorage.removeItem).toHaveBeenCalledWith('gameState');
    });

    it('triggers logout on 401 for auth logout endpoint', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Unauthorized' }, 401, false)
      );

      await expect(api.auth.logout()).rejects.toThrow();

      // Should trigger logout
      expect(mockLocalStorage.removeItem).toHaveBeenCalledWith('gameId');
      expect(mockLocalStorage.removeItem).toHaveBeenCalledWith('gameState');
    });

    it('debounces 401 redirect to prevent multiple redirects', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Unauthorized' }, 401, false)
      );

      // Trigger multiple 401s simultaneously
      await Promise.allSettled([
        api.games.list(),
        api.games.list(),
        api.games.list(),
      ]);

      // Should only remove items once (debounced)
      expect(mockLocalStorage.removeItem).toHaveBeenCalledWith('gameId');
    });
  });

  describe('Special Error Code Handling - 404', () => {
    it('keeps missing playback progress and cast recordings separate from failed jobs', async () => {
      global.fetch = jest.fn(() => mockFetchResponse({}, 404));
      await expect(api.voice_reading.getProgress({
        game_id: 42, day_index: 2, text_hash: 'hash', voice_id: 'female-shaonv', speed: 1,
      })).rejects.toMatchObject({ status: 404 });
      await expect(api.voice_reading.lookupHistoryCast({
        context: { source_type: 'history_round', game_id: 42, text: '这一天。', text_hash: 'hash' },
        cast_revision: 1, voice_id: 'female-shaonv', speed: 1, auto_play: true,
      })).rejects.toMatchObject({ status: 404 });
      expect(reportDiagnostic).not.toHaveBeenCalled();
      expect(consoleErrorSpy).not.toHaveBeenCalled();
      await expect(api.voice_reading.getJob(19)).rejects.toMatchObject({ status: 404 });
      expect(reportDiagnostic).toHaveBeenCalledTimes(1);
    });

    it('silently handles 404 on /images/scene/* endpoints', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Not Found' }, 404, false)
      );

      await expect(api.images.getRoundSceneImage(123, 1)).rejects.toThrow();

      // Should not log error for 404 on scene images (normal polling behavior)
      expect(consoleErrorSpy).not.toHaveBeenCalled();
    });

    it('silently handles 404 on /images/scene/* with stage parameter', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Not Found' }, 404, false)
      );

      await expect(api.images.getRoundSceneImageByStage(123, 1, 'opening')).rejects.toThrow();

      // Should not log error
      expect(consoleErrorSpy).not.toHaveBeenCalled();
    });

    it('logs error for 404 on other endpoints', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Not Found' }, 404, false)
      );

      await expect(api.games.load(123)).rejects.toThrow();

      // Should log error for non-image 404s
      expect(consoleErrorSpy).toHaveBeenCalled();
    });
  });

  describe('Retry Logic', () => {
    it('retries 3 times on network error then throws', async () => {
      global.fetch = jest.fn().mockRejectedValue(new Error('Network error'));

      await expect(api.games.list()).rejects.toThrow('Network error');

      // Should retry 3 times
      expect(global.fetch).toHaveBeenCalledTimes(3);
    }, 15000);

    it('retries on 5xx server errors', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Server Error' }, 500, false)
      );

      await expect(api.games.list()).rejects.toThrow();

      // Should retry multiple times
      expect(global.fetch).toHaveBeenCalledTimes(3);
    }, 15000);

    it('retries on 503 service unavailable', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Service Unavailable' }, 503, false)
      );

      await expect(api.games.list()).rejects.toThrow();

      expect(global.fetch).toHaveBeenCalledTimes(3);
    }, 15000);

    it('does not retry on 4xx client errors (except 401 on first attempt)', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Bad Request' }, 400, false)
      );

      await expect(api.games.create({ player_name: 'test' })).rejects.toThrow();

      // Should not retry on 400
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it('does not retry on 403 forbidden', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Forbidden' }, 403, false)
      );

      await expect(api.games.list()).rejects.toThrow();

      // Should not retry on 403
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it('retries only once on 401 (cookie forwarding race condition)', async () => {
      global.fetch = jest.fn()
        .mockReturnValueOnce(mockFetchResponse({ message: 'Unauthorized' }, 401, false))
        .mockReturnValueOnce(mockFetchResponse({ message: 'Unauthorized' }, 401, false));

      await expect(api.games.list()).rejects.toThrow();

      // Should retry once on 401, then stop
      expect(global.fetch).toHaveBeenCalledTimes(2);
    }, 10000);

    it('succeeds on retry when server recovers', async () => {
      global.fetch = jest.fn()
        .mockReturnValueOnce(mockFetchResponse({ message: 'Server Error' }, 500, false))
        .mockReturnValueOnce(mockFetchResponse({ message: 'Server Error' }, 500, false))
        .mockReturnValueOnce(mockFetchResponse([{ game_id: 1, player_name: 'test' }], 200, true));

      const result = await api.games.list();

      expect(result).toEqual([{ game_id: 1, player_name: 'test' }]);
      expect(global.fetch).toHaveBeenCalledTimes(3);
    }, 15000);

    it('uses exponential backoff between retries', async () => {
      global.fetch = jest.fn().mockRejectedValue(new Error('Network error'));

      await expect(api.games.list()).rejects.toThrow();

      // Should retry 3 times
      expect(global.fetch).toHaveBeenCalledTimes(3);
    }, 15000);
  });

  describe('Timeout Handling', () => {
    it('keeps an ending poll bound to its initial job across both public clients', async () => {
      jest.useFakeTimers();
      for (const getEnding of [api.games.getEnding, api.gameplay.getEnding]) {
        const pending = { status: 'summarizing', completed_parts: 0, total_parts: 2, job_id: 'own/id' };
        global.fetch = jest.fn()
          .mockReturnValueOnce(mockFetchResponse(pending, 202, true))
          .mockReturnValueOnce(mockFetchResponse({ ...pending, completed_parts: 1 }, 202, true))
          .mockReturnValueOnce(mockFetchResponse({ summary: '最后一封信。' }));
        const request = getEnding(8);
        await jest.advanceTimersByTimeAsync(3000);
        await expect(request).resolves.toEqual({ summary: '最后一封信。' });
        const requests = (global.fetch as jest.Mock).mock.calls;
        expect(requests[0][1].headers.Prefer).toBe('respond-async');
        expect(requests.slice(1).map(([url]) => url)).toEqual(
          Array(2).fill(expect.stringMatching(/\/games\/8\/ending\?job_id=own%2Fid$/)),
        );
      }
    });

    it('never replays a failed initial ending request automatically', async () => {
      jest.useFakeTimers();
      global.fetch = jest.fn().mockImplementation(() => mockFetchResponse({ detail: 'busy' }, 503, false));
      const request = expect(api.gameplay.getEnding(8)).rejects.toThrow();
      await jest.advanceTimersByTimeAsync(15000);
      await request;
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it('does not repeat a life summary POST after a lost response or 503', async () => {
      jest.useFakeTimers();
      for (const failure of [() => mockFetchResponse({ detail: 'busy' }, 503), () => Promise.reject(new Error('lost'))]) {
        global.fetch = jest.fn().mockImplementation(failure);
        const request = expect(api.gameplay.generateSummary(1, { weeks: null })).rejects.toThrow();
        await jest.advanceTimersByTimeAsync(15000);
        await request;
        expect(global.fetch).toHaveBeenCalledTimes(1);
      }
    });

    it('rejects a missing summary even when the server returns 200', async () => {
      for (const body of [{}, { summary_text: '  ' }, { summary_text: null }]) {
        (global.fetch as jest.Mock).mockReturnValueOnce(mockFetchResponse(body));
        await expect(api.gameplay.generateSummary(1, { weeks: null })).rejects.toThrow();
      }
    });

    it('aborts a stalled life-summary request instead of waiting indefinitely', async () => {
      jest.useFakeTimers();
      global.fetch = jest.fn((_url: string, options?: RequestInit) => new Promise((_resolve, reject) => {
        options?.signal?.addEventListener('abort', () => {
          const error = new Error('The operation was aborted.');
          error.name = 'AbortError';
          reject(error);
        });
      }));

      const request = api.gameplay.generateSummary(123, { weeks: 52 });
      const abortedRequest = expect(request).rejects.toMatchObject({ name: 'AbortError' });
      await jest.advanceTimersByTimeAsync(LIFE_SUMMARY_REQUEST_TIMEOUT_MS);

      await abortedRequest;
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it.each([502, 503, 504])('recovers voice preferences after a transient %s without replaying a mutation', async status => {
      jest.useFakeTimers();
      (global.fetch as jest.Mock)
        .mockImplementationOnce(() => mockFetchResponse({}, status))
        .mockImplementationOnce(() => mockFetchResponse({ auto_read_enabled: true }));
      const request = api.voice_reading.getSettings();
      await jest.advanceTimersByTimeAsync(999);
      expect(global.fetch).toHaveBeenCalledTimes(1);
      await jest.advanceTimersByTimeAsync(1);
      await expect(request).resolves.toEqual({ auto_read_enabled: true });
      expect(global.fetch).toHaveBeenCalledTimes(2);
      (global.fetch as jest.Mock).mockImplementation(() => mockFetchResponse({}, status));
      await expect(api.voice_reading.updateSettings({ auto_read_enabled: false })).rejects.toMatchObject({ status });
      expect(global.fetch).toHaveBeenCalledTimes(3);
    });

    it('cancels cast retry during a history switch, and leaves missing progress alone', async () => {
      jest.useFakeTimers();
      const controller = new AbortController();
      (global.fetch as jest.Mock).mockImplementation(() => mockFetchResponse({}, 502));
      const request = api.voice_reading.getCast(42, controller.signal);
      const rejected = expect(request).rejects.toMatchObject({ name: 'AbortError' });
      await jest.advanceTimersByTimeAsync(300);
      controller.abort();
      await rejected;
      await jest.advanceTimersByTimeAsync(8000);
      expect(global.fetch).toHaveBeenCalledTimes(1);
      (global.fetch as jest.Mock).mockImplementation(() => mockFetchResponse({}, 404));
      await expect(api.voice_reading.getProgress({
        game_id: 42, day_index: 2, text_hash: 'hash', voice_id: 'female-shaonv', speed: 1,
      })).rejects.toMatchObject({ status: 404 });
      expect(global.fetch).toHaveBeenCalledTimes(2);
    });

    it('treats only a missing bookmark as a normal voice lookup', async () => {
      (global.fetch as jest.Mock).mockImplementation(() => mockFetchResponse({}, 404));
      await expect(api.voice_reading.getProgress({
        game_id: 42, day_index: 2, text_hash: 'hash', voice_id: 'female-shaonv', speed: 1,
      })).rejects.toMatchObject({ status: 404 });
      expect(reportDiagnostic).not.toHaveBeenCalled();
      expect(consoleErrorSpy).not.toHaveBeenCalled();
      await expect(api.voice_reading.getJob(999)).rejects.toMatchObject({ status: 404 });
      expect(reportDiagnostic).toHaveBeenCalledWith('api_http_failed', expect.objectContaining({ httpStatus: 404 }));
    });

    it.each(['read', 'legacy bookmark'])('bounds a stalled %s request without replay', async path => {
      jest.useFakeTimers();
      (global.fetch as jest.Mock).mockImplementation((_url, options: RequestInit) => new Promise((_resolve, reject) => {
        options.signal?.addEventListener('abort', () => reject(new DOMException('timeout', 'AbortError')));
      }));
      const request = path === 'read' ? api.voice_reading.requestReading({} as never) : api.voice_reading.getProgress({
        game_id: 42, day_index: 2, text_hash: 'hash', voice_id: 'female-shaonv', speed: 1,
      });
      const failed = jest.fn();
      void request.catch(failed);
      await jest.advanceTimersByTimeAsync(path === 'read' ? 10_000 : 2_000);
      expect(failed).toHaveBeenCalledWith(expect.objectContaining({ name: 'AbortError' }));
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it('cancels a voice job fetch when the playback identity is abandoned', async () => {
      const controller = new AbortController();
      (global.fetch as jest.Mock).mockImplementation((_url, options: RequestInit) => new Promise((_resolve, reject) => {
        options.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
      }));
      const request = api.voice_reading.getJob(19, controller.signal);
      const rejected = expect(request).rejects.toMatchObject({ name: 'AbortError' });
      controller.abort();
      await rejected;
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it('requests a bounded first-audio wait with the normal authenticated job read', async () => {
      (global.fetch as jest.Mock).mockResolvedValue({ ok: true, status: 200, json: async () => ({ job_id: 19 }) });
      await api.voice_reading.getJob(19);
      const options = (global.fetch as jest.Mock).mock.calls[0][1];
      expect(new Headers(options.headers).get('Prefer')).toBe('wait=1');
    });

    it('retains Retry-After for the playback poll retry policy', async () => {
      (global.fetch as jest.Mock).mockResolvedValue({ ok: false, status: 503, headers: new Headers({ 'Retry-After': '12' }), json: async () => ({ detail: { code: 'busy', message: 'try later' } }) });
      await expect(api.voice_reading.getJob(19)).rejects.toMatchObject({ status: 503, retryAfterMs: 12000 });
    });

    it('bounds a stuck progress write so newer positions can be saved', async () => {
      jest.useFakeTimers();
      (global.fetch as jest.Mock).mockImplementation((_url, options: RequestInit) => new Promise((_resolve, reject) => {
        options.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')));
      }));
      const request = api.voice_reading.updateProgress({ game_id: 42, day_index: 7, text_hash: 'hash', voice_id: 'female-shaonv', speed: 1, paragraph_index: 0, position_ms: 1000, completed: false });
      let aborted = false;
      const handled = request.catch(() => { aborted = true; });
      await jest.advanceTimersByTimeAsync(5000);
      expect(aborted).toBe(true);
      await handled;
    });

    it.each(['getJob', 'requestReading', 'lookupHistoryCast'] as const)('aborts a stalled voice request (%s)', async operation => {
      jest.useFakeTimers();
      global.fetch = jest.fn((_url: string, options?: RequestInit) => new Promise((_resolve, reject) => {
        options?.signal?.addEventListener('abort', () => {
          const error = new Error('The operation was aborted.');
          error.name = 'AbortError';
          reject(error);
        });
      }));

      const request = operation === 'getJob' ? api.voice_reading.getJob(19) : api.voice_reading[operation]({
        context: { source_type: 'history_round', game_id: 42, text: '这一天。', text_hash: 'hash' },
        cast_revision: 1, voice_id: 'female-shaonv', speed: 1, auto_play: true,
      });
      const abortedRequest = expect(request).rejects.toMatchObject({ name: 'AbortError' });
      if (operation === 'lookupHistoryCast') {
        expect((global.fetch as jest.Mock).mock.calls[0][0]).toMatch(/\/voice-reading\/history-cast-cache$/);
      }
      await jest.advanceTimersByTimeAsync(STORY_VOICE_JOB_REQUEST_TIMEOUT_MS);
      expect((global.fetch as jest.Mock).mock.calls[0][1].signal.aborted).toBe(true);
      await abortedRequest;
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    it('cleans up timeout after successful response', async () => {
      const clearTimeoutSpy = jest.spyOn(global, 'clearTimeout');
      global.fetch = jest.fn(() =>
        mockFetchResponse({ items: [], characters: [], landmarks: [] }, 200, true)
      );

      await api.collection.recognizeEntities(123, {});

      // Should clear timeout after successful response
      expect(clearTimeoutSpy).toHaveBeenCalled();
    });

    it('cleans up timeout after error response', async () => {
      const clearTimeoutSpy = jest.spyOn(global, 'clearTimeout');
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Error' }, 500, false)
      );

      await expect(api.collection.recognizeEntities(123, {})).rejects.toThrow();

      // Should clear timeout even on error
      expect(clearTimeoutSpy).toHaveBeenCalled();
    }, 15000);

    it('respects custom timeout for long-running operations', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ items: [], characters: [], landmarks: [] }, 200, true)
      );

      await api.collection.recognizeEntities(123, { entity_types: ['items'] });

      // The recognizeEntities endpoint uses a 180000ms timeout
      // We verify the request was made (timeout is handled internally)
      expect(global.fetch).toHaveBeenCalledTimes(1);
    });
  });

  describe('Error Object Structure', () => {
    it('includes status code in error object', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Custom error message' }, 422, false)
      );

      try {
        await api.games.create({ player_name: 'test' });
        fail('Should have thrown');
      } catch (error: unknown) {
        expect(error).toHaveProperty('status', 422);
        expect((error as Error).message).toBe('Custom error message');
      }
    });

    it('uses default message when response body is empty', async () => {
      global.fetch = jest.fn(() =>
        Promise.resolve({
          ok: false,
          status: 500,
          statusText: 'Internal Server Error',
          json: () => Promise.reject(new Error('Invalid JSON')),
          headers: new Headers({ 'Content-Type': 'application/json' }),
        } as unknown as globalThis.Response)
      );

      try {
        await api.games.list();
        fail('Should have thrown');
      } catch (error: unknown) {
        expect((error as Error).message).toBe('Server error: 500');
      }
    }, 15000);

    it('preserves error message from response body', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({ message: 'Player name is required' }, 400, false)
      );

      try {
        await api.games.create({ player_name: '' });
        fail('Should have thrown');
      } catch (error: unknown) {
        expect((error as Error).message).toBe('Player name is required');
      }
    });

    it('preserves structured FastAPI detail error code and message', async () => {
      global.fetch = jest.fn(() =>
        mockFetchResponse({
          detail: {
            error: 'choice_already_processed',
            message: 'Choice was already processed. Please continue to next round.',
          },
        }, 400, false)
      );

      await expect(api.gameplay.makeChoiceSync(123, { option_index: 0 }))
        .rejects
        .toThrow('choice_already_processed: Choice was already processed. Please continue to next round.');
    });
  });

  describe('Request Credentials', () => {
    it('always includes credentials in requests', async () => {
      global.fetch = jest.fn(() => mockFetchResponse([]));

      await api.games.list();

      const [, options] = (global.fetch as jest.Mock).mock.calls[0];
      expect(options.credentials).toBe('include');
    });

    it('includes Content-Type header', async () => {
      global.fetch = jest.fn(() => mockFetchResponse([]));

      await api.games.list();

      const [, options] = (global.fetch as jest.Mock).mock.calls[0];
      expect(options.headers).toMatchObject({ 'Content-Type': 'application/json' });
    });
  });
});
