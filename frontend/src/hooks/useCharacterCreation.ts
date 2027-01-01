"use client";

import { useState, useCallback, useEffect, useMemo, useRef } from "react";
import { useRouter } from "next/navigation";
import { savedChapterLength } from "@/stores/useSessionStore";
import { useGameStore, useSessionStore, CREATION_STEPS, MANUAL_STEPS, AUTO_ADVANCE_STEPS } from "@/stores/useGameStore";
import { useUIStore } from "@/stores/useUIStore";
import { useImageStore } from "@/stores/useImageStore";
import type { CharacterSettings, StoryOrigin } from "@/lib/types";
import api, { type PortraitCandidateState } from "@/lib/api";
import { INPUT_LIMITS } from "@/types/input-limits.generated";
import { isWithinInputLimit, unicodeCharacterLength } from "@/lib/inputLimits";

const STEP_LABELS: Record<string, string> = {
  story_origin: "故事起点",
  gender: "性别",
  world: "世界观",
  portrait: "人物形象",
  family: "家庭背景",
  relationships: "人际关系",
  traits: "性格特征",
};

const STEP_DESCRIPTIONS: Record<string, string> = {
  story_origin: "日期、年龄与时代语境会作为一个完整起点生成",
  gender: "选择你的角色性别",
  world: "AI将为你构建独特的世界观",
  portrait: "AI将为你生成人物形象",
  family: "AI将为你生成家庭背景",
  relationships: "AI将为你创造关键人物关系",
  traits: "AI将基于你的设定生成性格特征",
};

type RelationshipPerson = Record<string, unknown> & {
  name: string;
  role: string;
  relationship: string;
};

type RelationshipCandidate = {
  relationships_description: string;
  key_people: RelationshipPerson[];
};

const RELATIONSHIP_RESULT_ERROR = "人际关系生成结果不完整，已保留原设定";
const RELATIONSHIP_REQUEST_ERROR = "人际关系重新生成失败，已保留原设定，请重试";

function nonEmptyText(value: unknown): string | null {
  return typeof value === "string" && value.trim().length > 0
    ? value.trim()
    : null;
}

function validateRelationshipPerson(value: unknown): RelationshipPerson {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new Error(RELATIONSHIP_RESULT_ERROR);
  }
  const record = value as Record<string, unknown>;
  const name = nonEmptyText(record.name);
  const role = nonEmptyText(record.role);
  const relationship =
    nonEmptyText(record.relationship) ?? nonEmptyText(record.relationship_desc);
  if (!name || !role || !relationship) {
    throw new Error(RELATIONSHIP_RESULT_ERROR);
  }
  return {
    ...record,
    name,
    role,
    relationship,
  };
}

function validateRelationshipCandidate(
  people: RelationshipPerson[],
  summary: unknown,
  expectedCount: number,
): RelationshipCandidate {
  const relationshipsDescription = nonEmptyText(summary);
  const uniqueNames = new Set(
    people.map((person) => person.name.toLocaleLowerCase()),
  );
  if (
    people.length !== expectedCount ||
    uniqueNames.size !== expectedCount ||
    !relationshipsDescription
  ) {
    throw new Error(RELATIONSHIP_RESULT_ERROR);
  }
  return {
    relationships_description: relationshipsDescription,
    key_people: people,
  };
}

