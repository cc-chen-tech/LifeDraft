import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { isWithinInputLimit, unicodeCharacterLength } from "@/lib/inputLimits";
import { INPUT_LIMITS } from "@/types/input-limits.generated";

// Textarea offsets refer to UTF-16 after the browser folded CRLF into LF.
// Slice the source itself so neither line endings nor spaces are lost.
function selectedText(story: string, start: number, end: number): string {
  let original = 0;
  let from = 0;
  for (let i = 0; i < end; i++) {
    if (i === start) from = original;
    if (story[original] === "\r" && story[original + 1] === "\n") original++;
    original++;
  }
  return start === end ? "" : story.slice(from, original);
}

export function selectionError(story: string, selection: string | null): string | null {
  if (selection === null) return null;
  if (!selection.trim()) return "请在原文中拖选或长按选择要改写的片段。";
  if (!isWithinInputLimit(selection, INPUT_LIMITS.replacementSegment)) {
    return `选区不能超过 ${INPUT_LIMITS.replacementSegment} 字，请缩小范围。`;
  }
  if (story.indexOf(selection) < 0 || story.indexOf(selection) !== story.lastIndexOf(selection)) {
    return "请重新选择一段能在原文中唯一定位的文字。";
  }
  return null;
}

export function StoryEditRange({ story, selection, onChange, disabled }: {
  story: string;
  selection: string | null;
  onChange: (selection: string | null) => void;
  disabled: boolean;
}) {
  const error = selectionError(story, selection);
  return (
    <fieldset className="space-y-2" disabled={disabled}>
      <legend className="text-sm font-medium text-[var(--text-primary)]">改写范围</legend>
      <div className="grid grid-cols-2 gap-1 rounded-[var(--radius-control)] bg-[var(--surface-subtle)] p-1">
        <Button
          type="button" size="touch" aria-pressed={selection === null}
          variant={selection === null ? "chrome" : "quiet"}
          onClick={() => onChange(null)}
        >整篇</Button>
        <Button
          type="button" size="touch" aria-pressed={selection !== null}
          variant={selection !== null ? "chrome" : "quiet"}
          onClick={() => onChange(selection ?? "")}
        >选中片段</Button>
      </div>
      {selection !== null && (
        <>
          <Textarea
            aria-label="原文"
            aria-describedby="story-rewrite-range-hint"
            readOnly
            value={story}
            className="h-32 max-h-[23dvh] resize-none select-text leading-relaxed"
            onSelect={({ currentTarget }) => onChange(selectedText(
              story, currentTarget.selectionStart, currentTarget.selectionEnd,
            ))}
          />
          <p id="story-rewrite-range-hint" aria-live="polite" className="text-xs leading-5 text-[var(--text-secondary)]">
            {error || `已选 ${unicodeCharacterLength(selection)} 字，其余原文保持不变。`}
          </p>
        </>
      )}
    </fieldset>
  );
}
