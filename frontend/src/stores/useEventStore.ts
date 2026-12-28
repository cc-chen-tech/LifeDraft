/**
 * useEventStore — 事件和故事状态
 * 
 * 管理游戏事件、故事文本和总结相关状态
 */
import { create } from "zustand";
import type { GameEvent } from "@/lib/types";
import api from "@/lib/api";

interface EventState {
  // Current event
  currentEvent: GameEvent | null;
  unconfirmedChoiceGameId: number | null;
  storyText: string; // Accumulated streaming text
  lastSummary: Record<string, unknown> | null; // 年度总结数据

  // Actions
  setCurrentEvent: (event: GameEvent | null) => void;
  appendStoryText: (text: string) => void;
  setStoryText: (text: string) => void;
  clearCurrentEvent: () => void;
  
  // Summary
  generateSummary: (gameId: number, weeks?: number) => Promise<void>;
  clearSummary: () => void;
}

let summaryRequest: AbortController | null = null;

export const useEventStore = create<EventState>((set, get) => ({
  currentEvent: null,
  unconfirmedChoiceGameId: null,
  storyText: "",
  lastSummary: null,

  setCurrentEvent: (event) => {
    if (event === null) {
      set({ currentEvent: null, unconfirmedChoiceGameId: null });
      return;
    }
    
    // Only an unversioned, unfinished preview can reuse the current stream.
    // Rehydrating an event must restore its own prose and options together.
    const currentStory = get().storyText;
    const isPreview = !event.options?.length && !event.event_id && event.revision === undefined && !event.story_date;
    const newStory = (isPreview && currentStory) || event.story || "";
    const newEvent: GameEvent = { 
      ...event,
      story: newStory, 
      options: event.options || [] 
    };
    
    // 只在值变化时才更新
    const currentEvent = get().currentEvent;
    if (JSON.stringify(newEvent) !== JSON.stringify(currentEvent) || newStory !== currentStory) {
      set({ currentEvent: newEvent, storyText: newStory, unconfirmedChoiceGameId: null });
    }
  },

  appendStoryText: (text) => {
    const prev = get().storyText;
    const next = prev + text;
    console.log(`[STORY] append +${text.length} chars (total: ${prev.length} → ${next.length})`);
    set({ storyText: next });
  },

  setStoryText: (text) => {
    const prev = get().storyText;
    if (text !== prev) {
      const action = text.length === 0 ? 'CLEAR' : (text.length < prev.length ? 'TRUNCATE' : 'SET');
      console.log(`[STORY] ${action}: ${prev.length} → ${text.length} chars`);
      set({ storyText: text });
    }
  },

  clearCurrentEvent: () => set({ currentEvent: null, storyText: "", unconfirmedChoiceGameId: null }),

  generateSummary: async (gameId: number, weeks?: number) => {
    get().clearSummary();
    const request = new AbortController();
    summaryRequest = request;
    try {
      const result = await api.gameplay.generateSummary(gameId, { weeks: weeks ?? null }, { signal: request.signal });
      if (!request.signal.aborted) set({ lastSummary: result });
    } catch (error) {
      if (!request.signal.aborted) throw error;
    } finally {
      if (summaryRequest === request) summaryRequest = null;
    }
  },

  clearSummary: () => {
    summaryRequest?.abort();
    summaryRequest = null;
    set({ lastSummary: null });
  },
}));
