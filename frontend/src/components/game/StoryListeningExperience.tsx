"use client";

import {
  useCallback,
  useEffect,
  useEffectEvent,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ChangeEvent,
  type ReactNode,
} from "react";
import {
  BookOpenText,
  SlidersHorizontal,
  X,
  ChevronLeft,
  ChevronRight,
  Loader2,
  Pause,
  Play,
  RotateCcw,
} from "lucide-react";

import { Button } from "@/components/ui/button";
import { api } from "@/lib/api";
import { MEMBERSHIP_CHANGED } from "@/lib/membership";
import { pollStoryVoiceJob } from "@/lib/storyVoicePolling";
import { useStoryAudioFocus } from "./useStoryAudioFocus";
import { reportDiagnostic } from "@/lib/remote-log";
import { createVoiceStartup } from "@/lib/storyVoiceStartup";
import { createStoryVoiceProgressSession } from "@/lib/storyVoiceProgress";
import { createParagraphLocator } from "@/lib/storyVoicePosition";
import { splitStoryVoiceParagraphs } from "@/lib/storyVoiceTextHash";
import type {
  EventOption,
  ReadingContext,
  StoryVoiceReadingResponse,
  VoiceReadingJobResponse,
  VoiceReadingProgress,
  VoiceReadingSegment,
  MiniMaxVoiceOption,
  SpeechControls,
} from "@/lib/types";
import { cn } from "@/lib/utils";

