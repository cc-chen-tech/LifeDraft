"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import {
  deterministicDailyTransition,
  resolveDailyTransitionLanguage,
  transitionForHistoryEntry,
} from "@/lib/dailyTransition";
import type { DailyTimeline, PlayerState } from "@/lib/types";
import type { Phase } from "./usePhaseManager";


const MINIMUM_TRANSITION_MS = 1000;

type DailySettlementDetail = {
  choiceText?: string;
  transitionText?: string;
  nextTimeline?: Partial<DailyTimeline>;
};

type ActiveDailyTransition = {
  choiceText?: string;
  transitionText: string;
  nextDate: string;
};

export type DailyTransitionView = ActiveDailyTransition;


export function useDailyTransition({
  isDailyTimeline,
  hasCurrentOptions = false,
  sleepMode = false,
  phase,
  storyText,
  playerState,
}: {
  isDailyTimeline: boolean;
  hasCurrentOptions?: boolean;
  sleepMode?: boolean;
  phase: Phase;
  storyText: string;
  playerState: PlayerState | null;
}): { active: DailyTransitionView | null } {
  const language = resolveDailyTransitionLanguage(playerState);
  const [active, setActive] = useState<ActiveDailyTransition | null>(null);
  const [minimumElapsed, setMinimumElapsed] = useState(false);
  const timerRef = useRef<number | null>(null);

  const beginTransition = useCallback((next: ActiveDailyTransition) => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    setActive(next);
    setMinimumElapsed(false);
    timerRef.current = window.setTimeout(() => {
      timerRef.current = null;
      setMinimumElapsed(true);
    }, MINIMUM_TRANSITION_MS);
  }, []);

  useEffect(() => {
    const handleSettlement = (event: Event) => {
      const detail = (event as CustomEvent<DailySettlementDetail>).detail || {};
      const timeline = detail.nextTimeline;
      const nextDate = typeof timeline?.current_date === "string"
        ? timeline.current_date
        : playerState?.timeline?.current_date || "";
      const nextDayIndex = typeof timeline?.day_index === "number"
        ? timeline.day_index
        : playerState?.timeline?.day_index ?? 1;
      const transitionText = typeof detail.transitionText === "string"
        && detail.transitionText.trim()
        ? detail.transitionText.trim()
        : deterministicDailyTransition(
          Math.max(0, nextDayIndex - 1),
          0,
          [],
          language,
        );
      beginTransition({
        transitionText,
        nextDate,
        choiceText: typeof detail.choiceText === "string" ? detail.choiceText.trim() : undefined,
      });
    };
    window.addEventListener("story2:daily-settlement", handleSettlement);
    return () => window.removeEventListener("story2:daily-settlement", handleSettlement);
  }, [beginTransition, language, playerState?.timeline?.current_date, playerState?.timeline?.day_index]);

  useEffect(() => {
    if (!isDailyTimeline) {
      setActive(null);
      return;
    }
    // A failed choice can still have yesterday's history in memory. Keep
    // its recovery action visible until the new settlement is confirmed.
    if (active || hasCurrentOptions || !["loading", "generating", "error"].includes(phase)) return;
    const timeline = playerState?.timeline;
    const history = playerState?.day_history || [];
    const latest = history.at(-1);
    if (
      !timeline
      || !latest
      || playerState?.current_event_data
      || timeline.day_index !== latest.day_index + 1
    ) return;
    beginTransition({
      choiceText: typeof latest.choice === "string" ? latest.choice.trim() : undefined,
      transitionText: transitionForHistoryEntry(latest, history, language),
      nextDate: timeline.current_date,
    });
  }, [active, beginTransition, hasCurrentOptions, isDailyTimeline, language, phase, playerState]);

  useEffect(() => {
    // The visual pause is for reading the transition, not a playback cue.
    // Even in sleep mode wait for the committed text and options.
    if (!active || (!minimumElapsed && !sleepMode)) return;
    if (phase === "options" && storyText.trim()) setActive(null);
  }, [active, minimumElapsed, sleepMode, phase, storyText]);

  useEffect(() => () => {
    if (timerRef.current !== null) window.clearTimeout(timerRef.current);
  }, []);

  return {
    active,
  };
}