async function retryBackgroundGeneration<T>(
  stillCurrent: () => boolean,
  request: () => Promise<T>,
): Promise<T> {
  try {
    return await request();
  } catch (error) {
    const status = (error as { status?: number } | null)?.status;
    if (!stillCurrent() || (error as Error | null)?.name === "AbortError" || (status != null && status < 500)) {
      throw error;
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
    if (!stillCurrent()) throw error;
    return request();
  }
}

function hasContent(value: unknown): boolean {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  return Object.entries(value).some(([key, field]) =>
    !key.startsWith("_") && (Array.isArray(field) ? field.length > 0 : Boolean(nonEmptyText(field)))
  );
}

function withoutDependents(settings: CharacterSettings): CharacterSettings {
  const next = { ...settings };
  for (const key of [
    "world", ...AUTO_ADVANCE_STEPS, "appearance", "character_image", "character_images",
    "personality", "personality_traits", "narrative_style_id", "story_origin_needs_review",
  ]) delete next[key];
  return next;
}

export type ToastType = { type: "success" | "error"; message: string } | null;
export type PresetSaveStatus = "idle" | "saving" | "error";

export interface UseCharacterCreationReturn {
  // Router
  router: ReturnType<typeof useRouter>;
  
  // Game store values
  creationStep: number;
  characterSettings: Record<string, unknown>;
  playerName: string;
  lifeVision: string;
  isPresetLoaded: boolean;
  gameId: number | null;
  
  // Game store actions
  setCreationStep: (step: number) => void;
  nextCreationStep: () => void;
  prevCreationStep: () => void;
  updateCharacterSetting: (key: string, value: unknown) => void;
  replaceCharacterSettings: (settings: CharacterSettings) => void;
  setPlayerName: (name: string) => void;
  setLifeVision: (vision: string) => void;
  resetCreation: () => void;
  setGameSession: (gameId: number, sessionId: string) => void;
  
  // Image store values
  playerImages: Array<{ image_id: number; image_url: string }>;
  selectedImageIndex: number;
  selectedImageId: number | null;
  portraitCandidates: PortraitCandidateState | null;
  isGeneratingImage: boolean;
  imageGenerationError: string | null;
  imageFeedback: string;
  playerImage: { image_id: number; image_url: string } | null;
  
  // Image store actions
  setSelectedImageIndex: (index: number) => void;
  selectPlayerImage: (imageId: number) => Promise<void>;
  enqueuePortraitCandidates: (gameId: number, mode: 'initial' | 'fresh') => Promise<void>;
  retryMissingPortraitSlots: (batchId: number) => Promise<void>;
  setImageFeedback: (feedback: string) => void;
  generatePlayerImage: (
    gameId: number,
    playerName: string,
    characterSettings: CharacterSettings,
    feedback?: string
  ) => Promise<void>;
  refreshPortraitImageJob: (gameId: number) => Promise<void>;
  regeneratePlayerImage: (feedback: string) => Promise<void>;
  regenerateFreshPlayerImage: () => Promise<void>;
  
  // UI store
  language: string;
  
  // Local state
  isGenerating: boolean;
  generationError: string | null;
  feedback: string;
  setFeedback: (feedback: string) => void;
  showPresetSheet: boolean;
  setShowPresetSheet: (show: boolean) => void;
  presetName: string;
  setPresetName: (name: string) => void;
  isSavingPreset: boolean;
  presetSaveStatus: PresetSaveStatus;
  presetSaveMessage: string;
  generatedContent: Record<string, unknown> | null;
  currentSetting: Record<string, unknown> | null;
  selectGender: (value: string) => void;
  isSavingStep: boolean;
  autoGenError: string | null;
  toast: ToastType;
  showToast: (type: "success" | "error", message: string) => void;
  
  // Auto-gen state
  autoGenPhase: "idle" | "generating" | "done";
  setAutoGenPhase: (phase: "idle" | "generating" | "done") => void;
  autoGenLabel: string;
  completedBackgroundSteps: number;
  showDetails: boolean;
  setShowDetails: (show: boolean) => void;
  isBackgroundGenerating: boolean;
  
  // Computed values
  currentStepKey: string;
  isManualStep: boolean;
  isFirstStep: boolean;
  isLastStep: boolean;
  isPortraitStep: boolean;
  hasBasicInfo: boolean;
  
  // Handlers
  handleGenerate: (fb?: string) => Promise<void>;
  handleRegenerate: () => void;
  regenerateSetting: (stepKey: string, feedback: string) => Promise<void>;
  handleAcceptAndNext: () => Promise<void>;
  handleSavePreset: () => Promise<void>;
  handleStartGame: () => Promise<void>;
  runAutoGeneration: (completePhase?: boolean) => Promise<void>;
  
  // Constants
  STEP_LABELS: Record<string, string>;
  STEP_DESCRIPTIONS: Record<string, string>;
  CREATION_STEPS: string[];
  AUTO_ADVANCE_STEPS: string[];
}

export function useCharacterCreation(): UseCharacterCreationReturn {
  const router = useRouter();
  
  const {
    creationStep,
    characterSettings,
    playerName,
    lifeVision,
    isPresetLoaded,
    setCreationStep,
    nextCreationStep,
    prevCreationStep,
    updateCharacterSetting,
    replaceCharacterSettings,
    setPlayerName: storeSetPlayerName,
    setLifeVision: storeSetLifeVision,
    resetCreation,
    gameId,
    setGameSession,
  } = useGameStore();

  const {
    playerImages,
    selectedImageIndex,
    selectedImageId,
    portraitCandidates,
    isGeneratingImage,
    imageGenerationError,
    imageFeedback,
    setSelectedImageIndex,
    selectPlayerImage,
    enqueuePortraitCandidates,
    retryMissingPortraitSlots,
    generatePlayerImage,
    refreshPortraitImageJob,
    regeneratePlayerImage,
    regenerateFreshPlayerImage,
    setImageFeedback,
    clearCache: clearImageCache,
  } = useImageStore();

  const playerImage = playerImages[selectedImageIndex] || playerImages[0] || null;

  const { language } = useUIStore();

  const [isGenerating, setIsGenerating] = useState(false);
  const [generationError, setGenerationError] = useState<string | null>(null);
  const activeGenerationRef = useRef<AbortController | null>(null);
  const activeGenerationPromiseRef = useRef<Promise<Record<string, unknown>> | null>(null);
  const generationRunIdRef = useRef(0);
  const settingEditsRef = useRef(new Map<string, symbol>());
  const isMountedRef = useRef(true);
  const backgroundRunRef = useRef(0);
  const [isSavingStep, setIsSavingStep] = useState(false);
  const [autoGenError, setAutoGenError] = useState<string | null>(null);
  const [feedback, setFeedback] = useState("");
  const [showPresetSheet, setShowPresetSheet] = useState(false);
  const [presetName, setPresetName] = useState("");
  const [isSavingPreset, setIsSavingPreset] = useState(false);
  const [presetSaveStatus, setPresetSaveStatus] = useState<PresetSaveStatus>("idle");
  const [presetSaveMessage, setPresetSaveMessage] = useState("");
  // Only the step that generated a draft can display or accept it.
  const [drafts, setDrafts] = useState<Record<string, Record<string, unknown>>>({});
  const [originNeedsRefresh, setOriginNeedsRefresh] = useState(false);
  const [toast, setToast] = useState<ToastType>(null);

  const showToast = useCallback((type: "success" | "error", message: string) => {
    setToast({ type, message });
    setTimeout(() => setToast(null), 3000);
  }, []);

  // Auto-generation batch state
  const completedBackgroundSteps = AUTO_ADVANCE_STEPS.filter(
    (step) => hasContent(characterSettings[step])
  ).length;
  const allAutoSettingsPresent = completedBackgroundSteps === AUTO_ADVANCE_STEPS.length;
  const [autoGenPhase, setAutoGenPhase] = useState<"idle" | "generating" | "done">(
    allAutoSettingsPresent && !characterSettings.story_origin_needs_review ? "done" : "idle"
  );
  const [autoGenLabel, setAutoGenLabel] = useState("");
  const [showDetails, setShowDetails] = useState(false);

  const autoGenTriggeredRef = useRef<Record<string, boolean>>({});
  const basicInfoVersionRef = useRef(0);

  const [isBackgroundGenerating, setIsBackgroundGenerating] = useState(false);

  useEffect(() => {
    isMountedRef.current = true;
    const settingEdits = settingEditsRef.current;
    return () => {
      isMountedRef.current = false;
      settingEdits.clear();
      generationRunIdRef.current += 1;
      backgroundRunRef.current += 1;
      activeGenerationRef.current?.abort();
      activeGenerationRef.current = null;
      activeGenerationPromiseRef.current = null;
      autoGenTriggeredRef.current = {};
    };
  }, []);

  const currentStepKey = CREATION_STEPS[creationStep];
  const generatedContent = drafts[currentStepKey] ?? null;
  const accepted = characterSettings[currentStepKey];
  const currentSetting = useMemo(() => {
    if (generatedContent) return generatedContent;
    if (currentStepKey === "story_origin" && originNeedsRefresh) return null;
    if (currentStepKey === "gender" && typeof accepted === "string") return { gender: accepted };
    if (!hasContent(accepted)) return null;
    const value = accepted as Record<string, unknown>;
    if (currentStepKey === "gender" && !nonEmptyText(value.gender)) return null;
    return value;
  }, [accepted, currentStepKey, generatedContent, originNeedsRefresh]);
  const isManualStep = MANUAL_STEPS.includes(currentStepKey);
  const isFirstStep = creationStep === 0;
  const isLastStep = creationStep === CREATION_STEPS.length - 1;
  const isPortraitStep = currentStepKey === "portrait";
  const hasBasicInfo =
    playerName.trim().length > 0 &&
    isWithinInputLimit(playerName, INPUT_LIMITS.name) &&
    isWithinInputLimit(lifeVision, INPUT_LIMITS.lifeVision);

  // Only a restored, editable draft owns the persisted session. Typing into
  // a fresh form wins over an in-flight lookup and never edits the old save.
  const detachPreviousSession = useCallback((expectedId = gameId) => {
    const current = useGameStore.getState();
    if (!expectedId || current.gameId !== expectedId || current.characterSettings.story_origin) return;
    useSessionStore.getState().resetSession();
    current.clearCurrentEvent();
    clearImageCache();
  }, [gameId, clearImageCache]);

  const invalidateOriginGeneration = useCallback(() => {
    basicInfoVersionRef.current += 1;
    if (currentStepKey !== "story_origin") return;
    // The server snapshot can still have a null ID when we adopt an early edit.
    // Pending lookups keep their original session ID.
    detachPreviousSession(gameId ?? useGameStore.getState().gameId);
    // The server keeps working after a browser abort. Wait for that request to
    // settle before starting another one for the edited input.
    setIsGenerating(false);
    autoGenTriggeredRef.current[currentStepKey] = false;
    setDrafts({});
    setOriginNeedsRefresh(true);
    setGenerationError(null);
  }, [currentStepKey, detachPreviousSession, gameId]);

  const setPlayerName = useCallback(
    (name: string) => {
      invalidateOriginGeneration();
      storeSetPlayerName(name);
    },
    [invalidateOriginGeneration, storeSetPlayerName]
  );

  const setLifeVision = useCallback(
    (vision: string) => {
      invalidateOriginGeneration();
      storeSetLifeVision(vision);
    },
    [invalidateOriginGeneration, storeSetLifeVision]
  );

  const handleSetPresetName = useCallback((name: string) => {
    setPresetName(name);
    if (presetSaveStatus === "error") {
      setPresetSaveStatus("idle");
      setPresetSaveMessage("");
    }
  }, [presetSaveStatus]);

  const handleSetShowPresetSheet = useCallback((show: boolean) => {
    setShowPresetSheet(show);
    if (!show) {
      setPresetSaveStatus("idle");
      setPresetSaveMessage("");
    }
  }, []);

  const handleGenerate = useCallback(
    async (fb?: string) => {
      if (
        !hasBasicInfo ||
        (fb != null && !isWithinInputLimit(fb, INPUT_LIMITS.feedback))
      ) return;
      const requestInput = { currentStepKey, playerName, lifeVision };
      const requestBasicInfoVersion = basicInfoVersionRef.current;
      const runId = ++generationRunIdRef.current;
      autoGenTriggeredRef.current[currentStepKey] = true;
      setIsGenerating(true);
      setGenerationError(null);

      const previousRequest = activeGenerationPromiseRef.current;
      if (previousRequest) {
        try {
          await previousRequest;
        } catch {
          // The previous result belongs to older input and is ignored below.
        }
      }
      if (
        !isMountedRef.current ||
        runId !== generationRunIdRef.current ||
        requestBasicInfoVersion !== basicInfoVersionRef.current
      ) return;

      const controller = new AbortController();
      activeGenerationRef.current = controller;
      setIsGenerating(true);

      try {
        const request: Promise<Record<string, unknown>> =
          currentStepKey === "story_origin"
            ? api.character.generateStoryOrigin({
                player_name: playerName,
                life_vision: lifeVision,
                previous_settings: characterSettings,
                feedback: fb || null,
                language,
              }, { signal: controller.signal }).then((origin) => origin as unknown as Record<string, unknown>)
            : api.character.generateSetting({
            setting_type: currentStepKey,
            player_name: playerName,
            life_vision: lifeVision,
            previous_settings: characterSettings,
            feedback: fb || null,
            language,
          }, { signal: controller.signal });
        activeGenerationPromiseRef.current = request;
        const result = await request;
        const latestState = useGameStore.getState();
        const latestInput = {
          currentStepKey: CREATION_STEPS[latestState.creationStep],
          playerName: latestState.playerName,
          lifeVision: latestState.lifeVision,
        };
        if (
          !isMountedRef.current ||
          runId !== generationRunIdRef.current ||
          requestBasicInfoVersion !== basicInfoVersionRef.current ||
          latestInput.currentStepKey !== requestInput.currentStepKey ||
          latestInput.playerName !== requestInput.playerName ||
          latestInput.lifeVision !== requestInput.lifeVision
        ) {
          return;
        }
        if (currentStepKey === "gender" && !nonEmptyText(result.gender)) {
          throw new Error("未生成有效性别，请直接选择");
        }
        if (currentStepKey === "world" && !hasContent(result)) {
          throw new Error("世界观内容为空");
        }
        setDrafts((previous) => ({ ...previous, [currentStepKey]: result }));
      } catch (err) {
        if (
          !isMountedRef.current ||
          controller.signal.aborted ||
          runId !== generationRunIdRef.current ||
          requestBasicInfoVersion !== basicInfoVersionRef.current
        ) return;
        console.error("Generation failed:", err);
        setGenerationError("生成失败或等待超时，请重试");
        showToast("error", "生成失败，请重试");
      } finally {
        if (activeGenerationRef.current === controller) {
          activeGenerationRef.current = null;
          activeGenerationPromiseRef.current = null;
          if (isMountedRef.current) setIsGenerating(false);
        }
      }
    },
    [currentStepKey, playerName, lifeVision, characterSettings, language, hasBasicInfo, showToast]
  );

  const cancelStepGeneration = useCallback(() => {
    generationRunIdRef.current += 1;
    settingEditsRef.current.clear();
    activeGenerationRef.current?.abort();
    activeGenerationRef.current = null;
    activeGenerationPromiseRef.current = null;
    autoGenTriggeredRef.current[currentStepKey] = false;
    setIsGenerating(false);
    setGenerationError(null);
    setFeedback("");
  }, [currentStepKey]);

  const navigateBack = useCallback((step?: number) => {
    if (isSavingStep) return;
    cancelStepGeneration();
    backgroundRunRef.current += 1;
    setIsBackgroundGenerating(false);
    setAutoGenError(null);
    setAutoGenPhase("idle");
    if (step == null) prevCreationStep();
    else setCreationStep(step);
  }, [cancelStepGeneration, isSavingStep, prevCreationStep, setCreationStep]);

  const selectGender = useCallback((gender: string) => {
    if (currentStepKey !== "gender") return;
    cancelStepGeneration();
    setDrafts((previous) => ({
      ...previous,
      gender: { gender, gender_description: "" },
    }));
  }, [currentStepKey, cancelStepGeneration]);

  // Auto-generate on step enter
  useEffect(() => {
    const shouldAutoGenerate = 
      !isPortraitStep &&
      hasBasicInfo && 
      !isGenerating && 
      !currentSetting &&
      !autoGenTriggeredRef.current[currentStepKey];
    
    if (shouldAutoGenerate) {
      if (currentStepKey === "story_origin") {
        const timer = setTimeout(() => {
          if (!autoGenTriggeredRef.current[currentStepKey]) {
            void handleGenerate();
          }
        }, 650);
        return () => clearTimeout(timer);
      }
      void handleGenerate();
    }
  }, [currentStepKey, hasBasicInfo, isGenerating, currentSetting, isPortraitStep, handleGenerate]);

  // A reload retains only the game ID locally. Recover an accepted portrait batch
  // and its character facts from the server without creating another generation.
  useEffect(() => {
    if (!gameId || playerName || lifeVision || Object.keys(characterSettings).length) return;
    let cancelled = false;
    const restore = async () => {
      const batch = await api.images.getPortraitCandidates(gameId);
      if (cancelled) return;
      if (!batch || batch.game_id !== gameId) return detachPreviousSession();
      const saved = await api.games.load(gameId);
      const current = useGameStore.getState();
      if (cancelled || current.gameId !== gameId || current.playerName || current.lifeVision ||
          Object.keys(current.characterSettings).length) return;
      const state = saved.player_state;
      const settings = state.character_settings;
      if (saved.game_id !== gameId || !settings?.story_origin || !settings.world ||
          (batch.origin_revision != null && batch.origin_revision !== settings.story_origin.revision) ||
          saved.current_event || state.current_event_data || state.resume_view ||
          (state.timeline?.day_index ?? 0) > 0 || state.day_history?.length ||
          state.story_history?.length || state.round_history?.length || state.decision_history?.length) {
        return detachPreviousSession();
      }
      current.replaceCharacterSettings(settings);
      current.setPlayerName(state.player_name || "");
      current.setLifeVision(state.life_vision || "");
      current.setCreationStep(CREATION_STEPS.indexOf("portrait"));
    };
    void restore().catch(() => {
      // A temporary lookup failure should still allow a reload to recover
      // the draft. The first local edit detaches from that session instead.
    });
    return () => { cancelled = true; };
  }, [gameId, playerName, lifeVision, characterSettings, detachPreviousSession]);

  const portraitOriginNeedsEnqueue = useRef(false);

  // Restoring this step only reads persisted state; creation enqueues at world acceptance.
  useEffect(() => {
    if (!isPortraitStep || !gameId) return;
    let cancelled = false;
    void useImageStore.getState().loadPlayerImages(gameId).then(() => {
      if (!cancelled) void useImageStore.getState().refreshPortraitImageJob(gameId);
    });
    return () => { cancelled = true; };
  }, [isPortraitStep, gameId]);

  // The portrait and character details can be generated concurrently. The
  // completion screen waits on the requests themselves, never on a timer.
  const runAutoGeneration = useCallback(async (completePhase = true) => {
    if (!hasBasicInfo) {
      showToast("error", "角色姓名或人生愿景超过允许长度，请修改后重试");
      return;
    }
    if (completePhase) setAutoGenPhase("generating");
    if (isBackgroundGenerating) return;
    const runId = ++backgroundRunRef.current;
    const settings = { ...useGameStore.getState().characterSettings };
    const revision = (settings.story_origin as StoryOrigin | undefined)?.revision;
    const stillCurrent = () => {
      const current = useGameStore.getState();
      return isMountedRef.current && runId === backgroundRunRef.current &&
        current.gameId === gameId && current.playerName === playerName &&
        current.lifeVision === lifeVision &&
        (current.characterSettings.story_origin as StoryOrigin | undefined)?.revision === revision;
    };

    setAutoGenError(null);
    setIsBackgroundGenerating(true);
    for (const step of AUTO_ADVANCE_STEPS) {
      if (hasContent(settings[step])) continue;
      if (!stillCurrent()) return;
      setAutoGenLabel(STEP_LABELS[step]);
      const input = {
        player_name: playerName,
        life_vision: lifeVision,
        previous_settings: settings,
        language,
      };
      try {
        let result: Record<string, unknown>;
        if (step === "relationships") {
          const people: RelationshipPerson[] = [];
          setAutoGenLabel("生成关键人物");
          for (let pi = 0; pi < 3; pi++) {
            const person = await retryBackgroundGeneration(stillCurrent, () => api.character.generateRelationship({
              ...input, existing_people: people, person_index: pi, total_needed: 3,
            }));
            if (!stillCurrent()) return;
            people.push(validateRelationshipPerson(person));
          }
          setAutoGenLabel("整理人际关系");
          const summary = await retryBackgroundGeneration(stillCurrent, () =>
            api.character.generateRelationshipsSummary({ ...input, key_people: people }));
          result = validateRelationshipCandidate(people, summary.relationships_description, 3);
        } else {
          result = await retryBackgroundGeneration(stillCurrent, () =>
            api.character.generateSetting({ ...input, setting_type: step }));
          if (!hasContent(result)) throw new Error("生成结果为空");
        }
        if (!stillCurrent()) return;
        settings[step] = result;
        updateCharacterSetting(step, result);
      } catch (err) {
        if (!stillCurrent()) return;
        console.error("Character background generation failed", step, err);
        setAutoGenError(STEP_LABELS[step] + "生成失败，已保留完成的设定。");
        setIsBackgroundGenerating(false);
        setAutoGenPhase("idle");
        return;
      }
    }
    if (!stillCurrent()) return;
    setIsBackgroundGenerating(false);
    setAutoGenPhase((phase) => phase === "generating" ? "done" : phase);
  }, [playerName, lifeVision, language, updateCharacterSetting, showToast, hasBasicInfo,
    gameId, isBackgroundGenerating]);

  useEffect(() => {
    if (isPortraitStep && (gameId || isPresetLoaded) && hasBasicInfo && !isBackgroundGenerating &&
        !autoGenError && !allAutoSettingsPresent) {
      void runAutoGeneration(false);
    }
  }, [isPortraitStep, gameId, isPresetLoaded, hasBasicInfo, isBackgroundGenerating,
    autoGenError, allAutoSettingsPresent, runAutoGeneration]);

  const handleAcceptAndNext = useCallback(async () => {
    if (!hasBasicInfo) {
      showToast("error", "角色姓名或人生愿景超过允许长度，请修改后重试");
      return;
    }
    if (isGenerating || isSavingStep || useGameStore.getState().creationStep !== creationStep) return;
    if (isPortraitStep) {
      if (allAutoSettingsPresent) setAutoGenPhase("done");
      else await runAutoGeneration();
      return;
    }
    if (!currentSetting) return;
    if (currentStepKey === "story_origin" && characterSettings.story_origin_needs_review && !generatedContent) {
      showToast("error", "旧设定里的年代有冲突，请先重新生成故事起点");
      return;
    }
    let settings: CharacterSettings = { ...characterSettings };
    const origin = settings.story_origin;
    const changed = Boolean(generatedContent);
    const replacingOrigin = currentStepKey === "story_origin" && changed;
    // A changed world or gender also invalidates portraits and background
    // requests on an already saved draft. Reuse the server's revision guard.
    const resetSavedDraft = gameId && changed && (replacingOrigin ||
      (settings.world != null && !portraitOriginNeedsEnqueue.current));
    setIsSavingStep(true);
    try {
      if (resetSavedDraft && gameId) {
        if (!origin) throw new Error("缺少当前故事起点版本");
        const replacement = await api.games.replaceStoryOrigin(gameId, {
          expected_revision: origin.revision,
          story_origin: replacingOrigin ? currentSetting as unknown as StoryOrigin : origin,
        });
        if (!isMountedRef.current || useGameStore.getState().gameId !== gameId) return;
        settings = replacement.character_settings;
        replaceCharacterSettings(settings);
        clearImageCache();
        portraitOriginNeedsEnqueue.current = true;
      }

      if (replacingOrigin && !gameId) {
        const candidate = currentSetting as unknown as StoryOrigin;
        const year = Number(candidate.start_date.slice(0, 4));
        settings = {
          ...withoutDependents(settings),
          story_origin: candidate, start_date: candidate.start_date,
          era: { year, era_description: candidate.era_description, world_context: candidate.world_context },
          age: {
            age: candidate.starting_age, birth_year: year - candidate.starting_age,
            age_description: candidate.life_stage_description,
          },
        };
      } else if (changed && !replacingOrigin) {
        settings = { ...withoutDependents(settings), [currentStepKey]: currentSetting };
      }
      if (currentStepKey === "world") {
        let portraitGameId: number | null = null;
        if (!gameId) {
          const result = await api.games.create({
            character_settings: settings, player_name: playerName, life_vision: lifeVision, language,
          });
          if (!isMountedRef.current) return;
          portraitGameId = result.game_id;
          setGameSession(result.game_id, result.game_id.toString());
          useSessionStore.setState({ dailyChapterLength: savedChapterLength(result.daily_chapter_length) });
        } else if (portraitOriginNeedsEnqueue.current) {
          const saved = await api.games.patchCharacterSettings(gameId, settings, {
            player_name: playerName.trim(), life_vision: lifeVision,
          });
          if (saved.success === false) throw new Error("世界观保存失败");
          if (!isMountedRef.current || useGameStore.getState().gameId !== gameId) return;
          portraitOriginNeedsEnqueue.current = false;
          portraitGameId = gameId;
        }
        if (portraitGameId) {
          void enqueuePortraitCandidates(portraitGameId, "initial").catch((error) => {
            console.error("[portrait] Failed to enqueue candidates", error);
          });
        }
      }
      if (changed) {
        replaceCharacterSettings(settings);
        setDrafts({});
      }
      setOriginNeedsRefresh(false);
      setFeedback("");
      setGenerationError(null);
      autoGenTriggeredRef.current = {};
      if (replacingOrigin && gameId) setCreationStep(CREATION_STEPS.indexOf("world"));
      else nextCreationStep();
    } catch (error) {
      console.error("[create] Failed to save creation step", error);
      showToast("error", replacingOrigin
        ? "故事起点更新失败，旧设定已保留"
        : gameId ? "角色设定保存失败，请重试" : "创建游戏失败，请重试");
    } finally {
      setIsSavingStep(false);
    }
  }, [
    hasBasicInfo, showToast, isGenerating, isSavingStep, creationStep, isPortraitStep,
    allAutoSettingsPresent, runAutoGeneration, currentSetting, characterSettings,
    generatedContent, currentStepKey, gameId, replaceCharacterSettings, clearImageCache,
    playerName, lifeVision, language, setGameSession, enqueuePortraitCandidates,
    setCreationStep, nextCreationStep,
  ]);

  const handleRegenerate = useCallback(() => {
    if (!isWithinInputLimit(feedback, INPUT_LIMITS.feedback)) return;
    handleGenerate(feedback || undefined);
    setFeedback("");
  }, [handleGenerate, feedback]);

  const regenerateSetting = useCallback(async (stepKey: string, feedback: string) => {
    if (!gameId) {
      console.error("[regenerateSetting] No gameId available");
      throw new Error("游戏未创建");
    }
    if (
      !hasBasicInfo ||
      !isWithinInputLimit(feedback, INPUT_LIMITS.feedback)
    ) {
      throw new Error("输入内容超过允许长度，请缩短后重试");
    }

    // Each feedback card can be submitted independently. Only a newer
    // edit of the same setting supersedes an in-flight edit.
    const edits = settingEditsRef.current;
    const edit = Symbol(stepKey);
    edits.set(stepKey, edit);
    const stillCurrent = () => {
      const current = useGameStore.getState();
      return isMountedRef.current && edits.get(stepKey) === edit &&
        current.gameId === gameId && current.playerName === playerName &&
        current.lifeVision === lifeVision &&
        current.characterSettings.story_origin?.revision === characterSettings.story_origin?.revision;
    };
    setIsGenerating(true);
    try {
      console.log(`[regenerateSetting] Regenerating ${stepKey}`);

      if (stepKey === "relationships") {
        const relationshipState = characterSettings.relationships;
        const rawExistingPeople =
          relationshipState &&
          typeof relationshipState === "object" &&
          !Array.isArray(relationshipState)
            ? (relationshipState as Record<string, unknown>).key_people
            : undefined;
        const existingPeople = Array.isArray(rawExistingPeople)
          ? rawExistingPeople
          : [];
        const totalNeeded = existingPeople.length > 0 ? existingPeople.length : 3;
        const candidatePeople: RelationshipPerson[] = [];

        for (let personIndex = 0; personIndex < totalNeeded; personIndex += 1) {
          const generatedPerson = await api.character.generateRelationship({
            player_name: playerName,
            life_vision: lifeVision,
            previous_settings: characterSettings,
            existing_people: candidatePeople,
            person_index: personIndex,
            total_needed: totalNeeded,
            feedback: feedback || null,
            language,
          });
          if (!stillCurrent()) return;
          candidatePeople.push(validateRelationshipPerson(generatedPerson));
        }

        const summaryResult = await api.character.generateRelationshipsSummary({
          player_name: playerName,
          life_vision: lifeVision,
          previous_settings: characterSettings,
          key_people: candidatePeople,
          language,
        });
        if (!stillCurrent()) return;
        const candidate = validateRelationshipCandidate(
          candidatePeople,
          summaryResult.relationships_description,
          totalNeeded,
        );

        await api.games.patchCharacterSettings(gameId, {
          relationships: candidate,
        });
        if (!stillCurrent()) return;
        updateCharacterSetting(stepKey, candidate);
        console.log("[regenerateSetting] relationships committed successfully");
        return;
      }

      const result = await api.character.generateSetting({
        setting_type: stepKey,
        player_name: playerName,
        life_vision: lifeVision,
        previous_settings: characterSettings,
        language,
        feedback: feedback || null,
      });

      if (!stillCurrent()) return;
      updateCharacterSetting(stepKey, result);
      console.log(`[regenerateSetting] ${stepKey} regenerated successfully`);
    } catch (err) {
      if (!stillCurrent()) return;
      console.error(`[regenerateSetting] Failed to regenerate ${stepKey}:`, err);
      if (
        stepKey === "relationships" &&
        (!(err instanceof Error) || !err.message.startsWith("人际关系"))
      ) {
        throw new Error(RELATIONSHIP_REQUEST_ERROR);
      }
      throw err;
    } finally {
      if (edits.get(stepKey) === edit) {
        edits.delete(stepKey);
        if (isMountedRef.current && edits.size === 0) setIsGenerating(false);
      }
    }
  }, [gameId, playerName, lifeVision, characterSettings, language, updateCharacterSetting, hasBasicInfo]);

  const handleSavePreset = useCallback(async () => {
    if (
      !presetName.trim() ||
      !isWithinInputLimit(presetName, INPUT_LIMITS.name) ||
      !hasBasicInfo
    ) return;
    setIsSavingPreset(true);
    setPresetSaveStatus("saving");
    setPresetSaveMessage("正在保存角色预设...");
    try {
      await api.presets.create({
        preset_name: presetName.trim(),
        player_name: playerName,
        life_vision: lifeVision,
        character_settings: characterSettings,
      });
      handleSetShowPresetSheet(false);
      setPresetName("");
      setPresetSaveStatus("idle");
      setPresetSaveMessage("");
      showToast("success", "预设保存成功");
    } catch (err) {
      console.error("Save preset failed:", err);
      setPresetSaveStatus("error");
      setPresetSaveMessage("保存失败，预设未保存，请重试。");
      showToast("error", "保存失败，请重试");
    } finally {
      setIsSavingPreset(false);
    }
  }, [presetName, playerName, lifeVision, characterSettings, handleSetShowPresetSheet, showToast, hasBasicInfo]);

  const handleStartGame = useCallback(async () => {
    if (isGenerating) {
      console.warn("[create] Already generating, ignoring click");
      return;
    }
    
    if (!playerName.trim()) {
      showToast("error", "请先输入角色姓名");
      return;
    }

    if (!hasBasicInfo) {
      showToast("error", "角色姓名或人生愿景超过允许长度，请修改后重试");
      return;
    }
    if (
      !characterSettings.story_origin ||
      characterSettings.story_origin_needs_review === true
    ) {
      showToast("error", "请先确认完整的故事起点");
      setAutoGenPhase("idle");
      setCreationStep(0);
      return;
    }
    
    if (!allAutoSettingsPresent || isBackgroundGenerating || originNeedsRefresh ||
        !characterSettings.gender || !hasContent(characterSettings.world)) {
      showToast("error", "请先补全角色设定");
      setAutoGenPhase("idle");
      const missingStep = originNeedsRefresh ? "story_origin" : !characterSettings.gender
        ? "gender" : !hasContent(characterSettings.world) ? "world" : "portrait";
      setCreationStep(CREATION_STEPS.indexOf(missingStep));
      return;
    }

    setIsGenerating(true);
    try {
      if (gameId) {
        try {
          const saved = await api.games.patchCharacterSettings(gameId, characterSettings, {
            player_name: playerName.trim(), life_vision: lifeVision,
          });
          if (saved.success === false) throw new Error("保存失败");
        } catch (error) {
          console.error("[create] Failed to save character settings", error);
          showToast("error", "角色设定保存失败，已保留当前内容，请重试");
          return;
        }
      }
      
      if (!isMountedRef.current || useGameStore.getState().gameId !== gameId) return;
      const presetSuffix = `_${new Date().toLocaleDateString("zh-CN").replace(/\//g, "-")}`;
      const autoPresetName =
        unicodeCharacterLength(playerName) + unicodeCharacterLength(presetSuffix) <= INPUT_LIMITS.name
          ? `${playerName}${presetSuffix}`
          : playerName;
      try {
        await api.presets.create({
          preset_name: autoPresetName,
          player_name: playerName,
          life_vision: lifeVision,
          character_settings: characterSettings,
        });
        console.log("[create] Auto-preset saved:", autoPresetName);
      } catch (saveErr) {
        console.warn("Auto-save preset failed (non-blocking):", saveErr);
      }

      if (!isMountedRef.current || useGameStore.getState().gameId !== gameId) return;
      if (gameId) {
        const saved = await api.games.load(gameId);
        if (!isMountedRef.current || useGameStore.getState().gameId !== gameId) return;
        useSessionStore.setState({ dailyChapterLength: savedChapterLength(saved.daily_chapter_length) });
        console.log("[create] Navigating to first story day...");
        router.push("/play");
        return;
      }

      const result = await api.games.create({
        character_settings: characterSettings,
        player_name: playerName,
        life_vision: lifeVision,
        language,
      });
      
      if (!isMountedRef.current || useGameStore.getState().gameId !== gameId) return;
      console.log("[create] Game created:", result.game_id);
      useGameStore.getState().setGameSession(result.game_id, result.game_id.toString());
      useSessionStore.setState({ dailyChapterLength: savedChapterLength(result.daily_chapter_length) });
      
      console.log("[create] Navigating to first story day...");
      router.push("/play");
    } catch (err) {
      console.error("[create] Start game failed:", err);
      showToast("error", "创建游戏失败，请重试");
    } finally {
      setIsGenerating(false);
    }
  }, [isGenerating, playerName, lifeVision, characterSettings, gameId, language, router, showToast, hasBasicInfo, setCreationStep, allAutoSettingsPresent, isBackgroundGenerating, originNeedsRefresh]);

  return {
    // Router
    router,
    
    // Game store values
    creationStep,
    characterSettings,
    playerName,
    lifeVision,
    isPresetLoaded,
    gameId,
    
    // Game store actions
    setCreationStep: navigateBack,
    nextCreationStep,
    prevCreationStep: navigateBack,
    updateCharacterSetting,
    replaceCharacterSettings,
    setPlayerName,
    setLifeVision,
    resetCreation,
    setGameSession,
    
    // Image store values
    playerImages,
    selectedImageIndex,
    selectedImageId,
    portraitCandidates,
    isGeneratingImage,
    imageGenerationError,
    imageFeedback,
    playerImage,
    
    // Image store actions
    setSelectedImageIndex,
    selectPlayerImage,
    enqueuePortraitCandidates,
    retryMissingPortraitSlots,
    setImageFeedback,
    generatePlayerImage,
    refreshPortraitImageJob,
    regeneratePlayerImage,
    regenerateFreshPlayerImage,
    
    // UI store
    language,
    
    // Local state
    isGenerating,
    generationError,
    feedback,
    setFeedback,
    showPresetSheet,
    setShowPresetSheet: handleSetShowPresetSheet,
    presetName,
    setPresetName: handleSetPresetName,
    isSavingPreset,
    presetSaveStatus,
    presetSaveMessage,
    generatedContent,
    currentSetting,
    selectGender,
    isSavingStep,
    autoGenError,
    toast,
    showToast,
    
    // Auto-gen state
    autoGenPhase,
    setAutoGenPhase,
    autoGenLabel,
    completedBackgroundSteps,
    showDetails,
    setShowDetails,
    isBackgroundGenerating,
    
    // Computed values
    currentStepKey,
    isManualStep,
    isFirstStep,
    isLastStep,
    isPortraitStep,
    hasBasicInfo,
    
    // Handlers
    handleGenerate,
    handleRegenerate,
    regenerateSetting,
    handleAcceptAndNext,
    handleSavePreset,
    handleStartGame,
    runAutoGeneration,
    
    // Constants
    STEP_LABELS,
    STEP_DESCRIPTIONS,
    CREATION_STEPS,
    AUTO_ADVANCE_STEPS,
  };
}
