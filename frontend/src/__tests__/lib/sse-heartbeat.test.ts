import { ReadableStream } from 'node:stream/web';
import { TextDecoder, TextEncoder } from 'node:util';
import { parseSSEStream, type StreamStatusPayload } from '@/lib/sse';

global.TextDecoder = TextDecoder as unknown as typeof globalThis.TextDecoder;

describe('story stream keepalives', () => {
  it.each(['retry', 'processing', 'generating_options'])(
    'keeps %s heartbeats out of the chapter state and resume cursor',
    async phase => {
      const revision = { phase: 'retry', attempt: 2, max_attempts: 3 };
      const heartbeat = { phase, heartbeat: true };
      const frames = [
        'event: status\ndata: ' + JSON.stringify(revision) + '\n\n',
        'id: 17\nevent: status\ndata: ' + JSON.stringify(heartbeat) + '\n\n',
        'data: ' + JSON.stringify({ type: 'status', status: heartbeat }) + '\n\n',
        'event: story\ndata: "a"\n\n',
        'id: 18\nevent: story\ndata: "b"\n\n',
        'data: [DONE]\n\n',
      ];
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          for (const frame of frames) {
            const bytes = new TextEncoder().encode(frame);
            controller.enqueue(bytes.subarray(0, 7));
            controller.enqueue(bytes.subarray(7));
          }
          controller.close();
        },
      });
      const activity: string[] = [];
      const statuses: StreamStatusPayload[] = [];
      const ids: number[] = [];
      const chunks: string[] = [];
      await parseSSEStream(
        stream.getReader() as unknown as ReadableStreamDefaultReader<Uint8Array>,
        {
          onActivity: kind => activity.push(kind),
          onStatus: value => statuses.push(value),
          onEventId: id => ids.push(id),
          onStory: chunk => chunks.push(chunk),
        },
      );
      expect(activity).toEqual(['status', 'status', 'status', 'story', 'story', 'complete']);
      expect(ids).toEqual([18]);
      expect(chunks).toEqual(['a', 'b']);
      expect(statuses).toEqual([revision]);
    },
  );
});
