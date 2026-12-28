"use client";

import { Check, Headphones, Play, Search, X } from "lucide-react";
import { useMemo, useState } from "react";

import type { MiniMaxVoiceOption } from "@/lib/types";
import { Sheet, SheetContent, SheetDescription, SheetTitle, SheetTrigger } from "@/components/ui/sheet";
import { cn } from "@/lib/utils";

interface VoicePickerProps {
  narrator?: boolean;
  voices: MiniMaxVoiceOption[];
  selectedVoiceId: string;
  previewingVoice: string | null;
  onSelectVoice: (voiceId: string) => void;
  onPreviewVoice: (voiceId: string) => void;
}

const STORY_LANGUAGES = ["普通话", "粤语"] as const;
const RECOMMENDED_VOICE_IDS = [
  "female-shaonv",
  "male-qn-qingse",
  "female-yujie",
  "female-chengshu",
];
export const FALLBACK_VOICES: MiniMaxVoiceOption[] = [
  { voice_id: "female-shaonv", label: "少女音色", language: "普通话", group: "标准音色", recommended: true },
  { voice_id: "male-qn-qingse", label: "青涩青年音色", language: "普通话", group: "标准音色", recommended: true },
  { voice_id: "female-yujie", label: "御姐音色", language: "普通话", group: "标准音色", recommended: true },
  { voice_id: "female-chengshu", label: "成熟女性音色", language: "普通话", group: "标准音色", recommended: true },
];

