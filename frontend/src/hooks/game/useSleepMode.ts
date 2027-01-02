"use client";

import { useLayoutEffect, useMemo, useState } from "react";
import { OPEN_MEMBERSHIP } from "@/lib/membership";
import { choiceSourceDigest } from "@/lib/storySource";
import type { GameEvent } from "@/lib/types";
import type { Phase } from "./usePhaseManager";

export type SleepDays = 3 | 5 | 10;
export interface SleepMode {
  days: SleepDays | null;
  onChange: (days: SleepDays | null) => void;
  advance: () => boolean;
}

interface Source {
  gameId: number | null;
  branch?: string;
  dayIndex?: number;
  event: GameEvent | null;
  phase: Phase;
  blocked: boolean;
  onChoice: (index: number) => void;
}

interface Run {
  gameId: number;
  branch?: string;
  firstDay: number;
  days: SleepDays;
  day: number;
  digest?: string;
}

// Keep the authorization in the play page. It survives keyed chapter mounts
// but is never saved with a story, in the browser, or in voice preferences.
export function useSleepMode({ gameId, branch, dayIndex, event, phase, blocked, onChoice }: Source): SleepMode {
  const [run, setRun] = useState<Run | null>(null);
  useLayoutEffect(() => {
    // A denied choice can leave a pending handoff. A later manual decision
    // must not resume that run against newly redeemed chapters.
    const stop = () => setRun(null);
    window.addEventListener(OPEN_MEMBERSHIP, stop);
    return () => window.removeEventListener(OPEN_MEMBERSHIP, stop);
  }, []);
  const ready = !blocked && phase === "options" && gameId != null && dayIndex != null &&
    event != null && event.save_branch === branch;
  const digest = useMemo(() => ready && run ? choiceSourceDigest(event) : undefined, [ready, event, run]);
  const sameStory = run && !blocked && run.gameId === gameId && run.branch === branch;
  const current = sameStory && run.day === dayIndex;
  // A choice first clears yesterday's menu. Carry intent across that gap
  // only to the immediate successor, then bind to its confirmed edition.
  const handoff = sameStory && !run.digest && dayIndex === run.day - 1;
  const valid = (current || handoff) && (phase === "options"
    ? digest && (!run.digest || run.digest === digest)
    : !run.digest && (phase === "choosing" || phase === "loading" || phase === "generating"));
  useLayoutEffect(() => {
    if (!run) return;
    if (!valid) setRun(null);
    else if (current && digest && !run.digest) setRun({ ...run, digest });
  }, [current, digest, run, valid]);

  function onChange(days: SleepDays | null) {
    const source = ready && days ? choiceSourceDigest(event) : undefined;
    if (!ready || !days || !source) return setRun(null);
    setRun({ gameId, branch, day: dayIndex, firstDay: current && valid ? run.firstDay : dayIndex, days, digest: source });
  }

  function advance() {
    const indices = event?.options.flatMap((option, i) => option.likely_choice === true ? [i] : []);
    if (!ready || !current || !valid || !run.digest || indices?.length !== 1 ||
        dayIndex + 1 >= run.firstDay + run.days) {
      setRun(null);
      return false;
    }
    setRun({ ...run, day: dayIndex + 1, digest: undefined });
    onChoice(indices[0]);
    return true;
  }

  return { days: current && valid ? run.days : null, onChange, advance };
}