import { BinarySettingRow } from "./BinarySettingRow";
import { SleepModeSetting } from "./SleepModeSetting";
import type { SleepDays, SleepMode } from "@/hooks/game/useSleepMode";
import { OptionCards } from "./OptionCards";
import { Sheet, SheetClose, SheetContent, SheetDescription, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import { createStoryAudioSession, playStoryAudio, StoryAudioBuffer, type StoryAudioSession } from "./StoryAudioBuffer";
import {
  chapterKey, DEFAULT_VOICE_ID, loadReadingInputs, preloadHistoryChapter, type HistoryChapterPreload, type PreparedReading,
} from "./historyChapterPreload";
import { StoryReadingPane } from "./StoryReadingPane";
import { StoryCastSettings, type Cast, type CastChange } from "./StoryCastSettings";
import { SpeechControlsEditor } from "./SpeechControlsEditor";
import { VoicePicker } from "./VoicePicker";

type ListeningStatus =
  | "preparing"
  | "ready"
  | "playing"
  | "paused"
  | "failed";

interface HistoryChapterNavigation {
  nextChapter?: ReadingContext;
  currentIndex: number;
  total: number;
  storyDate?: string | null;
  onPrevious: () => void | Promise<void>;
  onNext: () => void | Promise<void>;
  onBackToCurrent: () => void;
}

interface StoryListeningExperienceProps {
  context: ReadingContext;
  storyText: string;
  options: EventOption[];
  onSelectChoice: (index: number) => void | Promise<void>;
  sleepMode?: SleepMode;
  media?: ReactNode;
  historyNavigation?: HistoryChapterNavigation;
  audioSession?: StoryAudioSession;
  /** An accepted daily save can prepare media before its text is revealed. */
  deferPlayback?: boolean;
  /** Before /event confirmation we may only inspect existing recordings. */
  provisional?: boolean;
  onChapterComplete?: () => void | Promise<void>;
}

const SPEEDS = [0.75, 1, 1.25, 1.5];
const CHAPTER_PRELOAD_SECONDS = 12;
const BUFFERED_RETRY_MS = 1_500;
const STALL_WATCHDOG_MS = 8_000;
const PRELOAD_HEADROOM_SECONDS = 6;
const RECOVERY_REARM_MS = 5_000;

// A retained scene can have a different duration from its final chapter cue.
// Progress and the slider use cue time, while the media element uses file time.
type PlaybackSegment = VoiceReadingSegment & { cueScale?: number };

function hasPreloadHeadroom(audio: HTMLAudioElement) {
  const { buffered, currentTime, duration } = audio;
  // A disjoint range from a previous seek cannot feed the current position.
  for (let i = 0; i < buffered.length; i++) {
    if (buffered.start(i) > currentTime || buffered.end(i) < currentTime) continue;
    const end = buffered.end(i);
    return end >= duration - 0.05 || (currentTime > 0 && end - currentTime >= PRELOAD_HEADROOM_SECONDS);
  }
  // Some media engines play without reporting any ranges.
  return buffered.length === 0 && currentTime > 0 && audio.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA;
}

function clockTime(milliseconds: number) {
  const seconds = Math.floor(Math.max(0, milliseconds) / 1000);
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

function browserSpeechAvailable(): boolean {
  return (
    typeof window !== "undefined" &&
    typeof window.speechSynthesis !== "undefined" &&
    typeof window.SpeechSynthesisUtterance !== "undefined"
  );
}

function formatStoryDate(value?: string | null): string | null {
  const match = value?.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!match) return value || null;
  return `${match[1]}年${Number(match[2])}月${Number(match[3])}日`;
}

function buildBrowserSpeechSegments(
  paragraphs: string[],
  speed: number,
): VoiceReadingSegment[] {
  const durations = paragraphs.map((paragraph) =>
    Math.max(1_000, Math.round((paragraph.length * 70) / Math.max(speed, 0.1))),
  );
  let startMs = 0;
  return paragraphs.map((_, paragraphIndex) => {
    const durationMs = durations[paragraphIndex];
    const segment = {
      paragraph_index: paragraphIndex,
      status: "ready",
      audio_url: null,
      asset_id: null,
      duration_ms: durationMs,
      start_ms: startMs,
      end_ms: startMs + durationMs,
      media_type: "text/speech",
    } satisfies VoiceReadingSegment;
    startMs += durationMs;
    return segment;
  });
}

export function StoryListeningExperience(props: StoryListeningExperienceProps) {
  // A new edition must drop the old buffers before the next paint. An effect
  // runs too late: the settings/hash response can briefly remount stale media.
  const { game_id } = props.context;
  const session = useMemo(() => props.audioSession?.gameId === game_id
    ? props.audioSession : createStoryAudioSession(game_id), [props.audioSession, game_id]);
  const key = chapterKey(props.context, props.storyText);
  return <StoryListeningSession key={key} entryKey={key} {...props} audioSession={session} />;
}

function StoryListeningSession({
  entryKey,
  context,
  storyText,
  options,
  onSelectChoice,
  sleepMode,
  media,
  historyNavigation,
  audioSession,
  deferPlayback = false,
  provisional = false,
  onChapterComplete,
}: StoryListeningExperienceProps & { audioSession: StoryAudioSession; entryKey: string }) {
  const paragraphs = useMemo(() => splitStoryVoiceParagraphs(storyText), [storyText]);
  const audioRef = useRef<HTMLAudioElement | null>(null);
  const nextChapter = historyNavigation?.nextChapter;
  const nextKey = useMemo(() => nextChapter && chapterKey(nextChapter, nextChapter.text), [nextChapter]);
  const nextHost = useRef<HTMLSpanElement>(null);
  const upcoming = useRef<HistoryChapterPreload | null>(null);
  const [prepared, setPrepared] = useState<HistoryChapterPreload | null>(null);
  const initialReading = useRef<PreparedReading | null>(null);
  useLayoutEffect(() => () => audioSession.retainLastPlayer(), [audioSession]);
  const generationRef = useRef(0);
  const autoPlayRequestedRef = useRef(true);
  const focusLostRef = useRef(false);
  const [startup] = useState(() => createVoiceStartup(context.game_id, context.source_type === "history_round"));
  useLayoutEffect(() => {
    if (!deferPlayback) startup.reveal();
  }, [deferPlayback, startup]);
  const failedPreloadRef = useRef<HTMLAudioElement | null>(null);
  const blockedPreloadRef = useRef<HTMLAudioElement | null>(null);
  const autoReadRef = useRef(audioSession.autoRead);
  const pendingResumePositionRef = useRef<number | null>(0);
  const metadataSeekRef = useRef<{
    audio: HTMLAudioElement;
    positionMs: number;
    retried: boolean;
    sawReset?: boolean;
  } | null>(null);
  const pendingSavedProgressRef = useRef<{
    paragraphIndex: number;
    positionMs: number;
  } | null>(null);
  const lastProgressWriteRef = useRef(0);
  const activeParagraphRef = useRef(0);
  // A tap can arrive before either the settings or saved progress response.
  const requestedParagraphRef = useRef<number | null>(null);
  useLayoutEffect(() => {
    requestedParagraphRef.current = null;
  }, [context.game_id, context.day_index, context.attempt_id, context.source_type, storyText]);
  const playbackGenerationRef = useRef(0);
  const bufferedRetryRef = useRef<number | "retried" | null>(null);
  const recoveryTimerRef = useRef<number | null>(null);
  const recoveryStartPositionMsRef = useRef<number | null>(null);
  const playRequestRef = useRef<{
    id: number;
    audio: HTMLAudioElement;
    source: string;
    generation: number;
  } | null>(null);
  const latestPlayRequestIdRef = useRef(0);
  const playingAudioRef = useRef<{
    audio: HTMLAudioElement;
    source: string;
    generation: number;
  } | null>(null);
  const browserUtteranceRef = useRef<SpeechSynthesisUtterance | null>(null);
  const browserFallbackRef = useRef(false);
  const readingRef = useRef<{
    key: string; confirmed: boolean; progressLoaded: boolean; cachedSolo?: boolean;
  } | null>(null);
  const [pendingCastSource, setPendingCastSource] = useState<string | null>(null);
  const [providerChapterSource, setProviderChapterSource] = useState<string | null>(null);
  const providerSegmentsRef = useRef<PlaybackSegment[]>([]);
  const replacementPendingScenesRef = useRef(new Set<number>());
  const restoreProviderRef = useRef(false);
  const pollControllerRef = useRef<AbortController | null>(null);
  const progressSessionRef = useRef<ReturnType<typeof createStoryVoiceProgressSession> | null>(null);
  const finalSegmentEndedRef = useRef(false);
  const chapterCompletionNotifiedRef = useRef(false);
  const activeAudioSourceRef = useRef<string | null>(null);
  const mediaIsChapterRef = useRef(true);
  const recoveryProgressRef = useRef(new Map<number, number>());
  const [preloadFrom, setPreloadFrom] = useState<{ source: string; paragraph: number; target: string } | null>(null);
  const [playerRevision, setPlayerRevision] = useState(0);

  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [textHash, setTextHash] = useState("");
  const [paragraphHash, setParagraphHash] = useState("");
  const [hashedStory, setHashedStory] = useState<string | null>(null);
  const [segments, setSegments] = useState<PlaybackSegment[]>([]);
  const [jobId, setJobId] = useState<number | null>(null);
  const [status, setStatus] = useState<ListeningStatus>("preparing");
  const [errorMessage, setErrorMessage] = useState("");
  const [selectedVoice, setSelectedVoice] = useState(DEFAULT_VOICE_ID);
  const [voiceCatalog, setVoiceCatalog] = useState<MiniMaxVoiceOption[]>([]);
  const [speechControls, setSpeechControls] = useState<SpeechControls>();
  const [savingSpeech, setSavingSpeech] = useState(false);
  const [previewError, setPreviewError] = useState("");
  const speechControlsKey = JSON.stringify(speechControls);
  const [previewingVoice, setPreviewingVoice] = useState<string | null>(null);
  const previewAudioRef = useRef<HTMLAudioElement | null>(null);
  const [speed, setSpeed] = useState(1);
  const [autoRead, setAutoRead] = useState(audioSession.autoRead);
  const [sleepAvailable, setSleepAvailable] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    const refreshMembership = () => {
      void api.voice_reading.getSettings(controller.signal).then(settings => {
        if (!controller.signal.aborted) setSleepAvailable(settings.sleep_mode_available === true);
      }).catch(() => {});
    };
    window.addEventListener(MEMBERSHIP_CHANGED, refreshMembership);
    return () => {
      window.removeEventListener(MEMBERSHIP_CHANGED, refreshMembership);
      controller.abort();
    };
  }, []);
  const sleeping = sleepAvailable && sleepMode?.days != null;
  const restoreSleep = useEffectEvent((available: boolean) => {
    setSleepAvailable(available);
    if (!available && sleepMode?.days) sleepMode.onChange(null);
    return available && sleepMode?.days != null;
  });
  const [autoReadSave, setAutoReadSave] = useState(audioSession.latestSave);
  const [autoReadSaveFailed, setAutoReadSaveFailed] = useState(false);
  useEffect(() => {
    if (!autoReadSave) return;
    let active = true;
    void autoReadSave.then(saved => {
      if (active) setAutoReadSaveFailed(!saved);
    });
    return () => { active = false; };
  }, [autoReadSave]);
  const [activeParagraph, setActiveParagraph] = useState(0);
  const [positionMs, setPositionMs] = useState(0);
  const [transcriptOpen, setTranscriptOpen] = useState(true);
  const [cast, setCast] = useState<Cast | null>(null);
  const [castGame, setCastGame] = useState<number | null>(null);
  const settingsGeneration = useRef(0);
  const [settingsRetry, setSettingsRetry] = useState(0);
  const [reloadRequired, setReloadRequired] = useState(false);
  const [savingCast, setSavingCast] = useState(false);
  const [castError, setCastError] = useState("");
  const castRevision = cast?.enabled ? cast.revision : undefined;
  const castSuffix = castRevision == null ? "" : "-cast-" + castRevision;
  const progressHash = paragraphHash + castSuffix;
  const legacyProgressHash = textHash + castSuffix;
  const previewGeneration = useRef(0);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [choiceSheet, setChoiceSheet] = useState<"waiting" | "open" | "dismissed">("waiting");
  const hasChoices = !historyNavigation && options.length > 0;
  const transcriptId = useId();
  const [retryNonce, setRetryNonce] = useState(0);
  const [chapterMediaDurationMs, setChapterMediaDurationMs] = useState<number | null>(null);
  const [networkRetryRequired, setNetworkRetryRequired] = useState(false);
  const [reconnecting, setReconnecting] = useState(false);
  const [browserFallback, setBrowserFallback] = useState(false);
  const [providerFailed, setProviderFailed] = useState(false);
  const [slowRead, setSlowRead] = useState(false);
  const [connectionRetrying, setConnectionRetrying] = useState(false);
  const [providerReady, setProviderReady] = useState(false);
  // Keep the ended source mounted until the *next* paragraph is playable.
  // A retry may regenerate the preceding scene before the missing paragraph.
  const [endedSceneSource, setEndedSceneSource] = useState<string | null>(null);
  const queueAdvancePending = endedSceneSource !== null;
  useEffect(() => {
    if (sleepMode?.days && (status === "failed" || networkRetryRequired || (providerFailed && !browserFallback))) {
      sleepMode.onChange(null);
    }
  }, [sleepMode, status, networkRetryRequired, providerFailed, browserFallback]);

  const currentSegment = segments.find(
    (segment) => segment.paragraph_index === activeParagraph,
  );
  const stopPreview = useCallback(() => {
    previewGeneration.current++;
    const preview = previewAudioRef.current;
    if (preview) {
      preview.muted = true;
      preview.pause();
      previewAudioRef.current = null;
    }
    setPreviewingVoice(null);
    setPreviewError("");
  }, []);
  const previewVoice = async (voiceId: string, actorId?: string, controls?: SpeechControls, asPreset = false) => {
    setPreviewError("");
    if (status === "playing") handlePrimaryAction();
    else {
      autoPlayRequestedRef.current = false;
      cancelActivePlayback();
    }
    const token = ++previewGeneration.current;
    previewAudioRef.current?.pause();
    setPreviewingVoice(controls ? "speech-preview" : actorId ? actorId + "/" + (asPreset ? "preset/" : "") + voiceId : voiceId);
    try {
      const preview = actorId
        ? await api.voice_reading.preview(voiceId, {
            game_id: context.game_id, actor_id: actorId, ...(asPreset ? { as_preset: true } : {}),
          })
        : controls
          ? await api.voice_reading.preview(voiceId, { speech_controls: controls })
          : await api.voice_reading.preview(voiceId);
      if (token !== previewGeneration.current) return;
      const audio = new Audio(preview.audio_url);
      previewAudioRef.current = audio;
      audio.onplaying = () => {
        if (token === previewGeneration.current) claimFocus();
        else audio.pause();
      };
      audio.onended = () => { if (token === previewGeneration.current) setPreviewingVoice(null); };
      await audio.play();
    } catch {
      if (token !== previewGeneration.current) return;
      setPreviewingVoice(null);
      setPreviewError("音色试听失败，请稍后再试");
    }
  };
  const readySegments = segments.filter(segment => segment.audio_url);
  const allSegmentsPlayable = readySegments.length === paragraphs.length;
  const sceneQueueMode = !browserFallback && readySegments.length > 0 && (
    !allSegmentsPlayable || new Set(readySegments.map(segment => segment.audio_url)).size > 1 ||
    (providerChapterSource != null && readySegments[0].audio_url !== providerChapterSource) ||
    // Identical scenes can share a cache URL but each starts at zero.
    readySegments.some((segment, index) => index > 0 && segment.start_ms === 0)
  );
  const activeAudioSource = hashedStory !== storyText ? null
    : endedSceneSource ?? currentSegment?.audio_url ?? null;
  const mediaIsChapter = !sceneQueueMode || activeAudioSource === providerChapterSource;
  // Private audio responses are no-store. Keep the actual next element mounted
  // so React can promote it by URL, including a transition into chapter audio.
  const nextSegment = !mediaIsChapter && !queueAdvancePending
    ? segments.find(segment => segment.paragraph_index === activeParagraph + 1)
    : undefined;
  const candidateSource = nextSegment?.audio_url;
  const preloadEnabled = preloadFrom?.source === activeAudioSource && preloadFrom?.paragraph === activeParagraph &&
    preloadFrom?.target === candidateSource;
  const nextSource = preloadEnabled ? candidateSource : null;
  useLayoutEffect(() => {
    activeAudioSourceRef.current = activeAudioSource;
    mediaIsChapterRef.current = mediaIsChapter;
  }, [activeAudioSource, mediaIsChapter]);
  const segmentDuration = (segment: VoiceReadingSegment) =>
    segment.start_ms != null && segment.end_ms != null
      ? Math.max(0, segment.end_ms - segment.start_ms)
      : segment.duration_ms ?? 0;
  // Word timestamps belong to the recording still playing, even when the
  // seek bar has switched to the shorter or longer final chapter cue.
  const cueScale = currentSegment?.cueScale ?? 1;
  const recordingDurationMs = currentSegment ? segmentDuration(currentSegment) / cueScale : 0;
  const paragraphText = paragraphs[activeParagraph] ?? "";
  const wordCues = currentSegment?.word_cues;
  const locateCharacter = useMemo(
    () => createParagraphLocator(paragraphText, recordingDurationMs, wordCues),
    [paragraphText, recordingDurationMs, wordCues],
  );
  const declaredDurationMs = Math.max(
    0,
    ...segments.map((segment) => segment.end_ms ?? 0),
    segments.reduce((total, segment) => total + segmentDuration(segment), 0),
  );
  const totalDurationMs = chapterMediaDurationMs ?? (
    sceneQueueMode
      ? segments.reduce((total, segment) => total + segmentDuration(segment), 0)
      : declaredDurationMs
  );
  const elapsedBeforeCurrent = sceneQueueMode
    ? segments
      .filter((segment) => segment.paragraph_index < activeParagraph)
      .reduce((total, segment) => total + segmentDuration(segment), 0)
    : currentSegment?.start_ms
      ?? segments
        .filter((segment) => segment.paragraph_index < activeParagraph)
        .reduce((total, segment) => total + segmentDuration(segment), 0);
  const chapterPositionMs = Math.min(
    totalDurationMs,
    elapsedBeforeCurrent + positionMs,
  );


  const locateChapterPosition = (milliseconds: number) => {
    if (!mediaIsChapter) return {
      paragraphIndex: activeParagraphRef.current,
      paragraphPositionMs: milliseconds * (currentSegment?.cueScale ?? 1),
    };
    let locatedSegment: VoiceReadingSegment | undefined;
    for (const segment of segments) {
      if (segment.audio_url !== activeAudioSource || segment.start_ms == null) continue;
      if (!locatedSegment || segment.start_ms <= milliseconds) locatedSegment = segment;
    }
    const paragraphStartMs = locatedSegment?.start_ms ?? 0;
    return {
      paragraphIndex: locatedSegment?.paragraph_index ?? activeParagraphRef.current,
      paragraphPositionMs: Math.max(0, milliseconds - paragraphStartMs),
    };
  };

  const clearRecoveryWatchdog = () => {
    if (typeof bufferedRetryRef.current === "number") window.clearTimeout(bufferedRetryRef.current);
    bufferedRetryRef.current = null;
    if (recoveryTimerRef.current !== null) {
      window.clearTimeout(recoveryTimerRef.current);
      recoveryTimerRef.current = null;
    }
    recoveryStartPositionMsRef.current = null;
  };

  const recordAudioDiagnostic = (mediaState: string) => {
    if (["error", "stalled", "recovery_required", "automatic_recovery", "manual_recovery"].includes(mediaState)) {
      reportDiagnostic(`voice_media_${mediaState}`, {
        outcome: mediaState === "automatic_recovery" || mediaState === "manual_recovery" ? "retry" : "failed",
        phase: "playback", gameId: context.game_id, jobId: jobId ?? undefined,
        operationId: jobId === null ? undefined : `voice:${jobId}`,
        assetId: providerSegmentsRef.current.find(segment => segment.paragraph_index === activeParagraphRef.current)?.asset_id ?? undefined,
      });
    }
    const audio = audioRef.current;
    console.info("[StoryListeningExperience] audio", {
      paragraphIndex: activeParagraphRef.current,
      mediaState,
      currentTimeMs: Math.round((audio?.currentTime ?? 0) * 1000),
      observedAtMs: Date.now(),
    });
  };

  const cancelActivePlayback = ({ preserveSeek = false } = {}) => {
    if (!preserveSeek) metadataSeekRef.current = null;
    blockedPreloadRef.current = null;
    clearRecoveryWatchdog();
    playbackGenerationRef.current += 1;
    const audio = audioRef.current;
    if (audio) {
      audio.muted = true;
      audio.pause();
    }
    if (browserUtteranceRef.current && browserSpeechAvailable()) window.speechSynthesis.cancel();
    browserUtteranceRef.current = null;
    playRequestRef.current = null;
    playingAudioRef.current = null;
  };

  const claimFocus = useStoryAudioFocus(() => {
    // A later canplay, settings read or watchdog must not take the sound back.
    focusLostRef.current = true;
    autoPlayRequestedRef.current = false;
    requestedParagraphRef.current = null;
    cancelActivePlayback({ preserveSeek: true });
    stopPreview();
    setReconnecting(false);
    setStatus("paused");
  });

  const isCurrentAudio = (audio: HTMLAudioElement, source: string) =>
    audioRef.current === audio &&
    activeAudioSourceRef.current === source &&
    audio.getAttribute("src") === source;

  const discardNextChapter = useCallback(() => {
    upcoming.current?.cancel();
    upcoming.current = null;
  }, []);
  useLayoutEffect(() => discardNextChapter, [
    discardNextChapter, nextKey, autoRead, selectedVoice, speed, speechControlsKey, castRevision, settingsRetry,
    savingCast, savingSpeech, browserFallback,
  ]);

  const handOffNext = () => {
    if (!autoReadRef.current || !upcoming.current) return;
    audioSession.handOff(upcoming.current);
    upcoming.current = null;
  };

  const maybePreloadChapter = (audio: HTMLAudioElement) => {
    if (!nextChapter || !nextHost.current || !onChapterComplete || !autoReadRef.current ||
        context.source_type !== "history_round" || nextChapter.source_type !== "history_round" ||
        nextChapter.game_id !== context.game_id || !autoPlayRequestedRef.current ||
        playingAudioRef.current?.audio !== audio || audio.seeking || audio.paused || audio.ended ||
        !Number.isFinite(audio.duration) || audio.currentTime <= 0) return;
    // Keep bandwidth for the current chapter, including its last scene. A
    // short recording must play at least halfway before looking ahead.
    if ((!mediaIsChapter && activeParagraph !== paragraphs.length - 1) ||
        audio.duration - audio.currentTime > Math.min(CHAPTER_PRELOAD_SECONDS, audio.duration / 2)) {
      discardNextChapter();
      return;
    }
    if (upcoming.current || savingCast || savingSpeech || !hasPreloadHeadroom(audio)) return;
    upcoming.current = preloadHistoryChapter(nextChapter, audioSession, nextHost.current, { voice: selectedVoice, speed });
  };

  const maybePreloadNext = (audio: HTMLAudioElement, source: string) => {
    // A playing event can precede the first audible sample on WebKit. Give
    // the current scene priority, then keep its successor through reconnects.
    if (audioSession.singlePlayer || !candidateSource || candidateSource === source || preloadEnabled || audio.seeking ||
        !isCurrentAudio(audio, source) || !autoPlayRequestedRef.current ||
        playingAudioRef.current?.audio !== audio || !hasPreloadHeadroom(audio)) return;
    setPreloadFrom({ source, paragraph: activeParagraph, target: candidateSource });
  };

  // The next URL may arrive after the current scene has exhausted its buffer.
  const checkNewSource = useEffectEvent(() => {
    if (preloadFrom && !preloadEnabled) setPreloadFrom(null);
    if (audioRef.current && activeAudioSource) maybePreloadNext(audioRef.current, activeAudioSource);
  });
  useEffect(() => { checkNewSource(); }, [activeAudioSource, activeParagraph, candidateSource]);

  useEffect(() => {
    activeParagraphRef.current = activeParagraph;
  }, [activeParagraph]);

  useEffect(() => {
    let active = true;
    chapterCompletionNotifiedRef.current = false;
    setChoiceSheet("waiting");
    setSettingsLoaded(false);
    setReloadRequired(false);
    setSavingCast(false);
    setSavingSpeech(false);
    setCast(null);
    setCastGame(null);
    const warm = context.source_type === "current_story" ? audioSession.takeInputs(context.story_date) : null;
    const controller = warm?.controller ?? new AbortController();
    const restoreAutoRead = warm?.restoreAutoRead ?? audioSession.beginSettingsRead();
    const incoming = audioSession.takeChapter(entryKey);
    const read = async () => {
      const preload = incoming?.claim() ?? null;
      if (!active) return;
      if (!preload) incoming?.cancel();
      const { settings, hash, cast: savedCast, layoutHash, catalog, voice, speed: rate } =
        preload?.inputs ?? await loadReadingInputs(context.game_id, storyText, paragraphs, controller.signal, warm?.result);
      if (!active) return;
      initialReading.current = preload;
      setPrepared(preload ? incoming : null);
      setSelectedVoice(voice);
      setVoiceCatalog(catalog);
      setSpeechControls(settings.speech_controls);
      setSpeed(rate);
      const enabled = restoreAutoRead(settings.auto_read_enabled);
      const continueSleep = restoreSleep(settings.sleep_mode_available === true);
      setAutoRead(enabled);
      autoReadRef.current = enabled;
      autoPlayRequestedRef.current = requestedParagraphRef.current !== null ||
        ((enabled || continueSleep) && !focusLostRef.current);
      setCast(savedCast);
      setCastGame(context.game_id);
      setCastError("");
      setTextHash(hash);
      setParagraphHash(layoutHash);
      setHashedStory(storyText);
      setSettingsLoaded(true);
    };
    void read().catch(() => {
      if (!active) return;
      setStatus("failed");
      setReloadRequired(true);
      setErrorMessage("无法读取朗读设置，请重试");
    });
    return () => {
      active = false;
      incoming?.cancel();
      controller.abort();
      settingsGeneration.current += 1;
      generationRef.current += 1;
      clearRecoveryWatchdog();
      playbackGenerationRef.current += 1;
      playRequestRef.current = null;
      playingAudioRef.current = null;
      stopPreview();
      if (browserUtteranceRef.current && browserSpeechAvailable()) window.speechSynthesis.cancel();
      browserUtteranceRef.current = null;
    };
  }, [audioSession, entryKey, context.game_id, context.source_type, context.story_date, paragraphs, storyText, stopPreview, settingsRetry]);

  useEffect(() => {
    if (!settingsOpen || !cast?.enabled || !jobId) return;
    const controller = new AbortController();
    void api.voice_reading.getCast(context.game_id, controller.signal).then(data => {
      if (!controller.signal.aborted && data.revision === castRevision) setCast(data);
    }).catch(() => { if (!controller.signal.aborted) setCastError("人物列表暂时无法更新"); });
    return () => controller.abort();
  }, [settingsOpen, cast?.enabled, castRevision, context.game_id, jobId, providerReady]);

  const revealChoices = () => {
    if (hasChoices && choiceSheet === "waiting") setChoiceSheet("open");
  };

  const notifyChapterComplete = useEffectEvent((played: boolean) => {
    if (sleeping && sleepMode) {
      if (chapterCompletionNotifiedRef.current) return;
      chapterCompletionNotifiedRef.current = true;
      if (played && hasChoices && !provisional && !deferPlayback && choiceSheet !== "open") {
        if (sleepMode.advance()) {
          generationRef.current += 1;
          pollControllerRef.current?.abort();
          return;
        }
      } else {
        sleepMode.onChange(null);
      }
    }
    revealChoices();
    if (!autoReadRef.current || chapterCompletionNotifiedRef.current) return;
    chapterCompletionNotifiedRef.current = true;
    if (onChapterComplete) handOffNext();
    void onChapterComplete?.();
  });

  const enableBrowserFallback = () => {
    if (!browserSpeechAvailable()) {
      setStatus("failed");
      setErrorMessage("高质量语音生成失败，当前浏览器也不支持语音朗读");
      return;
    }
    cancelActivePlayback();
    browserFallbackRef.current = true;
    setBrowserFallback(true);
    if (queueAdvancePending) {
      setEndedSceneSource(null);
      setActiveParagraph(activeParagraph + 1);
      setPositionMs(0);
    }
    setSegments(buildBrowserSpeechSegments(paragraphs, speed));
    setChapterMediaDurationMs(null);
    setStatus("ready");
    setErrorMessage("高质量语音暂时不可用，已切换浏览器朗读");
  };

  const applyJob = useCallback((job: VoiceReadingJobResponse) => {
    const sharedAudioUrl = job.segments.length > 1 && job.segments.every((segment) => segment.audio_url === job.segments[0].audio_url)
      ? job.segments[0].audio_url : null;
    const chapterAudioUrl = job.status === "ready" ? job.audio_url ?? sharedAudioUrl : null;
    if (chapterAudioUrl) setProviderChapterSource(chapterAudioUrl);
    const previous = providerSegmentsRef.current;
    let chapterPlaybackStarted = false;
    const normalizedSegments = job.segments.length === 0 ? previous : job.segments.map((segment) => {
      const buffered = previous.find((value) => value.paragraph_index === segment.paragraph_index && value.audio_url);
      if (buffered && !segment.audio_url && segment.status !== "ready") {
        replacementPendingScenesRef.current.add(segment.paragraph_index);
      }
      // Retain the current buffer while its replacement is absent. Once ready,
      // accept a regenerated scene or the completed chapter from a retry.
      // Once playback enters the chapter, all later paragraphs must share its
      // clock. A retained scene after a chapter cue would reintroduce local
      // start_ms=0 and could switch the source while crossing a chapter cue.
      const replacement = chapterAudioUrl && (chapterPlaybackStarted || replacementPendingScenesRef.current.has(segment.paragraph_index))
        ? { ...segment, audio_url: chapterAudioUrl }
        : segment.audio_url && segment.audio_url !== chapterAudioUrl
          ? segment
          : null;
      if (replacement) {
        if (replacement.audio_url === chapterAudioUrl) chapterPlaybackStarted = true;
        if (replacement.audio_url !== buffered?.audio_url) {
          replacementPendingScenesRef.current.delete(segment.paragraph_index);
        }
        if (
          buffered && buffered.audio_url !== replacement.audio_url &&
          segment.paragraph_index === activeParagraphRef.current &&
          buffered.audio_url === activeAudioSourceRef.current &&
          !browserFallbackRef.current && audioRef.current &&
          pendingSavedProgressRef.current === null
        ) {
          // A pending seek/recovery still uses the old source's clock. Preserve
          // that intent as paragraph-local progress before loading new cues.
          const resumeMs = pendingResumePositionRef.current ?? audioRef.current.currentTime * 1000;
          pendingSavedProgressRef.current = {
            paragraphIndex: segment.paragraph_index,
            positionMs: mediaIsChapterRef.current
              ? Math.max(0, resumeMs - (buffered.start_ms ?? 0))
              : resumeMs * (buffered.cueScale ?? 1),
          };
          pendingResumePositionRef.current = null;
          setChapterMediaDurationMs(null);
        }
        return replacement;
      }
      const retained = buffered ?? (segment.audio_url || !chapterAudioUrl ? segment : { ...segment, audio_url: chapterAudioUrl });
      if (chapterAudioUrl && retained.audio_url === chapterAudioUrl) chapterPlaybackStarted = true;
      // Keep the original audio element, but use the final chapter's cue
      // boundaries for the progress bar and seeks across mixed sources.
      if (chapterAudioUrl && retained.audio_url !== chapterAudioUrl &&
          segment.start_ms != null && segment.end_ms != null) {
        const cueDuration = segment.end_ms - segment.start_ms;
        const cueScale = retained.duration_ms && cueDuration > 0 ? cueDuration / retained.duration_ms : 1;
        const previousScale = buffered?.cueScale ?? 1;
        if (cueScale !== previousScale && buffered?.audio_url === activeAudioSourceRef.current &&
            segment.paragraph_index === activeParagraphRef.current && !browserFallbackRef.current &&
            pendingSavedProgressRef.current === null) {
          // A paused scene won't emit another timeupdate when the chapter arrives.
          setPositionMs(ms => ms / previousScale * cueScale);
        }
        return { ...retained, start_ms: segment.start_ms, end_ms: segment.end_ms, cueScale };
      }
      return retained;
    });
    providerSegmentsRef.current = normalizedSegments;
    const complete = job.status === "ready" && normalizedSegments.length === paragraphs.length
      && normalizedSegments.every(segment => segment.audio_url);
    const failed = job.status === "failed" || (job.status === "ready" && !complete);
    setProviderFailed(failed);
    setProviderReady(complete);
    if (browserFallbackRef.current) return;
    setSegments(normalizedSegments);
    const playable = normalizedSegments.some((segment) => segment.audio_url);
    setStatus((current) => {
      if (current === "playing" || current === "paused") return current;
      return playable ? "ready" : failed ? "failed" : "preparing";
    });
  }, [paragraphs.length]);

  useEffect(() => {
    const narratableSource =
      context.source_type === "current_story" || context.source_type === "history_round";
    if (castGame !== context.game_id || !settingsLoaded || !textHash || hashedStory !== storyText || !narratableSource) return;
    const generation = ++generationRef.current;
    let active = true;
    const controller = new AbortController();
    pollControllerRef.current = controller;
    const identity = {
      game_id: context.game_id,
      day_index: context.day_index ?? 0,
      text_hash: progressHash,
      voice_id: selectedVoice,
      speed,
    };
    const identityKey = JSON.stringify([identity, speechControlsKey, context.attempt_id, context.stage, context.week, context.round_number, context.story_date]);
    // A lost POST still belongs to the same listening session. Retrying it
    // must not displace live browser speech or reset an explicit pause.
    const previous = readingRef.current?.key === identityKey ? readingRef.current : null;
    if (previous?.cachedSolo && !provisional && retryNonce === 0) return;
    // Retry permission is consumed by each POST. Bookmark restoration
    // belongs to the whole session, even if a later response is lost.
    const progressLoaded = previous?.progressLoaded ?? false;
    readingRef.current = { key: identityKey, confirmed: false, progressLoaded };
    setProviderFailed(false);
    setConnectionRetrying(false);
    if (!previous) {
      setPendingCastSource(null);
      metadataSeekRef.current = null;
      providerSegmentsRef.current = [];
      replacementPendingScenesRef.current.clear();
      setProviderChapterSource(null);
      restoreProviderRef.current = false;
      setProviderReady(false);
      setJobId(null);
      setStatus("preparing");
      setErrorMessage("");
      browserFallbackRef.current = false;
      setBrowserFallback(false);
      setSegments([]);
      const requested = requestedParagraphRef.current;
      setActiveParagraph(requested ?? 0);
      setPositionMs(0);
      pendingResumePositionRef.current = requested === null ? 0 : null;
      pendingSavedProgressRef.current = requested === null ? null : { paragraphIndex: requested, positionMs: 0 };
      recoveryProgressRef.current.clear();
      setPreloadFrom(null);
      finalSegmentEndedRef.current = false;
      setChapterMediaDurationMs(null);
      setNetworkRetryRequired(false);
      setReconnecting(false);
      setEndedSceneSource(null);
    } else if (retryNonce > 0) {
      if (!browserFallbackRef.current && !providerSegmentsRef.current.some(segment => segment.audio_url)) {
        setStatus("preparing");
      }
      // The worker may invalidate and rebuild a cached scene between polls.
      // Keep it playable for now, but accept the retry's final chapter even
      // when no intermediate response exposed that invalidation.
      for (const segment of providerSegmentsRef.current) {
        if (segment.audio_url) replacementPendingScenesRef.current.add(segment.paragraph_index);
      }
    }

    const incoming = initialReading.current;
    initialReading.current = null;
    setSlowRead(false);
    const slowTimer = window.setTimeout(() => {
      if (!provisional && active && generation === generationRef.current) setSlowRead(true);
    }, 2_000);
    const run = async () => {
      try {
        const prefetched = incoming ? await incoming.reading : null;
        if (!active || generation !== generationRef.current) return;
        const read = provisional ? api.voice_reading.lookupCurrent : api.voice_reading.requestReading;
        const response: StoryVoiceReadingResponse = prefetched?.job ?? await read({
          include_progress: !progressLoaded && !prefetched && !(provisional && castRevision != null),
          context: {
            source_type: context.source_type,
            game_id: context.game_id,
            week: context.week,
            round_number: context.round_number,
            stage: context.stage,
            attempt_id: context.attempt_id,
            day_index: context.day_index,
            story_date: context.story_date,
            text: storyText,
            text_hash: textHash,
          },
          ...(castRevision == null ? {} : { cast_revision: castRevision }),
          voice_id: selectedVoice,
          speed,
          auto_play: autoReadRef.current,
          force_retry: Boolean(previous?.confirmed && retryNonce > 0),
        }, controller.signal);
        if (!active || generation !== generationRef.current) return;
        if (provisional && castRevision != null) {
          // The cast can change before /event confirms the text. Warm only
          // the bytes, never expose tentative segments to playback or seeks.
          window.clearTimeout(slowTimer);
          setPendingCastSource(response.segments[0]?.audio_url ?? response.audio_url ?? null);
          return;
        }
        let progress = prefetched ? prefetched.progress : response.progress;
        if (!progressLoaded && progress === undefined) {
          // Rolling deployments can still return a job without a bookmark.
          progress = await api.voice_reading.getProgress({
            ...identity, legacy_text_hash: legacyProgressHash,
          }, controller.signal).catch((error: unknown) => {
            if (active && !controller.signal.aborted && (error as { status?: number })?.status !== 404) {
              console.warn("[StoryListeningExperience] Progress recovery unavailable", error);
            }
            return null;
          });
        }
        if (!active || generation !== generationRef.current) return;
        setPendingCastSource(null);
        readingRef.current = { key: identityKey, confirmed: true, progressLoaded: true, cachedSolo: provisional };
        if (!progressLoaded && progress && !progress.completed && !browserFallbackRef.current && requestedParagraphRef.current === null) {
          const paragraphIndex = Math.min(progress.paragraph_index, Math.max(0, paragraphs.length - 1));
          setActiveParagraph(paragraphIndex);
          setPositionMs(progress.position_ms);
          pendingSavedProgressRef.current = { paragraphIndex, positionMs: progress.position_ms };
          pendingResumePositionRef.current = null;
        }
        window.clearTimeout(slowTimer);
        setSlowRead(false);
        startup.reading(response.job_id, Boolean(response.segments[0]?.audio_url || (response.status === "ready" && response.audio_url)));
        setJobId(response.job_id);
        applyJob(response);

        await pollStoryVoiceJob(response, controller.signal, (job) => {
          if (active && generation === generationRef.current) applyJob(job);
        }, (retrying) => {
          if (active && generation === generationRef.current) setConnectionRetrying(retrying);
        }, () => browserFallbackRef.current, { gameId: context.game_id }, () => autoPlayRequestedRef.current);
      } catch (error) {
        if (!active || generation !== generationRef.current) return;
        window.clearTimeout(slowTimer);
        setSlowRead(false);
        // Cache misses and older servers defer work to the confirmed read.
        if (provisional) return;
        setPendingCastSource(null);
        reportDiagnostic("voice_request_failed", { phase: "request", gameId: context.game_id });
        if ((error as { status?: number })?.status === 409 && castRevision != null) {
          setReloadRequired(true);
          setStatus("failed");
          setErrorMessage("人物配音已更新，请重新读取朗读设置。");
          return;
        }
        setConnectionRetrying(false);
        setProviderFailed(true);
        if (!browserFallbackRef.current && !providerSegmentsRef.current.some(segment => segment.audio_url)) {
          setStatus("failed");
        }
      }
    };
    void run();
    return () => {
      window.clearTimeout(slowTimer);
      active = false;
      incoming?.cancel();
      controller.abort();
    };
  }, [
    applyJob,
    startup,
    provisional,
    castGame,
    castRevision,
    progressHash,
    legacyProgressHash,
    context.attempt_id,
    context.day_index,
    context.game_id,
    context.round_number,
    context.source_type,
    context.stage,
    context.story_date,
    context.week,
    paragraphs.length,
    retryNonce,
    selectedVoice,
    speechControlsKey,
    settingsLoaded,
    hashedStory,
    speed,
    storyText,
    textHash,
  ]);

  useLayoutEffect(() => {
    const session = createStoryVoiceProgressSession();
    progressSessionRef.current = session;
    return () => {
      session.release();
      progressSessionRef.current = null;
    };
  }, [context.attempt_id, context.day_index, context.game_id, context.round_number, context.source_type, context.stage, context.story_date, context.week, selectedVoice, speed, storyText, textHash, progressHash]);

  const persistProgress = useCallback(
    (paragraphIndex: number, milliseconds: number, completed = false, retainAfterRelease = false) => {
      if (!textHash || hashedStory !== storyText) return;
      const progress: VoiceReadingProgress = {
        game_id: context.game_id,
        day_index: context.day_index ?? 0,
        story_date: context.story_date,
        text_hash: progressHash,
        voice_id: selectedVoice,
        speed,
        paragraph_index: paragraphIndex,
        position_ms: Math.max(0, Math.round(milliseconds)),
        completed,
      };
      progressSessionRef.current?.write(progress, retainAfterRelease);
    },
    [context.day_index, context.game_id, context.story_date, hashedStory, selectedVoice, speed, storyText, textHash, progressHash],
  );

  const restoreProvider = (paragraphIndex: number) => {
    const complete = paragraphIndex >= paragraphs.length;
    const nextIndex = Math.min(paragraphIndex, paragraphs.length - 1);
    const providerSegments = providerSegmentsRef.current;
    // The user can switch back before speechSynthesis delivers onstart.
    // Invalidate callbacks before cancel(), which can itself fire onend.
    if (browserUtteranceRef.current) {
      playbackGenerationRef.current += 1;
      window.speechSynthesis.cancel();
    }
    browserFallbackRef.current = false;
    setBrowserFallback(false);
    browserUtteranceRef.current = null;
    setSegments(providerSegments);
    setChapterMediaDurationMs(null);
    setActiveParagraph(nextIndex);
    activeParagraphRef.current = nextIndex;
    setPositionMs(0);
    pendingSavedProgressRef.current = { paragraphIndex: nextIndex, positionMs: 0 };
    pendingResumePositionRef.current = null;
    finalSegmentEndedRef.current = complete;
    if (complete) autoPlayRequestedRef.current = false;
    setStatus(autoPlayRequestedRef.current ? "ready" : "paused");
    setErrorMessage("");
  };

  const speakBrowserParagraph = (paragraphIndex: number) => {
    if (!browserFallbackRef.current || !browserSpeechAvailable()) return;
    const text = paragraphs[paragraphIndex];
    if (!text) return;
    const generation = ++playbackGenerationRef.current;
    window.speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = "zh-CN";
    utterance.rate = speed;
    const chineseVoice = window.speechSynthesis
      .getVoices()
      .find((voice) => voice.lang.toLowerCase().startsWith("zh"));
    if (chineseVoice) utterance.voice = chineseVoice;
    let started = false;
    utterance.onstart = () => {
      if (generation !== playbackGenerationRef.current) return;
      started = true;
      claimFocus();
      setActiveParagraph(paragraphIndex);
      activeParagraphRef.current = paragraphIndex;
      setPositionMs(0);
      setStatus("playing");
      setErrorMessage("");
    };
    const duration = segments.find((segment) => segment.paragraph_index === paragraphIndex)?.duration_ms ?? 0;
    utterance.onboundary = (event) => {
      if (generation !== playbackGenerationRef.current) return;
      setPositionMs(Math.round(duration * event.charIndex / text.length));
    };
    utterance.onend = () => {
      if (generation !== playbackGenerationRef.current) return;
      const chapterComplete = paragraphIndex === paragraphs.length - 1;
      persistProgress(paragraphIndex, duration, chapterComplete, chapterComplete);
      if (restoreProviderRef.current) {
        restoreProviderRef.current = false;
        restoreProvider(paragraphIndex + 1);
        if (paragraphIndex === paragraphs.length - 1) notifyChapterComplete(started);
        return;
      }
      if (paragraphIndex < paragraphs.length - 1 && autoPlayRequestedRef.current) {
        const nextParagraph = paragraphIndex + 1;
        setActiveParagraph(nextParagraph);
        activeParagraphRef.current = nextParagraph;
        setPositionMs(0);
        speakBrowserParagraph(nextParagraph);
        return;
      }
      autoPlayRequestedRef.current = false;
      finalSegmentEndedRef.current = chapterComplete;
      setPositionMs(duration);
      setStatus("ready");
      if (paragraphIndex === paragraphs.length - 1) notifyChapterComplete(started);
    };
    utterance.onerror = (event) => {
      if (generation !== playbackGenerationRef.current) return;
      if (event.error === "canceled" || event.error === "interrupted") return;
      setStatus("failed");
      setErrorMessage("浏览器语音朗读失败，请点击重试");
    };
    browserUtteranceRef.current = utterance;
    window.speechSynthesis.speak(utterance);
  };

  const playAudio = (audio: HTMLAudioElement, source: string, force = false) => {
    if (!isCurrentAudio(audio, source)) {
      audio.pause();
      return;
    }
    const playbackGeneration = playbackGenerationRef.current;
    const playingAudio = playingAudioRef.current;
    if (
      !force &&
      playingAudio &&
      playingAudio.audio === audio &&
      playingAudio.source === source &&
      playingAudio.generation === playbackGeneration
    ) {
      return;
    }
    if (!force && !audio.paused) return;
    const pendingRequest = playRequestRef.current;
    if (
      !force &&
      pendingRequest &&
      pendingRequest.audio === audio &&
      pendingRequest.source === source &&
      pendingRequest.generation === playbackGeneration
    ) {
      return;
    }
    if (force && pendingRequest?.audio === audio) {
      // A trusted tap may replace a pending autoplay. Stop its decoder
      // before opening the output again on this same element.
      audio.muted = true;
      audio.pause();
    }
    const request = {
      id: latestPlayRequestIdRef.current + 1,
      audio,
      source,
      generation: playbackGeneration,
    };
    latestPlayRequestIdRef.current = request.id;
    playRequestRef.current = request;
    blockedPreloadRef.current = null;
    // play() can stay pending indefinitely without waiting, error or playing.
    armRecoveryWatchdog(audio, source);
    const staleRequest = () => {
      // A keyed chapter change can hand the same element to another player.
      // Only pause a detached buffer or our own cancelled generation.
      if (!isCurrentAudio(audio, source)) {
        if (!audio.isConnected) audio.pause();
        return true;
      }
      if (latestPlayRequestIdRef.current !== request.id) return true;
      if (playbackGeneration === playbackGenerationRef.current) return false;
      audio.pause();
      return true;
    };
    if (previewAudioRef.current || previewingVoice) stopPreview();
    const resumeMs = pendingResumePositionRef.current;
    if (resumeMs && audio.readyState === HTMLMediaElement.HAVE_NOTHING) {
      // load() resets the old clock. Set the default start *before* play,
      // retaining the target for engines that need metadata to apply it.
      try { audio.currentTime = resumeMs / 1000; } catch { /* Retry on loadedmetadata. */ }
    }
    audio.muted = false;
    startup.attempt();
    void playStoryAudio(audio).then(() => {
      // Keep canplay from starting a second request until playing takes ownership.
      staleRequest();
    }).catch((error: unknown) => {
      if (playRequestRef.current?.id === request.id) playRequestRef.current = null;
      if (staleRequest()) return;
      setReconnecting(false);
      setStatus("ready");
      if ((error instanceof DOMException || error instanceof Error) && error.name === "NotAllowedError") {
        setPreloadFrom(null);
        clearRecoveryWatchdog();
        if (audioSession.recoverDeniedPlay(audio)) {
          preserveMediaPosition(audio);
          setPlayerRevision(revision => revision + 1);
          return;
        }
        autoPlayRequestedRef.current = false;
        startup.blocked();
        blockedPreloadRef.current = audio;
        setErrorMessage("语音已就绪，点播放继续朗读");
        if (audio.error) scheduleRecoveryWatchdog(audio, source, "error");
      } else {
        setErrorMessage("朗读未能开始，请点播放重试");
      }
      if (sleepAvailable) sleepMode?.onChange(null);
    });
  };

  const restoreMetadataPosition = (audio: HTMLAudioElement) => {
    const durationMs = Math.round(audio.duration * 1000);
    if (Number.isFinite(durationMs) && durationMs > 0) {
      if (mediaIsChapter) setChapterMediaDurationMs(durationMs);
    }
    if (pendingSavedProgressRef.current !== null) {
      const saved = pendingSavedProgressRef.current;
      const savedSegment = segments.find(
        (segment) => segment.paragraph_index === saved.paragraphIndex,
      );
      if (savedSegment?.start_ms != null) {
        const cueDuration = segmentDuration(savedSegment);
        const positionMs = cueDuration > 0 ? Math.min(saved.positionMs, cueDuration) : saved.positionMs;
        pendingResumePositionRef.current = mediaIsChapter
          ? savedSegment.start_ms + positionMs
          : positionMs / (savedSegment.cueScale ?? 1);
        pendingSavedProgressRef.current = null;
      }
    }
    if (pendingResumePositionRef.current !== null) {
      const resumeMs = Number.isFinite(durationMs) && durationMs > 0
        ? Math.min(Math.max(0, pendingResumePositionRef.current), durationMs)
        : Math.max(0, pendingResumePositionRef.current);
      const resumePosition = locateChapterPosition(resumeMs);
      metadataSeekRef.current = resumeMs > 0 ? { audio, positionMs: resumeMs, retried: false } : null;
      // Even a seek to zero can interrupt a pending start on a fresh source.
      if (audio.currentTime !== resumeMs / 1000) audio.currentTime = resumeMs / 1000;
      activeParagraphRef.current = resumePosition.paragraphIndex;
      setActiveParagraph(resumePosition.paragraphIndex);
      setPositionMs(resumePosition.paragraphPositionMs);
      pendingResumePositionRef.current = null;
    }
  };

  // WebKit can expose the requested time during a seek, then settle at zero
  // when the first bytes finish loading. Correct that once without calling play().
  const confirmMetadataSeek = (
    audio: HTMLAudioElement, source: string,
    event: "seeking" | "seeked" | "canplay" | "timeupdate" | "manual",
  ) => {
    const seek = metadataSeekRef.current;
    if (!seek || seek.audio !== audio || !isCurrentAudio(audio, source) || audio.error) return;
    // If a reset overlaps the first seek, WebKit can report the old target
    // in seeked and then settle at zero with only a final timeupdate.
    if (audio.currentTime === 0 && (event === "seeking" || audio.seeking)) seek.sawReset = true;
    if (event === "seeking" || audio.seeking) return;
    if (audio.currentTime > 0) {
      if (event === "seeked" && !seek.sawReset) metadataSeekRef.current = null;
    } else if ((!seek.retried || event === "manual") && audio.readyState >= HTMLMediaElement.HAVE_METADATA) {
      seek.retried = true;
      seek.sawReset = false;
      audio.currentTime = seek.positionMs / 1000;
    }
  };

  const activateBufferedAudio = useEffectEvent((
    audio: HTMLAudioElement,
    source: string,
  ) => {
    // A new job snapshot may change cue layout before queue advance commits.
    if (queueAdvancePending) return;
    const shouldPlay = autoPlayRequestedRef.current && !networkRetryRequired;
    const failedPreload = failedPreloadRef.current === audio;
    failedPreloadRef.current = null;
    if (failedPreload && audio.error && shouldPlay) {
      // The speculative request already failed while the last scene played.
      audio.load();
      playAudio(audio, source, true);
      return;
    }
    if (audio.readyState >= HTMLMediaElement.HAVE_METADATA) {
      restoreMetadataPosition(audio);
    }
    // A cached failure can arrive between mounting the element and this
    // effect. Source activation clears the earlier timer, so recheck it.
    if (audio.error && shouldPlay) {
      scheduleRecoveryWatchdog(audio, source, "error");
      return;
    }
    // Some browsers defer buffering until play() is requested. Metadata still restores the saved position.
    if (shouldPlay) playAudio(audio, source);
  });

  // A cached source can emit canplay before passive effects. That request
  // and the subsequent autoplay must share one playback generation.
  useLayoutEffect(() => {
    const audio = audioRef.current;
    if (!audio || !activeAudioSource) return;
    requestedParagraphRef.current = null;
    clearRecoveryWatchdog();
    playbackGenerationRef.current += 1;
    return () => {
      clearRecoveryWatchdog();
      playbackGenerationRef.current += 1;
      if (playRequestRef.current?.audio === audio) playRequestRef.current = null;
      if (playingAudioRef.current?.audio === audio) playingAudioRef.current = null;
      if (blockedPreloadRef.current === audio) blockedPreloadRef.current = null;
      if (metadataSeekRef.current?.audio === audio) metadataSeekRef.current = null;
      audio.pause();
    };
  }, [activeAudioSource, playerRevision]);

  // Two consecutive independent scenes can reuse the same audio element.
  // A chapter cue, in contrast, must never restart the chapter clock.
  const sceneIndex = mediaIsChapter ? null : activeParagraph;
  useEffect(() => {
    const audio = audioRef.current;
    if (!deferPlayback && audio && activeAudioSource) activateBufferedAudio(audio, activeAudioSource);
  }, [activeAudioSource, sceneIndex, playerRevision, deferPlayback]);

  useEffect(() => {
    if (!queueAdvancePending) return;
    const nextSegment = segments.find(segment => segment.paragraph_index === activeParagraph + 1);
    if (!nextSegment?.audio_url) return;
    setEndedSceneSource(null);
    pendingSavedProgressRef.current = { paragraphIndex: nextSegment.paragraph_index, positionMs: 0 };
    pendingResumePositionRef.current = null;
    setActiveParagraph(nextSegment.paragraph_index);
    activeParagraphRef.current = nextSegment.paragraph_index;
    setPositionMs(0);
    // Waiting for bytes is not new playback intent. Another reader or the
    // user may have paused us between the previous end and this response.
    finalSegmentEndedRef.current = false;
    if (autoPlayRequestedRef.current) persistProgress(nextSegment.paragraph_index, 0);
  }, [activeParagraph, persistProgress, queueAdvancePending, segments]);

  const chooseParagraph = (index: number) => {
    startup.manual();
    const targetSegment = segments.find((segment) => segment.paragraph_index === index);
    // A tap on the active source plays it synchronously below. A tap on a
    // queued paragraph may arrive before the first play request settles.
    const currentPlayer = targetSegment?.audio_url === activeAudioSource ? audioRef.current : null;
    if (!browserFallback && (!autoPlayRequestedRef.current || (!currentPlayer && !playingAudioRef.current))) {
      audioSession.prepare("manual", currentPlayer, sceneQueueMode);
    }
    const targetPositionMs = !targetSegment?.audio_url ? null
      : sceneQueueMode && targetSegment.audio_url !== providerChapterSource ? 0 : targetSegment.start_ms;
    requestedParagraphRef.current = browserFallback || targetSegment?.audio_url ? null : index;
    setEndedSceneSource(null);
    if (!browserFallback) {
      setStatus(targetSegment?.audio_url ? "ready" : "preparing");
      if (!reloadRequired) setErrorMessage("");
    }
    cancelActivePlayback();
    setActiveParagraph(index);
    activeParagraphRef.current = index;
    setPositionMs(0);
    pendingSavedProgressRef.current = targetPositionMs == null
      ? { paragraphIndex: index, positionMs: 0 }
      : null;
    pendingResumePositionRef.current = targetPositionMs ?? null;
    autoPlayRequestedRef.current = true;
    finalSegmentEndedRef.current = false;
    setNetworkRetryRequired(false);
    setReconnecting(false);
    persistProgress(index, 0);
    if (browserFallback) {
      speakBrowserParagraph(index);
      return;
    }
    const audio = audioRef.current;
    if (
      audio &&
      activeAudioSource &&
      targetSegment?.audio_url === activeAudioSource
    ) {
      if (audio.error) {
        audio.load();
      } else if (targetPositionMs != null && audio.readyState >= HTMLMediaElement.HAVE_METADATA) {
        audio.currentTime = targetPositionMs / 1000;
        pendingResumePositionRef.current = null;
      }
      // Preserve the user gesture even if metadata still needs to arrive.
      playAudio(audio, activeAudioSource, true);
    }
  };

  const handleEnded = (audio: HTMLAudioElement, source: string) => {
    if (!isCurrentAudio(audio, source) || !autoPlayRequestedRef.current || queueAdvancePending) {
      audio.pause();
      return;
    }
    clearRecoveryWatchdog();
    metadataSeekRef.current = null;
    recordAudioDiagnostic("ended");
    const playing = playingAudioRef.current;
    const played = playing?.audio === audio && playing.source === source &&
      playing.generation === playbackGenerationRef.current;
    playRequestRef.current = null;
    playingAudioRef.current = null;
    playbackGenerationRef.current += 1;
    if (!mediaIsChapter && activeParagraph < paragraphs.length - 1) {
      const nextSegment = segments.find(segment => segment.paragraph_index === activeParagraph + 1);
      if (nextSegment?.audio_url) {
        setStatus("ready");
        pendingSavedProgressRef.current = { paragraphIndex: nextSegment.paragraph_index, positionMs: 0 };
        pendingResumePositionRef.current = null;
        setActiveParagraph(nextSegment.paragraph_index);
        activeParagraphRef.current = nextSegment.paragraph_index;
        setPositionMs(0);
        autoPlayRequestedRef.current = true;
        finalSegmentEndedRef.current = false;
        persistProgress(nextSegment.paragraph_index, 0);
        return;
      }
      setEndedSceneSource(source);
      setStatus("preparing");
      autoPlayRequestedRef.current = true;
      return;
    }
    finalSegmentEndedRef.current = true;
    autoPlayRequestedRef.current = false;
    setStatus("ready");
    const finalSegment = segments.at(-1);
    const finalIndex = finalSegment?.paragraph_index ?? activeParagraph;
    const duration = finalSegment ? segmentDuration(finalSegment) : 0;
    setActiveParagraph(finalIndex);
    setPositionMs(duration);
    persistProgress(finalIndex, duration, true, true);
    notifyChapterComplete(played);
  };

  const preserveMediaPosition = (audio: HTMLAudioElement) => {
    // Reloading or replacing a player resets its clock even after metadata.
    // A seek requested before metadata still takes precedence.
    if (!pendingSavedProgressRef.current) {
      const seek = metadataSeekRef.current;
      pendingResumePositionRef.current ??= seek?.audio === audio && audio.currentTime === 0
        ? seek.positionMs : Math.max(0, audio.currentTime * 1000);
    }
  };

  const reloadPreservingPosition = (audio: HTMLAudioElement) => {
    preserveMediaPosition(audio);
    audio.load();
  };

  const armRecoveryWatchdog = (
    audio: HTMLAudioElement,
    source: string,
    restartDeadline = false,
  ) => {
    if (!isCurrentAudio(audio, source)) {
      audio.pause();
      return;
    }
    if (restartDeadline) clearRecoveryWatchdog();
    if (recoveryTimerRef.current !== null) return;
    const paragraphIndex = activeParagraphRef.current;
    const playbackGeneration = playbackGenerationRef.current;
    const resumePositionMs = pendingResumePositionRef.current
      ?? Math.max(0, audio.currentTime * 1000);
    recoveryStartPositionMsRef.current = resumePositionMs;
    // A buffered player can report playing without ever advancing its clock.
    // Retry once in place without moving the deadline for a full reload.
    const initialTime = audio.currentTime;
    const armedAt = performance.now();
    let lastClock = initialTime;
    bufferedRetryRef.current = window.setTimeout(() => {
      bufferedRetryRef.current = null;
      // On wake both timers can run together. Let the full timeout compare
      // the clock against the last real sample instead of nudging twice.
      if (performance.now() - armedAt >= STALL_WATCHDOG_MS) return;
      lastClock = audio.currentTime;
      // A player that was actually running can stop fetching ahead while
      // paused. Resume it in place even if only the current sample is ready.
      // A pending first play still needs buffered data ahead of the clock.
      const interrupted = audio.paused && playingAudioRef.current?.audio === audio;
      const minimumReadyState = interrupted
        ? HTMLMediaElement.HAVE_CURRENT_DATA
        : HTMLMediaElement.HAVE_FUTURE_DATA;
      if (
        playbackGeneration !== playbackGenerationRef.current ||
        !isCurrentAudio(audio, source) || !autoPlayRequestedRef.current ||
        audio.ended || audio.seeking || audio.error ||
        // An interruption can pause the clock just after the last timeupdate.
        // Explicit pauses already cancel this timer and clear playback intent.
        (!audio.paused && audio.currentTime > initialTime) ||
        audio.readyState < minimumReadyState
      ) return;
      bufferedRetryRef.current = "retried";
      if (!interrupted && playRequestRef.current?.audio !== audio) {
        audio.muted = true;
        audio.pause();
      }
      playingAudioRef.current = null;
      playAudio(audio, source, true);
    }, BUFFERED_RETRY_MS);
    recoveryTimerRef.current = window.setTimeout(() => {
      recoveryTimerRef.current = null;
      recoveryStartPositionMsRef.current = null;
      if (
        playbackGeneration !== playbackGenerationRef.current ||
        paragraphIndex !== activeParagraphRef.current ||
        !isCurrentAudio(audio, source)
      ) return;
      // A suspended page may receive its overdue timer before timeupdate.
      // A moving native clock must never be restarted by that timer.
      if (!audio.paused && !audio.error && audio.currentTime > lastClock) {
        armRecoveryWatchdog(audio, source, true);
        return;
      }
      // A browser policy denial and a failed preload can arrive in either
      // order. Recover the bytes without attempting audible autoplay again.
      if (blockedPreloadRef.current === audio) {
        if (!audio.error || recoveryProgressRef.current.has(paragraphIndex)) return;
        recoveryProgressRef.current.set(paragraphIndex, 0);
        recordAudioDiagnostic("automatic_recovery");
        reloadPreservingPosition(audio);
        return;
      }
      // Stop the old decode before any new load. A second stalled recovery
      // yields ownership to the user instead of competing with another tap.
      cancelActivePlayback({ preserveSeek: true });
      if (recoveryProgressRef.current.has(paragraphIndex)) {
        setReconnecting(false);
        autoPlayRequestedRef.current = false;
        setStatus("failed");
        setNetworkRetryRequired(true);
        setErrorMessage("网络不稳定，继续朗读");
        recordAudioDiagnostic("recovery_required");
        return;
      }
      recoveryProgressRef.current.set(paragraphIndex, 0);
      pendingResumePositionRef.current = pendingResumePositionRef.current
        ?? Math.max(resumePositionMs, audio.currentTime * 1000);
      autoPlayRequestedRef.current = true;
      setStatus("ready");
      setReconnecting(true);
      setErrorMessage("网络不稳定，正在重新连接朗读");
      recordAudioDiagnostic("automatic_recovery");
      // Some browsers defer loading until play(), even without a MediaError.
      audio.load();
      playAudio(audio, source, true);
    }, STALL_WATCHDOG_MS);
  };

  const handleTimeUpdate = (audio: HTMLAudioElement, source: string) => {
    if (!isCurrentAudio(audio, source) || finalSegmentEndedRef.current) return;
    // load() emits a zero-time update before metadata restores the old cue.
    // Never persist this transient rewind or move the active paragraph.
    if (audio.currentTime === 0 && (
      pendingSavedProgressRef.current !== null || (pendingResumePositionRef.current ?? 0) > 0
    )) return;
    const seek = metadataSeekRef.current;
    if (seek?.audio === audio) {
      if (audio.currentTime === 0) {
        confirmMetadataSeek(audio, source, "timeupdate");
        return;
      }
      if (!audio.paused && !audio.seeking && audio.currentTime * 1000 > seek.positionMs) {
        metadataSeekRef.current = null;
      }
    }
    startup.timeUpdate(audio);
    const chapterMilliseconds = audio.currentTime * 1000;
    const { paragraphIndex, paragraphPositionMs: milliseconds } = locateChapterPosition(chapterMilliseconds);
    if (paragraphIndex !== activeParagraphRef.current) {
      activeParagraphRef.current = paragraphIndex;
      setActiveParagraph(paragraphIndex);
    }
    setPositionMs(milliseconds);
    maybePreloadChapter(audio);
    maybePreloadNext(audio, source);
    const previousMs = recoveryStartPositionMsRef.current;
    if (recoveryTimerRef.current !== null && previousMs !== null && chapterMilliseconds > previousMs) {
      // A later outage in a long paragraph gets a fresh retry only after
      // real playback. Seek jumps and repeated playing events don't qualify.
      const recoveredMs = recoveryProgressRef.current.get(paragraphIndex);
      const delta = chapterMilliseconds - previousMs;
      if (recoveredMs !== undefined && !audio.paused && !audio.seeking && delta <= 1000 &&
          playingAudioRef.current?.audio === audio) {
        if (recoveredMs + delta >= RECOVERY_REARM_MS) recoveryProgressRef.current.delete(paragraphIndex);
        else recoveryProgressRef.current.set(paragraphIndex, recoveredMs + delta);
      }
      // Seeking to saved progress can fire timeupdate before playing.
      // Keep the deadline alive even if the play promise is still pending.
      armRecoveryWatchdog(audio, source, true);
    }
    const now = Date.now();
    if (now - lastProgressWriteRef.current >= 5_000) {
      lastProgressWriteRef.current = now;
      persistProgress(paragraphIndex, milliseconds);
    }
  };

  const currentProgress = (audio: HTMLAudioElement) => {
    // load() resets the clock. After metadata arrives WebKit can still drop
    // the seek to zero, so keep its target until seeked/canplay confirms it.
    const seek = metadataSeekRef.current;
    const resumeMs = audio.currentTime > 0 ? audio.currentTime * 1000
      : pendingResumePositionRef.current ?? (seek?.audio === audio ? seek.positionMs : 0);
    const saved = audio.currentTime === 0 ? pendingSavedProgressRef.current : null;
    return saved
      ? { paragraphIndex: saved.paragraphIndex, paragraphPositionMs: saved.positionMs }
      : locateChapterPosition(resumeMs);
  };

  const pauseNarration = (audio: HTMLAudioElement) => {
    const position = currentProgress(audio);
    discardNextChapter();
    autoPlayRequestedRef.current = false;
    cancelActivePlayback({ preserveSeek: true });
    setStatus("paused");
    if (reconnecting) {
      setReconnecting(false);
      setErrorMessage("");
    }
    persistProgress(position.paragraphIndex, position.paragraphPositionMs);
  };

  const handlePrimaryAction = () => {
    if (browserFallback) {
      if (status === "playing") {
        cancelActivePlayback();
        autoPlayRequestedRef.current = false;
        setStatus("paused");
        // Speech synthesis resumes at the paragraph start, not its estimated end.
        persistProgress(activeParagraph, 0);
        return;
      }
      autoPlayRequestedRef.current = true;
      if (finalSegmentEndedRef.current) {
        setActiveParagraph(0);
        activeParagraphRef.current = 0;
        setPositionMs(0);
        finalSegmentEndedRef.current = false;
        speakBrowserParagraph(0);
      } else {
        speakBrowserParagraph(activeParagraph);
      }
      return;
    }
    const audio = audioRef.current;
    if (!audio) return;
    if (networkRetryRequired) {
      handleNetworkRetry();
      return;
    }
    if (status === "playing" || reconnecting) {
      pauseNarration(audio);
      return;
    }
    startup.manual();
    if (audioSession.singlePlayer || !autoPlayRequestedRef.current) {
      audioSession.prepare("manual", audio, sceneQueueMode);
    }
    autoPlayRequestedRef.current = true;
    if (finalSegmentEndedRef.current) {
      if (sceneQueueMode) {
        chooseParagraph(0);
        return;
      }
      audio.currentTime = 0;
      pendingResumePositionRef.current = 0;
      setPositionMs(0);
      finalSegmentEndedRef.current = false;
    }
    if (activeAudioSource) {
      if (audio.error) {
        clearRecoveryWatchdog();
        reloadPreservingPosition(audio);
      } else {
        confirmMetadataSeek(audio, activeAudioSource, "manual");
      }
      playAudio(audio, activeAudioSource, true);
    }
  };

  // An explicit headset or lock-screen pause must cancel recovery just like
  // the page button. Leave ordinary browser interruptions eligible for retry.
  const handleMediaAction = useEffectEvent((action: "play" | "pause") => {
    const audio = audioRef.current;
    if (!audio) return;
    if (action === "pause" && autoPlayRequestedRef.current) pauseNarration(audio);
    if (action === "play" && status === "paused") handlePrimaryAction();
  });
  useLayoutEffect(() => {
    const session = navigator.mediaSession;
    const audio = audioRef.current;
    if (deferPlayback || !audio || !activeAudioSource || previewingVoice || queueAdvancePending) return;
    let ownsControls = false;
    const bind = (action: "pause" | "play", handler: MediaSessionActionHandler | null) => {
      try {
        session?.setActionHandler?.(action, handler);
      } catch {
        // Some browsers expose Media Session but support only certain actions.
      }
    };
    const release = () => {
      if (!ownsControls) return;
      ownsControls = false;
      bind("pause", null);
      bind("play", null);
    };
    const onPlaying = (event: Event) => {
      if (event.target !== audio) {
        // Playing the story video is intentional, even on browsers without
        // Media Session. Recovery must not start narration over its audio.
        const other = event.target;
        // Capture runs before the preloader can suppress its own event.
        // Silent decoders must not release the active headset controls.
        if (!(other instanceof HTMLMediaElement) || other.paused || other.muted || other.volume === 0) return;
        if (other instanceof HTMLVideoElement) handleMediaAction("pause");
        release();
      } else if (!ownsControls && autoPlayRequestedRef.current) {
        bind("pause", () => handleMediaAction("pause"));
        bind("play", () => handleMediaAction("play"));
        ownsControls = true;
      }
    };
    const onEnded = () => {
      // Ignore a stale end event queued just before a media-key pause.
      if (autoPlayRequestedRef.current) release();
    };
    document.addEventListener("playing", onPlaying, true);
    audio.addEventListener("ended", onEnded, true);
    return () => {
      document.removeEventListener("playing", onPlaying, true);
      audio.removeEventListener("ended", onEnded, true);
      release();
    };
  }, [activeAudioSource, playerRevision, previewingVoice, queueAdvancePending, deferPlayback]);

  const handleRestart = () => {
    if (browserFallback) {
      cancelActivePlayback();
      setActiveParagraph(0);
      activeParagraphRef.current = 0;
      setPositionMs(0);
      autoPlayRequestedRef.current = true;
      finalSegmentEndedRef.current = false;
      setStatus("ready");
      speakBrowserParagraph(0);
      return;
    }
    chooseParagraph(0);
  };

  const handleSeek = (target: number) => {
    if (sleeping && target >= totalDurationMs) sleepMode?.onChange(null);
    const segment = segments.find((candidate, index) => {
      const startMs = (sceneQueueMode ? undefined : candidate.start_ms)
        ?? segments
          .slice(0, index)
          .reduce((total, value) => total + segmentDuration(value), 0);
      const endMs = (sceneQueueMode ? undefined : candidate.end_ms) ?? startMs + segmentDuration(candidate);
      return target >= startMs && (target < endMs || candidate === segments.at(-1));
    }) ?? segments.at(-1);
    if (!segment) return;
    const startMs = (sceneQueueMode ? undefined : segment.start_ms)
      ?? segments
        .filter((candidate) => candidate.paragraph_index < segment.paragraph_index)
        .reduce((total, value) => total + segmentDuration(value), 0);
    const paragraphPositionMs = Math.max(0, target - startMs);
    setEndedSceneSource(null);
    finalSegmentEndedRef.current = false;
    const wasPlaying = status === "playing";
    if (browserFallback) {
      cancelActivePlayback();
      setActiveParagraph(segment.paragraph_index);
      activeParagraphRef.current = segment.paragraph_index;
      setPositionMs(0);
      pendingResumePositionRef.current = null;
      autoPlayRequestedRef.current = wasPlaying;
      setStatus(wasPlaying ? "playing" : "paused");
      persistProgress(segment.paragraph_index, 0);
      if (wasPlaying) speakBrowserParagraph(segment.paragraph_index);
      return;
    }
    const audio = audioRef.current;
    cancelActivePlayback();
    setActiveParagraph(segment.paragraph_index);
    activeParagraphRef.current = segment.paragraph_index;
    setPositionMs(paragraphPositionMs);
    if (!segment.audio_url) setStatus("preparing");
    pendingSavedProgressRef.current = segment.audio_url ? null : {
      paragraphIndex: segment.paragraph_index,
      positionMs: paragraphPositionMs,
    };
    const targetIsChapter = !sceneQueueMode || segment.audio_url === providerChapterSource;
    const mediaPositionMs = targetIsChapter ? target : paragraphPositionMs / (segment.cueScale ?? 1);
    pendingResumePositionRef.current = segment.audio_url ? mediaPositionMs : null;
    autoPlayRequestedRef.current = wasPlaying;
    setNetworkRetryRequired(false);
    setReconnecting(false);
    persistProgress(segment.paragraph_index, paragraphPositionMs);
    if (
      audio &&
      activeAudioSource &&
      segment.audio_url === activeAudioSource &&
      isCurrentAudio(audio, activeAudioSource) &&
      audio.readyState >= HTMLMediaElement.HAVE_METADATA
    ) {
      audio.currentTime = mediaPositionMs / 1000;
      pendingResumePositionRef.current = null;
      if (wasPlaying) playAudio(audio, activeAudioSource, true);
    }
  };

  const reloadSettings = () => {
    cancelActivePlayback();
    readingRef.current = null;
    setErrorMessage("");
    setStatus("preparing");
    setSettingsRetry(value => value + 1);
  };

  const changeCast = async (change: CastChange) => {
    if (!cast || savingCast || castGame !== context.game_id) return;
    const generation = settingsGeneration.current;
    setSavingCast(true);
    setCastError("");
    stopPreview();
    try {
      const updated = await api.voice_reading.updateCast(context.game_id, { ...change, revision: cast.revision });
      if (generation !== settingsGeneration.current) return;
      cancelActivePlayback();
      setCast(updated);
    } catch (error) {
      if (generation !== settingsGeneration.current) return;
      if ((error as { status?: number })?.status === 409) {
        setCastError("人物配音已在别处更新。请重新读取设置后再选择。");
        setReloadRequired(true);
      } else setCastError("未能保存配音，请稍后重试。");
    } finally {
      if (generation === settingsGeneration.current) setSavingCast(false);
    }
  };

  const saveSpeech = async (controls: SpeechControls) => {
    const generation = settingsGeneration.current;
    stopPreview();
    setSavingSpeech(true);
    try {
      const settings = await api.voice_reading.updateSettings({ speech_controls: controls });
      if (generation !== settingsGeneration.current) return;
      if (!settings.speech_controls) throw new Error("Missing speech settings");
      if (JSON.stringify(settings.speech_controls) !== speechControlsKey) {
        cancelActivePlayback();
        requestedParagraphRef.current = activeParagraph;
        setSpeechControls(settings.speech_controls);
      }
    } finally {
      if (generation === settingsGeneration.current) setSavingSpeech(false);
    }
  };

  const handleVoiceSelect = (value: string) => {
    stopPreview();
    cancelActivePlayback();
    requestedParagraphRef.current = null;
    setSelectedVoice(value);
    void api.voice_reading.updateSettings({ selected_voice_color: value });
  };

  const handleSpeedChange = (event: ChangeEvent<HTMLSelectElement>) => {
    cancelActivePlayback();
    requestedParagraphRef.current = null;
    const value = Number(event.target.value);
    setSpeed(value);
    void api.voice_reading.updateSettings({ selected_speed: value });
  };

  const handleAutoReadChange = () => {
    const value = !autoRead;
    if (!value) discardNextChapter();
    setAutoRead(value);
    setAutoReadSaveFailed(false);
    autoReadRef.current = value;
    // A preference for future chapters must not cancel a buffered resume
    // or override an explicit pause on the current one.
    if (!audioRef.current && !browserFallback && !sleeping) autoPlayRequestedRef.current = value;
    const save = () => api.voice_reading.updateSettings({ auto_read_enabled: value });
    setAutoReadSave(audioSession.saveAutoRead(value, save));
    if (value) audioSession.prepare();
  };

  const handleSleepChange = (days: SleepDays | null) => {
    if (!sleepMode || !sleepAvailable) return;
    sleepMode.onChange(days);
    if (!days || sleeping) return;
    chapterCompletionNotifiedRef.current = false;
    setChoiceSheet("waiting");
    stopPreview();
    if (status === "paused" || status === "playing" || reconnecting) return;
    if (audioRef.current || browserFallback) {
      handlePrimaryAction();
    } else {
      // Use this gesture to authorize future audio even if TTS is still preparing.
      audioSession.prepare("manual");
      autoPlayRequestedRef.current = true;
    }
  };

  const handleChoice = (index: number) => {
    sleepMode?.onChange(null);
    const audio = audioRef.current;
    const position = audio && !finalSegmentEndedRef.current ? currentProgress(audio) : null;
    cancelActivePlayback();
    if (position) persistProgress(position.paragraphIndex, position.paragraphPositionMs, false, true);
    generationRef.current += 1;
    pollControllerRef.current?.abort();
    autoPlayRequestedRef.current = false;
    setStatus("paused");
    audioSession.prepare();
    return onSelectChoice(index);
  };

  const scheduleRecoveryWatchdog = (
    audio: HTMLAudioElement,
    source: string,
    mediaState: "waiting" | "stalled" | "error",
  ) => {
    if (!isCurrentAudio(audio, source)) {
      audio.pause();
      return;
    }
    recordAudioDiagnostic(mediaState);
    if (mediaState === "error" && blockedPreloadRef.current === audio) {
      setErrorMessage("语音加载失败，点播放重试");
    } else if (!autoPlayRequestedRef.current) return;
    armRecoveryWatchdog(audio, source);
  };

  const handleLoadedMetadata = (audio: HTMLAudioElement, source: string) => {
    if (!isCurrentAudio(audio, source)) {
      audio.pause();
      return;
    }
    restoreMetadataPosition(audio);
    recordAudioDiagnostic("loadedmetadata");
  };

  const handleCanPlay = (audio: HTMLAudioElement, source: string) => {
    if (!isCurrentAudio(audio, source)) {
      audio.pause();
      return;
    }
    if (queueAdvancePending) return;
    confirmMetadataSeek(audio, source, "canplay");
    recordAudioDiagnostic("canplay");
    if (blockedPreloadRef.current === audio) {
      setErrorMessage("语音已就绪，点播放继续朗读");
      return;
    }
    if (autoPlayRequestedRef.current && !networkRetryRequired) playAudio(audio, source);
  };

  const handlePlaying = (audio: HTMLAudioElement, source: string) => {
    if (!isCurrentAudio(audio, source) || !autoPlayRequestedRef.current || queueAdvancePending) {
      audio.pause();
      return;
    }
    claimFocus();
    startup.playing(audio);
    audioSession.playing(audio);
    const firstStart = !playingAudioRef.current && bufferedRetryRef.current !== "retried";
    playRequestRef.current = null;
    playingAudioRef.current = {
      audio,
      source,
      generation: playbackGenerationRef.current,
    };
    maybePreloadNext(audio, source);
    recordAudioDiagnostic("playing");
    setStatus("playing");
    setErrorMessage("");
    setNetworkRetryRequired(false);
    setReconnecting(false);
    // Allow the initial start a full interval. Subsequent playing events
    // without clock progress must not postpone recovery indefinitely.
    armRecoveryWatchdog(audio, source, firstStart);
  };

  const handleNetworkRetry = () => {
    const audio = audioRef.current;
    const source = activeAudioSource;
    if (!audio || !source || !networkRetryRequired || autoPlayRequestedRef.current) return;
    cancelActivePlayback({ preserveSeek: true });
    preserveMediaPosition(audio);
    autoPlayRequestedRef.current = true;
    setStatus("ready");
    setErrorMessage("");
    setNetworkRetryRequired(false);
    setReconnecting(true);
    startup.manual();
    recordAudioDiagnostic("manual_recovery");
    // Reuse data from the automatic retry when it has already buffered the
    // saved position. WebKit may reject play() issued during a new load.
    if (
      !audio.error &&
      !audio.seeking &&
      audio.readyState >= HTMLMediaElement.HAVE_FUTURE_DATA &&
      pendingResumePositionRef.current != null &&
      Math.abs(audio.currentTime * 1000 - pendingResumePositionRef.current) < 1
    ) {
      pendingResumePositionRef.current = null;
      playAudio(audio, source, true);
      return;
    }
    // Keep the user gesture for a reload when the saved position is not buffered.
    audio.load();
    playAudio(audio, source, true);
  };

  // Provider failures describe available segments, not playback errors. Derive
  // this notice from the live job so retries remove it even with autoplay off.
  const generationFailed = providerFailed && !browserFallback;
  const missingAudio = !browserFallback && (queueAdvancePending || !activeAudioSource);
  const preparing = missingAudio && !generationFailed && status !== "failed";
  const generationNotice = !generationFailed ? ""
    : !readySegments.length ? "高质量语音暂时不可用，请重试。"
    : allSegmentsPlayable ? "整章音频暂未合成，仍可分段播放。"
    : "部分段落暂时无法朗读，可重试或点选已有语音的段落。";
  const notice = errorMessage || generationNotice || (slowRead && preparing ? "语音准备时间较长，仍在尝试连接" : "");
  const autoReadWarning = autoReadSaveFailed && (
    <p role="alert" className="mt-2 text-sm text-[var(--danger-foreground)]">
      自动播放设置未能保存，本页仍按你的选择朗读。请检查网络后重新设置。
    </p>
  );

  function playbackLabel() {
    if (preparing) return "准备中";
    if (missingAudio && generationFailed && readySegments.length) {
      return queueAdvancePending ? "下一段暂无语音" : "本段暂无语音";
    }
    if (missingAudio || status === "failed") return "这一章暂时无法朗读";
    if (status === "playing") return "朗读中";
    if (status === "paused") return "已暂停";
    if (browserFallback) return "浏览器朗读可用";
    if (generationFailed) return allSegmentsPlayable ? "分段可听" : "部分可听";
    return allSegmentsPlayable ? "已就绪" : "部分可听";
  }

  return (
    <section
      data-testid="story-listening-experience"
      className="story-reader"
      hidden={deferPlayback}
    >
      <div>
        {historyNavigation && (
          <div className="reader-history">
            <span>历史回顾 · 只读</span>
            <span>第 {historyNavigation.currentIndex + 1} 章 / 共 {historyNavigation.total} 章</span>
            <Button variant="quiet" size="touch" onClick={() => {
              audioSession.prepare();
              historyNavigation.onBackToCurrent();
            }}>返回当前</Button>
          </div>
        )}
        {activeAudioSource ? [
          <StoryAudioBuffer
            key={`${playerRevision}:${activeAudioSource}`}
            session={audioSession}
            prepared={prepared}
            src={activeAudioSource}
            activeRef={audioRef}
            on={deferPlayback ? {} : {
              loadedmetadata: audio => handleLoadedMetadata(audio, activeAudioSource),
              seeking: audio => confirmMetadataSeek(audio, activeAudioSource, "seeking"),
              seeked: audio => {
                confirmMetadataSeek(audio, activeAudioSource, "seeked");
                startup.seek(audio);
              },
              canplay: audio => handleCanPlay(audio, activeAudioSource),
              playing: audio => handlePlaying(audio, activeAudioSource),
              progress: audio => maybePreloadNext(audio, activeAudioSource),
              waiting: audio => scheduleRecoveryWatchdog(audio, activeAudioSource, "waiting"),
              stalled: audio => scheduleRecoveryWatchdog(audio, activeAudioSource, "stalled"),
              ended: audio => handleEnded(audio, activeAudioSource),
              timeupdate: audio => handleTimeUpdate(audio, activeAudioSource),
              error: audio => scheduleRecoveryWatchdog(audio, activeAudioSource, "error"),
            }}
          />,
          nextSource && nextSource !== activeAudioSource
            ? <StoryAudioBuffer key={`${playerRevision}:${nextSource}`} session={audioSession} prepared={prepared} src={nextSource}
                on={{
                  loadedmetadata: audio => {
                    const cue = nextSource === providerChapterSource ? nextSegment?.start_ms : 0;
                    if (cue && cue > 0 && audio !== audioRef.current) audio.currentTime = cue / 1000;
                  },
                  error: audio => { failedPreloadRef.current = audio; },
                }} />
            : null,
        ] : pendingCastSource ? [
          <StoryAudioBuffer key={`${playerRevision}:${pendingCastSource}`} session={audioSession}
            prepared={prepared} src={pendingCastSource} on={{}} />,
        ] : null}

        {nextChapter && <span hidden ref={nextHost} />}
        {!deferPlayback && <>
        <div className="reader-transport">
          <div role="group" aria-label="朗读控制" className="reader-player">
            <Button type="button" variant="default" size="icon-touch" className="reader-play"
              disabled={missingAudio}
              onClick={handlePrimaryAction} aria-label={status === "playing" || reconnecting ? "暂停朗读" : "播放朗读"}>
              {preparing ? <Loader2 className="animate-spin motion-reduce:animate-none" /> :
                status === "playing" || reconnecting ? <Pause /> : <Play />}
            </Button>
            <div className="reader-timeline">
              <div className="reader-meta">
                <div className="reader-caption">
                  <span className="reader-state">
                    {status === "playing" && <span aria-hidden="true" className="reader-wave"><i /><i /><i /><i /></span>}
                    <span>{playbackLabel()}</span>
                  </span>
                  <span>第 {activeParagraph + 1} 段</span>
                </div>
                <span className="reader-clock">
                  <span>{clockTime(chapterPositionMs)}</span> / {totalDurationMs ? clockTime(totalDurationMs) : "—"}
                </span>
              </div>
              <div className="reader-seek">
                <input type="range" aria-label="朗读进度" min={0} max={Math.max(1, totalDurationMs)}
                  value={chapterPositionMs} disabled={totalDurationMs <= 0}
                  onChange={(event) => handleSeek(event.currentTarget.valueAsNumber)}
                  onKeyDown={(event) => {
                    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
                    event.preventDefault();
                    const delta = event.key === "ArrowRight" ? 5000 : -5000;
                    handleSeek(Math.max(0, Math.min(totalDurationMs, chapterPositionMs + delta)));
                  }}
                  aria-valuetext={clockTime(chapterPositionMs)} />
                <span className="reader-track" aria-hidden="true">
                  <span style={{ width: totalDurationMs ? `${100 * chapterPositionMs / totalDurationMs}%` : "0%" }} />
                </span>
              </div>
            </div>
            <div className="reader-actions">
              <label className="reader-speed" title="语速">
                <span className="sr-only">语速</span>
                <select value={speed} onChange={handleSpeedChange}>
                  {SPEEDS.map((value) => <option key={value} value={value}>{value}×</option>)}
                </select>
              </label>
              <Button type="button" variant="quiet" size="touch" className="reader-restart px-1 text-xs"
                onClick={handleRestart} aria-label="从头朗读" title="从头朗读">
                <RotateCcw /><span>从头朗读</span>
              </Button>
              <Sheet open={settingsOpen} onOpenChange={open => { setSettingsOpen(open); if (!open) stopPreview(); }}>
                <SheetTrigger asChild>
                  <Button type="button" variant="quiet" size="touch" className="px-1 text-xs"
                    aria-label="朗读设置" title="朗读设置">
                    <SlidersHorizontal /><span>朗读设置</span>
                  </Button>
                </SheetTrigger>
                <SheetContent side="bottom" showCloseButton={false} overlayClassName="z-[60]"
                  className="settings-sheet z-[61] gap-0 overflow-y-auto border-0 bg-[var(--surface-reading)] px-6 [--settings-width:32rem] sm:px-8">
                  <div className="mb-5 mt-3 flex items-center justify-between">
                    <SheetTitle className="font-serif text-2xl font-medium">朗读设置</SheetTitle>
                    <SheetClose asChild>
                      <Button variant="quiet" size="icon-touch" aria-label="关闭朗读设置"><X /></Button>
                    </SheetClose>
                  </div>
                  <SheetDescription className="sr-only">调整旁白、发音词典、混音、停顿、语速和自动播放。</SheetDescription>
                  {castError && <p role="alert" className="mb-2 text-sm">{castError}</p>}
                  {reloadRequired && <Button type="button" variant="quiet" onClick={reloadSettings}>重新读取朗读设置</Button>}
                  {cast && castGame === context.game_id && (
                    <StoryCastSettings key={cast.revision} cast={cast} voices={voiceCatalog} saving={savingCast}
                      previewing={previewingVoice} onChange={changeCast}
                      onPreview={(voice, actor, preset) => void previewVoice(voice, actor, undefined, preset)} />
                  )}
                  <VoicePicker narrator={cast?.enabled} voices={voiceCatalog} selectedVoiceId={selectedVoice} previewingVoice={previewingVoice}
                    onSelectVoice={handleVoiceSelect} onPreviewVoice={(voiceId) => void previewVoice(voiceId)} />
                  {settingsLoaded && speechControls !== undefined && (
                    <SpeechControlsEditor value={speechControls} voices={voiceCatalog} narrator={selectedVoice}
                      saving={savingSpeech} previewing={previewingVoice === "speech-preview"}
                      onPreview={draft => void previewVoice(selectedVoice, undefined, draft)} onSave={saveSpeech} />
                  )}
                  {previewError && <p role="alert" className="text-sm text-[var(--danger-foreground)]">{previewError}</p>}
                  <label className="mt-3 flex min-h-12 items-center justify-between text-sm">
                    语速
                    <select aria-label="语速" value={speed} onChange={handleSpeedChange} className="min-h-11 bg-transparent">
                      {SPEEDS.map(value => <option key={value} value={value}>{value}×</option>)}
                    </select>
                  </label>
                  <BinarySettingRow label="下一章自动播放" description="选完剧情后自动朗读下一章，回顾时连续播放"
                    checked={autoRead} onChange={handleAutoReadChange} />
                  {sleepMode && hasChoices && !provisional && (
                    <SleepModeSetting available={sleepAvailable} loaded={settingsLoaded}
                      days={sleeping ? sleepMode.days : null} onChange={handleSleepChange} />
                  )}
                  {settingsOpen && autoReadWarning}
                </SheetContent>
              </Sheet>
            </div>
          </div>
          {!settingsOpen && autoReadWarning}
          {notice ? (
            <p role="status" className={cn("mt-4 text-center text-sm", status === "failed" ? "text-[var(--danger-foreground)]" : "text-[var(--text-secondary)]")}>{notice}</p>
          ) : null}
          {connectionRetrying ? <p role="status" className="mt-4 text-center text-sm">连接较慢，正在重试；已缓存的语音仍可播放</p> : null}
          {!browserFallback && (providerFailed || connectionRetrying || (preparing && (slowRead || jobId !== null))) && browserSpeechAvailable() ? (
            <Button type="button" variant="quiet" onClick={enableBrowserFallback}>使用系统朗读</Button>
          ) : null}
          {browserFallback && providerReady ? (
            <Button type="button" variant="quiet" onClick={() => {
              if (status === "playing" && browserUtteranceRef.current) {
                restoreProviderRef.current = true;
                setErrorMessage("将在当前段落结束后恢复原音色");
              } else restoreProvider(activeParagraphRef.current);
            }}>恢复原音色</Button>
          ) : null}
          {reloadRequired ? (
            <Button type="button" variant="narrative" size="touch" className="mx-auto mt-4 flex" onClick={reloadSettings}>
              重新读取朗读设置
            </Button>
          ) : networkRetryRequired ? (
            <Button
              type="button"
              variant="narrative"
              size="touch"
              className="mx-auto mt-4 flex"
              onClick={handleNetworkRetry}
            >
              网络不稳定，继续朗读
            </Button>
          ) : providerFailed ? (
            <Button
              type="button"
              variant="narrative"
              size="touch"
              className="mx-auto mt-4 flex"
              onClick={() => setRetryNonce((value) => value + 1)}
            >
              重试高质量语音
            </Button>
          ) : null}
        </div>

        <div className="reader-cover">
          {media}
          <header className="reader-heading">
            <h1>{!historyNavigation && context.day_index != null && <span className="sr-only">听故事 · </span>}{historyNavigation
              ? formatStoryDate(historyNavigation.storyDate) ?? `第 ${historyNavigation.currentIndex + 1} 章`
              : context.day_index != null ? `第 ${context.day_index + 1} 天` : "听故事"}</h1>
            {!historyNavigation && context.story_date && <p>{formatStoryDate(context.story_date)}</p>}
          </header>
        </div>
        <div className="flex flex-wrap items-center justify-between">
          <Button type="button" variant="quiet" size="touch" className="px-1 text-xs"
            aria-expanded={transcriptOpen} aria-controls={transcriptId} onClick={() => setTranscriptOpen(!transcriptOpen)}>
            <BookOpenText aria-hidden="true" />{transcriptOpen ? "收起故事正文" : "查看故事正文"}
          </Button>
          {hasChoices && (
              <Sheet open={choiceSheet === "open" && !settingsOpen}
              onOpenChange={(open) => {
                if (open && sleeping && status === "playing") handlePrimaryAction();
                setChoiceSheet(open ? "open" : "dismissed");
              }}>
              <SheetTrigger asChild>
                <Button type="button" variant="quiet" size="touch" className="px-1 text-xs">
                  查看选项<ChevronRight aria-hidden="true" />
                </Button>
              </SheetTrigger>
              <SheetContent side="bottom" showCloseButton={false}
                overlayClassName="z-[80] motion-reduce:animate-none"
                className="settings-sheet z-[81] gap-0 border-0 bg-[var(--surface-reading)] px-5 [--settings-width:36rem] motion-reduce:animate-none sm:px-8">
                <div className="my-2 flex shrink-0 items-center justify-between">
                  <SheetTitle className="font-serif text-2xl font-medium">你的选择</SheetTitle>
                  <SheetClose asChild>
                    <Button variant="quiet" size="icon-touch" aria-label="关闭选项"><X /></Button>
                  </SheetClose>
                </div>
                <SheetDescription className="sr-only">选择接下来的行动，或关闭选项回看正文。</SheetDescription>
                <OptionCards options={options} onSelect={handleChoice} allowCustomChoice={false}
                  showHeading={false} className="min-h-0 overflow-y-auto overscroll-contain p-1" />
              </SheetContent>
            </Sheet>
          )}
        </div>
        <StoryReadingPane key={storyText} id={transcriptId} paragraphs={paragraphs} active={activeParagraph}
          characterIndex={locateCharacter(positionMs / cueScale)}
          playback={status === "playing" || status === "paused" ? status : "idle"}
          open={transcriptOpen} onListen={chooseParagraph}
          onReadingEnd={hasChoices && !sleeping && choiceSheet === "waiting" ? revealChoices : undefined} />

        {hasChoices ? (
          <section aria-label="故事选择" className={cn(
            "reader-choices mt-5 border-t border-[var(--border-default)] pt-5 pb-[var(--safe-area-inset-bottom)]",
            choiceSheet === "open" && "invisible",
          )}>
            <OptionCards
              readingLayout
              options={options}
              onSelect={handleChoice}
              allowCustomChoice={false}
              disabled={false}
            />
          </section>
        ) : null}

        {historyNavigation ? (
          <nav
            aria-label="历史章节导航"
            className="sticky bottom-0 z-20 mt-10 grid w-full max-w-2xl grid-cols-[1fr_auto_1fr] items-center border-t border-[var(--border-strong)] bg-[var(--surface-reading)]/95 pb-[calc(1rem+var(--safe-area-inset-bottom))] pt-5 backdrop-blur"
          >
            <Button
              type="button"
              variant="quiet"
              size="touch"
              className="justify-self-start"
              disabled={historyNavigation.currentIndex <= 0}
              onClick={() => { audioSession.prepare(); void historyNavigation.onPrevious(); }}
              aria-label="上一章"
            >
              <ChevronLeft className="mr-1 h-4 w-4" />
              上一章
            </Button>
            <span className="px-3 font-serif text-sm text-[var(--text-secondary)]">
              {historyNavigation.currentIndex + 1} / {historyNavigation.total}
            </span>
            <Button
              type="button"
              variant="quiet"
              size="touch"
              className="justify-self-end"
              disabled={historyNavigation.currentIndex >= historyNavigation.total - 1}
              onClick={() => { audioSession.prepare(); handOffNext(); void historyNavigation.onNext(); }}
              aria-label="下一章"
            >
              下一章
              <ChevronRight className="ml-1 h-4 w-4" />
            </Button>
          </nav>
        ) : null}
        </>}
      </div>
    </section>
  );
}