export function VoicePicker({
  narrator,
  voices,
  selectedVoiceId,
  previewingVoice,
  onSelectVoice,
  onPreviewVoice,
}: VoicePickerProps) {
  const [libraryOpen, setLibraryOpen] = useState(false);
  const [language, setLanguage] = useState<(typeof STORY_LANGUAGES)[number]>("普通话");
  const [search, setSearch] = useState("");
  const catalog = voices.length > 0 ? voices : FALLBACK_VOICES;
  const selectedVoice = catalog.find((voice) => voice.voice_id === selectedVoiceId) ?? catalog[0];
  const recommendedVoices = RECOMMENDED_VOICE_IDS
    .map((voiceId) => catalog.find((voice) => voice.voice_id === voiceId))
    .filter((voice): voice is MiniMaxVoiceOption => Boolean(voice));
  const visibleVoices = useMemo(() => {
    const query = search.trim().toLowerCase();
    return catalog.filter((voice) => {
      if (voice.language !== language) return false;
      return !query || [voice.label, voice.language, voice.group]
        .some((value) => value.toLowerCase().includes(query));
    });
  }, [catalog, language, search]);
  const groupedVoices = useMemo(() => {
    const groups = new Map<string, MiniMaxVoiceOption[]>();
    visibleVoices.forEach((voice) => {
      const group = groups.get(voice.group) ?? [];
      group.push(voice);
      groups.set(voice.group, group);
    });
    return [...groups.entries()];
  }, [visibleVoices]);

  const closeLibrary = () => setLibraryOpen(false);
  const selectVoice = (voiceId: string) => {
    onSelectVoice(voiceId);
    closeLibrary();
  };

  return (
    <div>
      <h3 className="text-sm font-medium text-[var(--text-supporting)]">{narrator ? "旁白音色" : "朗读音色"}</h3>
      <div className="flex min-h-16 items-center justify-between gap-4">
        <div>
          <p className="text-lg">{selectedVoice.label}</p>
          <p className="text-xs text-[var(--text-secondary)]">{selectedVoice.language} · 当前使用</p>
        </div>
        <button type="button" className="inline-flex min-h-11 items-center gap-2 text-sm text-[var(--success-foreground)]"
          onClick={() => onPreviewVoice(selectedVoice.voice_id)} disabled={previewingVoice === selectedVoice.voice_id}
          aria-label="试听当前音色">
          <Headphones className="size-4" />{previewingVoice === selectedVoice.voice_id ? "试听中" : "试听"}
        </button>
      </div>
      <Sheet open={libraryOpen} onOpenChange={setLibraryOpen}>
        <SheetTrigger asChild>
          <button type="button" aria-label="查看全部中文音色"
            className="flex min-h-12 w-full items-center justify-between text-sm">
            音色库 <span aria-hidden="true">›</span>
          </button>
        </SheetTrigger>
        <SheetContent side="bottom" showCloseButton={false} overlayClassName="z-[64]"
          className="settings-sheet z-[65] gap-0 overflow-y-auto border-0 bg-[var(--surface-reading)] px-6 pb-6 [--settings-width:32rem] sm:px-8">
          <SheetDescription className="sr-only">搜索、试听或选择普通话和粤语旁白。</SheetDescription>
            <div className="mb-5 flex items-start justify-between gap-4">
              <div>
                <p className="text-xs tracking-[0.16em] text-[var(--text-secondary)]">官方音色</p>
                <SheetTitle className="mt-1 font-serif text-2xl">全部中文音色</SheetTitle>
              </div>
              <button
                type="button"
                className="inline-flex h-11 w-11 items-center justify-center rounded-[var(--radius-control)] text-[var(--text-secondary)] hover:bg-[var(--surface-subtle)] hover:text-[var(--text-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring)]"
                onClick={closeLibrary}
                aria-label="关闭全部中文音色"
              >
                <X className="h-5 w-5" />
              </button>
            </div>

            <label className="flex min-h-11 items-center gap-2 rounded-[var(--radius-control)] border border-[var(--border-default)] bg-[var(--surface-canvas)] px-3 text-[var(--text-secondary)]" htmlFor="voice-search">
              <Search className="h-4 w-4 shrink-0" />
              <input
                id="voice-search"
                type="search"
                value={search}
                onChange={(event) => setSearch(event.target.value)}
                placeholder="搜索名称，例如：少女、男声、旁白、粤语"
                className="min-w-0 flex-1 bg-transparent text-sm text-[var(--text-primary)] outline-none placeholder:text-[var(--text-secondary)]"
                aria-label="搜索音色"
              />
            </label>

            <div className="my-5 flex gap-2" role="tablist" aria-label="语言筛选">
              {STORY_LANGUAGES.map((item) => (
                <button
                  key={item}
                  type="button"
                  role="tab"
                  aria-selected={language === item}
                  className={cn(
                    "rounded-full border px-3 py-1.5 text-xs transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring)]",
                    language === item
                      ? "border-[var(--border-strong)] bg-[var(--surface-subtle)] text-[var(--text-primary)]"
                      : "border-[var(--border-default)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]",
                  )}
                  onClick={() => setLanguage(item)}
                >
                  {item}
                </button>
              ))}
            </div>

            {recommendedVoices.length > 0 && !search.trim() && language === "普通话" && (
              <section className="my-4">
                <h3 className="text-xs text-[var(--text-secondary)]">为故事推荐</h3>
                <div className="flex flex-wrap gap-x-5">
                  {recommendedVoices.map(voice => (
                    <button key={voice.voice_id} type="button" className="min-h-11 text-sm" aria-label={`使用推荐音色：${voice.label}`}
                      aria-pressed={voice.voice_id === selectedVoiceId} onClick={() => selectVoice(voice.voice_id)}>
                      {voice.label}
                    </button>
                  ))}
                </div>
              </section>
            )}
            <div aria-live="polite">
              {groupedVoices.length > 0 ? groupedVoices.map(([group, groupVoices]) => (
                <section key={group} className="mt-5">
                  <h3 className="mb-2 text-xs font-medium text-[var(--text-secondary)]">{group}</h3>
                  <div className="space-y-1">
                    {groupVoices.map((voice) => {
                      const selected = voice.voice_id === selectedVoice.voice_id;
                      return (
                        <div
                          key={voice.voice_id}
                          className={cn(
                            "flex min-h-12 w-full items-center justify-between gap-2 rounded-[var(--radius-control)] px-3 text-left text-sm transition-colors",
                            selected
                              ? "bg-[var(--surface-subtle)] text-[var(--text-primary)]"
                              : "text-[var(--text-primary)] hover:bg-[var(--surface-subtle)]",
                          )}
                        >
                          <button
                            type="button"
                            className="flex min-h-11 min-w-0 flex-1 items-center gap-2 rounded-[var(--radius-control)] text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring)]"
                            onClick={() => selectVoice(voice.voice_id)}
                            aria-label={`选择${voice.label}`}
                          >
                            <span className="truncate">{voice.label}</span>
                            {selected ? <Check className="h-3.5 w-3.5 shrink-0 text-[var(--text-secondary)]" /> : null}
                          </button>
                          <button
                            type="button"
                            className="inline-flex min-h-11 shrink-0 items-center gap-1 rounded px-2 text-xs text-[var(--text-secondary)] transition-colors hover:bg-[var(--surface-canvas)] hover:text-[var(--text-primary)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--ring)]"
                            onClick={() => onPreviewVoice(voice.voice_id)}
                            disabled={previewingVoice === voice.voice_id}
                            aria-label={`试听${voice.label}`}
                          >
                            <Play className="h-3 w-3" />
                            {previewingVoice === voice.voice_id ? "试听中" : "试听"}
                          </button>
                        </div>
                      );
                    })}
                  </div>
                </section>
              )) : (
                <p className="py-10 text-center text-sm text-[var(--text-secondary)]">没有找到匹配的中文音色</p>
              )}
            </div>
            <p className="mt-7 border-t border-[var(--border-default)] pt-4 text-xs text-[var(--text-secondary)]">只显示中文音色 · 选择后会用于下一次生成</p>
        </SheetContent>
      </Sheet>
    </div>
  );
}
