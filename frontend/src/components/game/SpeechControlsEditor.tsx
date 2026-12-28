"use client";

import { useState } from "react";
import { ChevronDown, Headphones, Plus, Trash2 } from "lucide-react";

import { Button } from "@/components/ui/button";
import type { MiniMaxVoiceOption, SpeechControls } from "@/lib/types";
import { FALLBACK_VOICES } from "./VoicePicker";

const defaults: SpeechControls = { pronunciations: [], mix_voice_id: null, mix_percent: 30, pauses: [] };
const field = "min-h-11 min-w-0 rounded-lg border border-current/15 bg-transparent px-2 text-base";
const hint = "text-xs leading-5 text-[var(--text-secondary)]";

type Props = {
  value?: SpeechControls;
  voices: MiniMaxVoiceOption[];
  narrator: string;
  saving: boolean;
  previewing: boolean;
  onPreview: (draft: SpeechControls) => void;
  onSave: (draft: SpeechControls) => Promise<void>;
};

function normalize(value: SpeechControls): SpeechControls {
  return {
    pronunciations: value.pronunciations.map(({ word, pinyin }) => ({
      word: word.trim(), pinyin: pinyin.toLowerCase().trim().replace(/ü/g, "v").replace(/\s+/g, " "),
    })),
    mix_voice_id: value.mix_voice_id,
    mix_percent: value.mix_voice_id ? value.mix_percent : 30,
    pauses: value.pauses.map(({ after, ms }) => ({ after: after.trim(), ms })),
  };
}

