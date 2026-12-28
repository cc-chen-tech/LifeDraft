"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Loader2, ImageIcon, RefreshCw } from "lucide-react";
import { cn } from "@/lib/utils";
import { SceneImageMedia } from "./SceneImageMedia";
import { FormField } from "@/components/story101";
import type { RoundSceneImage } from "@/stores/useGameStore";
import { useGameStore } from "@/stores/useGameStore";
import { useSceneImageStore } from "@/stores/useSceneImageStore";

interface RoundSceneImageProps {
  sceneImage: RoundSceneImage | null;
  isLoading: boolean;
  error?: string | null;
  retryable?: boolean;
  isRegenerating?: boolean;
  announceError?: boolean;
  compact?: boolean;
  currentRound: number;
  label?: string;  // ★ 可选标签：事件场景 | 结果场景
  onRefresh: () => void;
  onRetryGeneration?: () => void;
  onRegenerate?: (roundNumber: number, userPrompt: string, sceneId: number) => Promise<void>;
}

export function RoundSceneImageDisplay({
  sceneImage,
  isLoading,
  error,
  isRegenerating = false,
  announceError = true,
  retryable = true,
  compact = false,
  label,
  onRefresh,
  onRetryGeneration,
  onRegenerate,
}: RoundSceneImageProps) {
  const [showRegenerateInput, setShowRegenerateInput] = useState(false);
  const [regeneratePrompt, setRegeneratePrompt] = useState("");
  const enableSceneImage = useGameStore((s) => s.enableSceneImage);
  const regenerateError = useSceneImageStore((s) => s.roundSceneRegenerateError);

  useEffect(() => {
    setShowRegenerateInput(false);
    setRegeneratePrompt("");
  }, [sceneImage?.scene_id, sceneImage?.created_at, sceneImage?.image_url]);

  // 如果禁用自动生成，不显示组件
  if (!enableSceneImage) {
    return null;
  }

  const handleExplicitGenerationRetry = onRetryGeneration || onRefresh;

  if (error && !sceneImage) {
    return (
      <section
        data-slot="round-scene-state"
        role={announceError ? "status" : undefined}
        aria-live={announceError ? "polite" : undefined}
        className="mb-6 border-y border-[var(--border-default)] bg-transparent px-0 py-4 shadow-none"
      >
        <div className="flex flex-col items-center justify-center gap-3 py-6 text-center text-muted-foreground">
          <ImageIcon className="w-8 h-8 opacity-50" />
          <span className="max-w-md text-sm leading-relaxed">{error}</span>
          {retryable && (
            <Button
              variant="narrative"
              size="touch"
              onClick={handleExplicitGenerationRetry}
              disabled={isLoading}
            >
              <RefreshCw className={cn("w-4 h-4 mr-2", isLoading && "animate-spin")} />
              重试生成场景插画
            </Button>
          )}
        </div>
      </section>
    );
  }

  // 加载中状态
  if (isLoading && !sceneImage) {
    return (
      <section
        data-slot="round-scene-state"
        className="mb-6 border-y border-[var(--border-default)] bg-transparent px-0 py-4 shadow-none"
      >
        <div className="flex items-center justify-center gap-2 text-muted-foreground py-8">
          <Loader2 className="w-5 h-5 animate-spin" />
          <span className="text-sm">正在生成场景插画...</span>
        </div>
      </section>
    );
  }

  // 无图片状态
  if (!sceneImage) {
    return (
      <section
        data-slot="round-scene-state"
        className="mb-6 border-y border-[var(--border-default)] bg-transparent px-0 py-4 shadow-none"
      >
        <div className="flex flex-col items-center justify-center gap-3 text-muted-foreground py-6">
          <ImageIcon className="w-8 h-8 opacity-50" />
          {error ? (
            <span className="text-sm text-destructive text-center" role="status" aria-live="polite">
              {error}
            </span>
          ) : (
            <span className="text-sm">暂无场景插画</span>
          )}
          <Button
            variant="narrative"
            size="touch"
            onClick={handleExplicitGenerationRetry}
            disabled={isLoading}
          >
            <RefreshCw className={cn("w-4 h-4 mr-2", isLoading && "animate-spin")} />
            {error ? "重试生成插画" : "生成场景插画"}
          </Button>
        </div>
      </section>
    );
  }

  // 处理重新生成
  const handleRegenerate = async () => {
    if (!onRegenerate || !regeneratePrompt.trim()) return;
    // Only a replacement image (or leaving this scene) clears the draft.
    await onRegenerate(sceneImage.round_number, regeneratePrompt.trim(), sceneImage.scene_id);
  };

  const Caption = compact ? "details" : "div";
  return (
    <figure
      data-slot="round-scene-figure"
      className="mb-6 overflow-hidden rounded-none border-y border-[var(--border-default)] bg-transparent shadow-none"
    >
      <SceneImageMedia scene={sceneImage} busy={isLoading || isRegenerating} />

      {/* 描述区域 */}
      <figcaption className="border-t border-[var(--border-default)] py-3">
        <Caption>
          {compact && <summary className="reader-image-details">{error ? "插画错误与操作" : "插画详情"}</summary>}
        <div className="mb-2 flex items-center justify-between gap-4 text-xs text-[var(--text-secondary)]">
          <span>{label || "场景插画"}</span>
          <span>
            {sceneImage.day_index != null
              ? `第 ${sceneImage.day_index + 1} 天`
              : `第 ${sceneImage.round_number + 1} 轮`}
          </span>
        </div>
        <p className="whitespace-normal break-words text-sm text-muted-foreground">
          {sceneImage.scene_description}
        </p>

        {error && (
          <div
            className="mt-3 border-y border-destructive/30 bg-transparent py-3 text-sm text-destructive"
            role={announceError ? "status" : undefined}
            aria-live={announceError ? "polite" : undefined}
          >
            <p>{error}</p>
            {retryable && (
              <Button
                variant="narrative"
                size="touch"
                className="mt-2"
                onClick={handleExplicitGenerationRetry}
                disabled={isLoading || isRegenerating}
              >
                <RefreshCw className="mr-1 h-3 w-3" />
                重试生成场景插画
              </Button>
            )}
          </div>
        )}

        {isLoading && (
          <div className="mt-2 flex items-center gap-2 text-xs text-muted-foreground">
            <Loader2 className="w-3 h-3 animate-spin" />
            <span>正在获取或生成最新场景插画...</span>
          </div>
        )}

        {/* 重新生成输入框 */}
        {showRegenerateInput && (
          <div className="mt-3 space-y-2 border-t border-border/50 pt-3">
            <FormField
              id={`round-scene-regenerate-${sceneImage.scene_id}`}
              label="插画修改要求"
              description="说明想保留和调整的画面内容。"
            >
              {({ describedBy }) => (
                <Input
                  id={`round-scene-regenerate-${sceneImage.scene_id}`}
                  placeholder="例如：让场景更明亮一些，增加更多人物..."
                  value={regeneratePrompt}
                  onChange={(e) => setRegeneratePrompt(e.target.value)}
                  surface="underline"
                  controlSize="touch"
                  className="text-sm"
                  disabled={isRegenerating}
                  aria-describedby={describedBy}
                />
              )}
            </FormField>
            {regenerateError && <p role="alert" className="text-sm text-destructive">{regenerateError}</p>}
            <div className="flex gap-2">
              <Button
                variant="narrative"
                size="touch"
                onClick={handleRegenerate}
                disabled={isLoading || isRegenerating || !regeneratePrompt.trim()}
              >
                {isRegenerating && <Loader2 className="w-3 h-3 mr-1 animate-spin" />}
                {isRegenerating ? "正在重绘" : "确认生成"}
              </Button>
              <Button
                variant="quiet"
                size="touch"
                onClick={() => setShowRegenerateInput(false)}
                disabled={isRegenerating}
              >
                取消
              </Button>
            </div>
          </div>
        )}

        {/* 操作按钮 */}
        <div className="mt-3 flex items-center justify-end">
          <div className="flex gap-1">
            {onRegenerate && !showRegenerateInput && (
              <Button
                variant="quiet"
                size="touch"
                onClick={() => setShowRegenerateInput(true)}
                disabled={isLoading || isRegenerating}
              >
                <RefreshCw className="w-3 h-3 mr-1" />
                重新生成插画
              </Button>
            )}
            <Button
              variant="quiet"
              size="touch"
              onClick={handleExplicitGenerationRetry}
              disabled={isLoading || isRegenerating || !retryable}
            >
              <RefreshCw className={cn("w-3 h-3 mr-1", isLoading && "animate-spin")} />
              刷新
            </Button>
          </div>
        </div>
        </Caption>
      </figcaption>
    </figure>
  );
}
