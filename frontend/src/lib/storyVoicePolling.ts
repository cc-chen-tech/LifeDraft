import { api } from "./api";
import { reportDiagnostic } from "./remote-log";
import type { VoiceReadingJobResponse } from "./types";

// Waiting owns its listeners and timer, so changing a story also cancels backoff.
function waitForRefresh(milliseconds: number, signal: AbortSignal, wakeOnVisibility = true) {
  return new Promise<void>((resolve) => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finish = () => {
      if (timer !== undefined) clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      window.removeEventListener("online", finish);
      document.removeEventListener("visibilitychange", visible);
      resolve();
    };
    const visible = () => { if (!document.hidden) finish(); };
    if (signal.aborted) { resolve(); return; }
    signal.addEventListener("abort", finish, { once: true });
    window.addEventListener("online", finish, { once: true });
    if (wakeOnVisibility) document.addEventListener("visibilitychange", visible);
    if (navigator.onLine) timer = setTimeout(finish, milliseconds);
  });
}

export async function pollStoryVoiceJob(
  initial: VoiceReadingJobResponse,
  signal: AbortSignal,
  onJob: (job: VoiceReadingJobResponse) => void,
  onConnectionRetry: (retrying: boolean) => void,
  usingBrowserSpeech: () => boolean,
  context: { gameId?: number } = {},
  wantsPlayback: () => boolean = () => false,
) {
  let job = initial;
  let failures = 0;
  while (!signal.aborted && !["ready", "failed"].includes(job.status)) {
    if (!navigator.onLine) {
      onConnectionRetry(true);
      await waitForRefresh(0, signal);
      if (signal.aborted) return;
    }
    let retryAfter = 0;
    const started = performance.now();
    try {
      job = await api.voice_reading.getJob(initial.job_id, signal);
      if (signal.aborted) return;
      if (failures) reportDiagnostic("voice_poll_recovered", { ...context, outcome: "recovered", phase: "polling", jobId: initial.job_id, operationId: `voice:${initial.job_id}`, attempt: failures });
      failures = 0;
      onConnectionRetry(false);
      onJob(job);
    } catch (error) {
      if (signal.aborted) return;
      const failure = error as { status?: number; retryAfterMs?: number };
      if (failure.status && failure.status >= 400 && failure.status < 500 && failure.status !== 429) {
        reportDiagnostic("voice_poll_failed", { ...context, phase: "polling", jobId: initial.job_id, operationId: `voice:${initial.job_id}`, httpStatus: failure.status });
        throw error;
      }
      failures += 1;
      reportDiagnostic("voice_poll_retry", { ...context, outcome: "retry", phase: "polling", jobId: initial.job_id, operationId: `voice:${initial.job_id}`, httpStatus: failure.status, attempt: failures });
      retryAfter = failure.retryAfterMs ?? 0;
      onConnectionRetry(true);
    }
    if (!["ready", "failed"].includes(job.status)) {
      // The server already waited for the first segment. Older servers
      // can return immediately, so retain a minimum request interval.
      const firstAudioDelay = Math.max(0, 1_000 - (performance.now() - started));
      const interval = failures ? Math.min(10_000, 1_000 * 2 ** Math.min(failures - 1, 4))
        : usingBrowserSpeech() ? 10_000 : job.segments[0]?.audio_url ? 1_000 : firstAudioDelay;
      const idle = document.hidden && (!wantsPlayback() || usingBrowserSpeech());
      await waitForRefresh(Math.max(retryAfter, idle ? 15_000 : interval), signal, retryAfter === 0);
    }
  }
}