function invalidRule({ pronunciations, pauses }: SpeechControls) {
  for (const { word, pinyin } of pronunciations) {
    const syllables = pinyin.split(" ");
    if (!/^[\u3400-\u9fff]{1,12}$/.test(word)) return "词语请填写 1 至 12 个汉字。";
    if (word.length !== syllables.length || syllables.some(s => !/^[a-z]{1,6}[1-5]$/.test(s)))
      return "每个汉字都要有带声调数字的拼音，音节之间留一个空格。";
  }
  if (new Set(pronunciations.map(p => p.word)).size !== pronunciations.length) return "同一个词只能设置一种读音。";
  for (const { after, ms } of pauses) {
    if (!after || /[<>#\r\n]/.test(after)) return "请填写停顿前的词语或标点，去掉 <、> 和 #。";
    if (ms < 50 || ms > 3000 || ms % 10 !== 0) return "停顿请填 50 至 3000 毫秒，按 10 毫秒递增。";
  }
  if (new Set(pauses.map(p => p.after)).size !== pauses.length) return "同一个位置只能设置一次停顿。";
}

export function SpeechControlsEditor({ value = defaults, voices, narrator, saving, previewing, onPreview, onSave }: Props) {
  const [draft, setDraft] = useState<SpeechControls | null>(null);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  const current = draft ?? value;
  const { pronunciations, mix_voice_id: secondary, mix_percent: percent, pauses } = current;
  const catalog = voices.length ? voices : FALLBACK_VOICES;
  const changed = JSON.stringify(normalize(current)) !== JSON.stringify(normalize(value));
  const update = (patch: Partial<SpeechControls>) => {
    setDraft({ ...current, ...patch });
    setError("");
    setSaved(false);
  };
  const apply = async (preview: boolean) => {
    const next = normalize(current);
    const problem = invalidRule(next);
    setError(problem ?? "");
    if (problem) return;
    if (preview) return onPreview(next);
    try {
      await onSave(next);
      setDraft(null);
      setSaved(true);
    } catch {
      setError("保存失败，当前朗读未更改。请稍后再试。");
    }
  };
  const summary = [
    secondary && secondary !== narrator && "混音 " + percent + "%",
    pronunciations.length > 0 && pronunciations.length + " 个读音",
    pauses.length > 0 && pauses.length + " 处停顿",
  ].filter(Boolean).join(" · ");

  return (
    <details className="group my-3 min-w-0 border-y border-current/10">
      <summary className="flex min-h-12 cursor-pointer list-none items-center gap-2 py-2 text-sm">
        <span className="min-w-0 flex-1">
          <span className="block font-medium">发音、混音与停顿</span>
          {summary && <span className={hint}>{summary}</span>}
        </span>
        {changed && <span className={hint}>未保存</span>}
        <ChevronDown aria-hidden className="size-4 group-open:rotate-180" />
      </summary>
      <fieldset className="min-w-0 space-y-4 pb-4 text-sm" disabled={saving}>
        <div>
          <label className="flex min-h-11 items-center justify-between gap-2 font-medium">
            旁白混音
            <select className={field + " max-w-[64%]"} aria-label="混入音色" value={secondary ?? ""}
              onChange={e => update({ mix_voice_id: e.target.value || null })}>
              <option value="">只用主音色</option>
              {catalog.filter(v => v.voice_id !== narrator || secondary === narrator).map(v => (
                <option value={v.voice_id} key={v.voice_id} disabled={v.voice_id === narrator}>{v.label}</option>
              ))}
            </select>
          </label>
          {secondary && secondary !== narrator && (
            <label className="mt-2 block">
              <span className="tabular-nums">主音色 {100 - percent}% · 混入 {percent}%</span>
              <input className="block h-10 w-full accent-current" type="range" aria-label="混入比例"
                min={1} max={99} value={percent} onChange={e => update({ mix_percent: Number(e.target.value) })} />
            </label>
          )}
          <p className={hint}>{secondary === narrator ? "与主音色相同，暂不混音。" : "混音只影响旁白，人物保留各自的声音。"}</p>
        </div>
        <div>
          <div className="flex items-center justify-between">
            <h3 className="font-medium">发音词典</h3>
            <Button type="button" variant="quiet" className="min-h-11 px-1" disabled={pronunciations.length >= 32}
              onClick={() => update({ pronunciations: [...pronunciations, { word: "", pinyin: "" }] })}>
              <Plus />添加读音
            </Button>
          </div>
          <p className={hint}>例如「重庆」填 chong2 qing4。轻声用 5，ü 用 v。</p>
          {pronunciations.map((p, i) => (
            <div key={i} className="mt-2 grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)_auto] gap-1.5">
              <input className={field} aria-label={"词语 " + (i + 1)} placeholder="重庆" value={p.word} maxLength={12}
                onChange={e => update({ pronunciations: pronunciations.map((x, j) => i === j ? { ...x, word: e.target.value } : x) })} />
              <input className={field} aria-label={"拼音 " + (i + 1)} placeholder="chong2 qing4" value={p.pinyin}
                autoCapitalize="none" spellCheck={false} maxLength={100}
                onChange={e => update({ pronunciations: pronunciations.map((x, j) => i === j ? { ...x, pinyin: e.target.value } : x) })} />
              <Button type="button" variant="quiet" size="icon-touch" aria-label={"删除读音 " + (i + 1)}
                onClick={() => update({ pronunciations: pronunciations.filter((_, j) => i !== j) })}><Trash2 /></Button>
            </div>
          ))}
        </div>
        <div>
          <div className="flex items-center justify-between">
            <h3 className="font-medium">精确停顿</h3>
            <Button type="button" variant="quiet" className="min-h-11 px-1" disabled={pauses.length >= 8}
              onClick={() => update({ pauses: [...pauses, { after: "", ms: 420 }] })}>
              <Plus />添加停顿
            </Button>
          </div>
          <p className={hint}>在词语或标点后停顿 50 至 3000 毫秒。每段开头和结尾除外。</p>
          {pauses.map((p, i) => (
            <div key={i} className="mt-2 flex items-center gap-1.5">
              <input className={field + " flex-1"} aria-label={"停顿位置 " + (i + 1)} placeholder="词语或标点"
                maxLength={24} value={p.after}
                onChange={e => update({ pauses: pauses.map((x, j) => i === j ? { ...x, after: e.target.value } : x) })} />
              <input className={field + " w-20 tabular-nums"} type="number" min={50} max={3000} step={10}
                inputMode="numeric" aria-label={"停顿毫秒 " + (i + 1)} value={p.ms || ""}
                onChange={e => update({ pauses: pauses.map((x, j) => i === j ? { ...x, ms: Number(e.target.value) } : x) })} />
              <span className="text-xs">毫秒</span>
              <Button type="button" variant="quiet" size="icon-touch" aria-label={"删除停顿 " + (i + 1)}
                onClick={() => update({ pauses: pauses.filter((_, j) => i !== j) })}><Trash2 /></Button>
            </div>
          ))}
        </div>
        <div>
          <div className="flex items-center justify-between gap-1">
            <span className={hint}>保存后应用到所有故事</span>
            <Button type="button" variant="quiet" className="min-h-11 px-1" onClick={() => update(defaults)}>恢复默认</Button>
          </div>
          {error && <p role="alert" className="mb-2 text-[var(--danger-foreground)]">{error}</p>}
          {saved && <p role="status" className="mb-2">已应用到朗读。</p>}
          <div className="grid grid-cols-2 gap-2">
            <Button type="button" variant="narrative" size="touch" disabled={previewing} onClick={() => void apply(true)}>
              <Headphones />{previewing ? "试听中…" : "试听效果"}
            </Button>
            <Button type="button" size="touch" disabled={!changed || saving} onClick={() => void apply(false)}>
              {saving ? "正在保存…" : "保存并应用"}
            </Button>
          </div>
        </div>
      </fieldset>
    </details>
  );
}
