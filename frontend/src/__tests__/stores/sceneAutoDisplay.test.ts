import { jsonResponse, errorResponse } from '@/__tests__/helpers/fetch';
import { useSceneImageStore } from '@/stores/useSceneImageStore';

jest.mock('@/lib/remote-log', () => ({ reportDiagnostic: jest.fn() }));

const store = useSceneImageStore.getState;
const scene = {
  scene_id: 710, week: 1, round_number: 9, stage: 'event', day_index: 9,
  image_url: '/9.png', scene_description: '晚到的插画', created_at: '2026-12-12',
};
const pending = () => jsonResponse({ detail: 'processing' }, 202);
const read = () => store().fetchRoundSceneImage(159, 9, 1, 'event');

class Stream {
  static latest: Stream | undefined;
  close = jest.fn();
  onmessage?: (event: { data: string }) => void;
  constructor(readonly url: string) { Stream.latest = this; }
  emit(fields: object = {}) {
    this.onmessage?.({ data: JSON.stringify({
      ...scene, type: 'scene_image_ready', game_id: 159, ...fields,
    }) });
  }
}

describe('automatic scene delivery', () => {
  const original = global.EventSource;
  beforeEach(() => {
    jest.useFakeTimers();
    global.fetch = jest.fn();
    Stream.latest = undefined;
    global.EventSource = Stream as unknown as typeof EventSource;
    store().clearImageCache();
  });

  afterEach(() => {
    store().clearImageCache();
    global.EventSource = original;
    jest.useRealTimers();
  });

  it('keeps checking beyond the old one minute cutoff without EventSource', async () => {
    global.EventSource = undefined as unknown as typeof EventSource;
    let ready = false;
    (global.fetch as jest.Mock).mockImplementation(async () => ready ? jsonResponse(scene) : pending());
    const done = read();
    await jest.advanceTimersByTimeAsync(70_000);
    expect(store().isLoadingRoundSceneImage).toBe(true);
    ready = true;
    await jest.advanceTimersByTimeAsync(15_000);
    await done;
    expect(store().eventSceneImage).toMatchObject(scene);
    expect(store().isLoadingRoundSceneImage).toBe(false);
    const calls = [...(global.fetch as jest.Mock).mock.calls];
    expect(calls.every(([url]) => !url.includes('retry=true'))).toBe(true);
    await jest.advanceTimersByTimeAsync(30_000);
    expect(global.fetch).toHaveBeenCalledTimes(calls.length);
  });

  it('uses only matching notifications and reads the current file instead of a replay', async () => {
    (global.fetch as jest.Mock).mockResolvedValueOnce(pending()).mockResolvedValueOnce(jsonResponse(scene));
    const done = read();
    await jest.advanceTimersByTimeAsync(0);
    const stream = Stream.latest!;
    expect(stream?.url).toBe('/api/images/scene/events/159');
    for (const fields of [{ game_id: 3 }, { week: 0 }, { round_number: 8 }, { stage: 'result' }, { type: 'heartbeat' }]) {
      stream.emit(fields);
    }
    await jest.advanceTimersByTimeAsync(0);
    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(store().eventSceneImage).toBeNull();
    stream.emit({ image_url: '/old.png' });
    await jest.advanceTimersByTimeAsync(0);
    expect(store().eventSceneImage).toMatchObject(scene);
    await done;
    expect(stream.close).toHaveBeenCalledTimes(1);
    expect(jest.getTimerCount()).toBe(0);
  });

  it('stops on a terminal failure without retrying the same input', async () => {
    (global.fetch as jest.Mock).mockResolvedValueOnce(pending()).mockResolvedValueOnce(errorResponse(422, '调整参考图'));
    const done = read();
    await jest.advanceTimersByTimeAsync(0);
    Stream.latest!.emit({ type: 'scene_image_failed' });
    await jest.advanceTimersByTimeAsync(0);
    expect(store().roundSceneError).toBe('调整参考图');
    await done;
    await jest.advanceTimersByTimeAsync(90_000);
    expect(global.fetch).toHaveBeenCalledTimes(2);
    expect(Stream.latest?.close).toHaveBeenCalledTimes(1);
  });

  it('ignores late reads after switching rounds and clearing the game', async () => {
    let finish!: (response: Response) => void;
    (global.fetch as jest.Mock)
      .mockResolvedValueOnce(pending())
      .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(jsonResponse({ ...scene, round_number: 10, scene_id: 711 }));
    const done = read();
    await jest.advanceTimersByTimeAsync(5000);
    const previous = Stream.latest;
    await store().fetchRoundSceneImage(159, 10, 1, 'event');
    finish(jsonResponse(scene));
    await done;
    previous?.emit();
    expect(store().eventSceneImage?.scene_id).toBe(711);
    expect(previous?.close).toHaveBeenCalledTimes(1);
    (global.fetch as jest.Mock).mockResolvedValueOnce(pending());
    const abandoned = read();
    await jest.advanceTimersByTimeAsync(0);
    store().clearCurrentRoundImages();
    await jest.advanceTimersByTimeAsync(20_000);
    await abandoned;
    expect(global.fetch).toHaveBeenCalledTimes(4);
    expect(store().eventSceneImage).toBeNull();
  });

  it('catches up when the page becomes visible after a lost network read', async () => {
    (global.fetch as jest.Mock)
      .mockResolvedValueOnce(pending())
      .mockRejectedValueOnce(new TypeError('offline'))
      .mockResolvedValueOnce(jsonResponse(scene));
    const done = read();
    await jest.advanceTimersByTimeAsync(5000);
    expect(store().isLoadingRoundSceneImage).toBe(true);
    document.dispatchEvent(new Event('visibilitychange'));
    await jest.advanceTimersByTimeAsync(0);
    expect(store().eventSceneImage?.scene_id).toBe(710);
    await done;
    window.dispatchEvent(new Event('online'));
    expect(global.fetch).toHaveBeenCalledTimes(3);
  });

  it('does not erase a just delivered picture with an older gallery snapshot', async () => {
    let finish!: (response: Response) => void;
    (global.fetch as jest.Mock)
      .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(jsonResponse(scene));
    const gallery = store().fetchAllRoundSceneImages(159, 9, 1);
    await read();
    finish(jsonResponse({ scenes: [] }));
    await gallery;
    expect(store().eventSceneImage).toMatchObject(scene);
    expect(store().roundSceneImages).toHaveLength(1);
  });

  it('remembers a completion notification received while a poll is in flight', async () => {
    let finish!: (response: Response) => void;
    (global.fetch as jest.Mock)
      .mockResolvedValueOnce(pending())
      .mockReturnValueOnce(new Promise<Response>(resolve => { finish = resolve; }))
      .mockResolvedValueOnce(jsonResponse(scene));
    const done = read();
    await jest.advanceTimersByTimeAsync(5000);
    Stream.latest!.emit();
    Stream.latest!.emit();
    finish(pending());
    await jest.advanceTimersByTimeAsync(0);
    expect(store().eventSceneImage?.scene_id).toBe(710);
    await done;
    expect(global.fetch).toHaveBeenCalledTimes(3);
  });

  it('aborts a pending HTTP read and detaches its notification stream on departure', async () => {
    const aborted = jest.fn();
    (global.fetch as jest.Mock)
      .mockResolvedValueOnce(pending())
      .mockImplementationOnce((_url, { signal }) => new Promise((_resolve, reject) => {
        signal.addEventListener('abort', () => {
          aborted();
          reject(new DOMException('cancelled', 'AbortError'));
        });
      }));
    const done = read();
    await jest.advanceTimersByTimeAsync(5000);
    store().cancelSceneRead();
    expect(aborted).toHaveBeenCalledTimes(1);
    await done;
    expect(store().roundSceneError).toBeNull();
    expect(Stream.latest?.close).toHaveBeenCalledTimes(1);
    expect(jest.getTimerCount()).toBe(0);
  });
});
