import { reportDiagnostic } from "./remote-log";

// Count only the first real start per chapter. Retries, rebuffering and later
// scenes are not new starts. A playing event alone does not prove clock motion.
export function createVoiceStartup(gameId: number, history: boolean) {
  let visibleAt: number | undefined;
  let phase = history ? "history" : "current";
  let jobId: number | undefined;
  let intent: "autoplay" | "manual" = "autoplay";
  let attempted = false;
  let playing = false;
  let advanced = false;
  let clock = 0;

  function report(step: "attempt" | "blocked" | "playing" | "progress") {
    if (visibleAt === undefined || !jobId) return;
    reportDiagnostic(`voice_${intent}_${step}`, {
      outcome: step === "blocked" ? "failed" : step === "attempt" ? "started" : "success",
      phase, gameId, jobId, operationId: `voice:${jobId}`,
      durationMs: Math.round(performance.now() - visibleAt),
    });
  }

  return {
    reveal() { visibleAt ??= performance.now(); },
    reading(id: number, firstReady: boolean) {
      if (attempted) return;
      jobId = id;
      if (!history) phase = firstReady ? "first_ready" : "generating";
    },
    manual() {
      if (advanced || intent === "manual") return;
      intent = "manual";
      attempted = playing = false;
    },
    attempt() {
      if (attempted) return;
      attempted = true;
      report("attempt");
    },
    blocked() { if (!advanced) report("blocked"); },
    playing(audio: HTMLAudioElement) {
      if (!attempted || playing) return;
      playing = true;
      clock = audio.currentTime;
      report("playing");
    },
    seek(audio: HTMLAudioElement) { clock = audio.currentTime; },
    timeUpdate(audio: HTMLAudioElement) {
      if (!playing || advanced || audio.paused || audio.seeking || audio.currentTime <= clock) return;
      advanced = true;
      report("progress");
    },
  };
}
