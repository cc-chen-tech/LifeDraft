"use client";

import { useLayoutEffect, useRef } from "react";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { LengthIndicator } from "@/components/ui/length-indicator";
import { FormField } from "@/components/story101";
import { INPUT_LIMITS } from "@/types/input-limits.generated";
import { isWithinInputLimit } from "@/lib/inputLimits";

interface StepPlayerInfoProps {
  disabled?: boolean;
  playerName: string;
  lifeVision: string;
  onPlayerNameChange: (name: string) => void;
  onLifeVisionChange: (vision: string) => void;
}

export function StepPlayerInfo({
  disabled,
  playerName,
  lifeVision,
  onPlayerNameChange,
  onLifeVisionChange,
}: StepPlayerInfoProps) {
  const nameInput = useRef<HTMLInputElement>(null);
  const visionInput = useRef<HTMLTextAreaElement>(null);
  const checkedInitialValues = useRef(false);

  // The server-rendered form is editable while the page scripts load.
  // Adopt early edits once, before a controlled render can clear them.
  useLayoutEffect(() => {
    if (checkedInitialValues.current) return;
    checkedInitialValues.current = true;
    if (disabled) return;
    const name = nameInput.current?.value;
    const vision = visionInput.current?.value;
    if (name && !playerName) onPlayerNameChange(name);
    if (vision && !lifeVision) onLifeVisionChange(vision);
  }, [disabled, playerName, lifeVision, onPlayerNameChange, onLifeVisionChange]);

  const isNameOverLimit = !isWithinInputLimit(playerName, INPUT_LIMITS.name);
  const isVisionOverLimit = !isWithinInputLimit(
    lifeVision,
    INPUT_LIMITS.lifeVision,
  );

  return (
    <div className="mb-8 grid gap-6">
      <FormField id="player-name" label="角色姓名" description="故事会用这个名字称呼你。" error={isNameOverLimit ? `角色姓名不能超过 ${INPUT_LIMITS.name} 字` : undefined} required>
        {({ describedBy, invalid, required }) => <>
          <Input ref={nameInput} disabled={disabled} id="player-name" value={playerName} onChange={(e) => onPlayerNameChange(e.target.value)} placeholder="输入你的角色名" surface="underline" controlSize="touch" className="text-base" aria-describedby={[describedBy, "player-name-count"].filter(Boolean).join(" ")} aria-invalid={invalid} required={required} autoFocus />
          <LengthIndicator id="player-name-count" value={playerName} limit={INPUT_LIMITS.name} announce={false} />
        </>}
      </FormField>
      <FormField id="life-vision" label="人生愿景（可选）" description="写下你希望靠近的人生方向，也可以留空。" error={isVisionOverLimit ? `人生愿景不能超过 ${INPUT_LIMITS.lifeVision} 字` : undefined}>
        {({ describedBy, invalid }) => <>
          <Textarea ref={visionInput} disabled={disabled} id="life-vision" value={lifeVision} onChange={(e) => onLifeVisionChange(e.target.value)} placeholder="描述你希望的人生方向..." surface="underline" controlSize="touch" className="min-h-24 resize-y text-sm" aria-describedby={[describedBy, "life-vision-count"].filter(Boolean).join(" ")} aria-invalid={invalid} />
          <LengthIndicator id="life-vision-count" value={lifeVision} limit={INPUT_LIMITS.lifeVision} announce={false} />
        </>}
      </FormField>
    </div>
  );
}
