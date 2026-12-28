import type { VoiceReadingSegment } from "./types";

/** Convert the paragraph's audio clock to a DOM Range offset. */
export function createParagraphLocator(
  text: string,
  durationMs: number,
  cues?: VoiceReadingSegment["word_cues"],
): (positionMs: number) => number {
  const estimate = (ms: number) => durationMs > 0 ? Math.floor(ms / durationMs * text.length) : 0;
  if (!Array.isArray(cues) || !cues.length) return estimate;

  // Audio is shared across whitespace-equivalent texts. The API counts
  // non-space Unicode code points, while DOM Range counts UTF-16 units.
  const offsets: number[] = [];
  let offset = 0;
  for (const char of text) {
    if (/\S/.test(char)) offsets.push(offset);
    offset += char.length;
  }
  let previousTime = -1;
  let previousIndex = -1;
  for (const cue of cues) {
    if (!Array.isArray(cue) || cue.length !== 2) return estimate;
    const [ms, index] = cue;
    if (!Number.isInteger(ms) || ms < 0 || ms < previousTime || ms >= durationMs ||
        !Number.isInteger(index) || index <= previousIndex || index >= offsets.length) return estimate;
    previousTime = ms;
    previousIndex = index;
  }

  return (positionMs) => {
    // Hold the last word through a pause. Seeking backwards needs no reset.
    let left = 0;
    let right = cues.length;
    while (left < right) {
      const mid = Math.floor((left + right) / 2);
      if (cues[mid][0] <= positionMs) left = mid + 1;
      else right = mid;
    }
    return offsets[cues[Math.max(0, left - 1)][1]];
  };
}
