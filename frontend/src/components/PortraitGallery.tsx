"use client";

import { useEffect, useRef, useState } from "react";
import Image from "next/image";
import { isRewoundSession, isViewOnlyPortrait, useImageStore } from "@/stores/useImageStore";
import { collectionSource, useSessionStore } from "@/stores/useSessionStore";
import { useUIStore } from "@/stores/useUIStore";
import type { ImageResponse } from "@/lib/types";

export function useGalleryPortraits(gameId: number | null) {
  const source = useSessionStore(collectionSource);
  const loaded = useImageStore(state => state.loadedPortraitSource);
  const rows = useImageStore(state => state.galleryPortraits);
  if (!gameId || source !== loaded) return [];
  return rows.filter(row => row.game_id === gameId && row.image_url);
}

interface PortraitGalleryProps {
  portraits: ImageResponse[];
  disabled: boolean;
  onSelect: (imageId: number) => Promise<void>;
}

export function PortraitGallery({ portraits, disabled, onSelect }: PortraitGalleryProps) {
  const english = useUIStore(state => state.language === "en");
  if (!portraits.length) return null;

  return (
    <section className="space-y-2 border-b border-[var(--border-default)] pb-4">
      <h3 className="text-sm font-medium">{english ? "Previous portraits" : "主角旧形象"}</h3>
      <div className="flex flex-wrap gap-3">
        {portraits.map((image, index) => isViewOnlyPortrait(image) ? (
          <figure key={image.image_id} className="space-y-1 text-center text-xs text-[var(--text-secondary)]">
            <Image
              unoptimized width={64} height={96} src={image.image_url}
              alt={english ? "Previous portrait " + (index + 1) + " (view only)" : "旧形象 " + (index + 1) + "（仅供查看）"}
              className="h-24 w-16 rounded-[var(--radius-control)] border object-contain"
            />
            <figcaption>{english ? "View only" : "仅供查看"}</figcaption>
          </figure>
        ) : (
          <button
            key={image.image_id}
            type="button"
            aria-label={(english ? "Use previous portrait " : "使用旧形象 ") + (index + 1)}
            disabled={disabled}
            onClick={() => void onSelect(image.image_id)}
            className="space-y-1 rounded-[var(--radius-control)] text-xs text-[var(--text-secondary)] hover:text-[var(--text-primary)] focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
          >
            <Image unoptimized width={64} height={96} src={image.image_url} alt="" className="h-24 w-16 rounded-[var(--radius-control)] border object-contain" />
            <span>{english ? "Use" : "使用"}</span>
          </button>
        ))}
      </div>
    </section>
  );
}

// A hard reload of /play restores game state without loading the create step.
export function CollectionPortraitGallery({ gameId, refresh }: {
  gameId: number;
  refresh: () => Promise<boolean>;
}) {
  const portraits = useGalleryPortraits(gameId);
  const source = useSessionStore(collectionSource);
  const restored = useSessionStore(s => s.gameId === gameId && isRewoundSession(s));
  const loading = useImageStore(s => s.isLoadingPlayerImages);
  const loaded = useImageStore(s => s.loadedPortraitSource === source);
  const english = useUIStore(s => s.language === "en");
  const requested = useRef(false);
  const [selecting, setSelecting] = useState(false);
  const [result, setResult] = useState<"success" | "error" | null>(null);

  useEffect(() => {
    if (!restored || loading || loaded || requested.current) return;
    requested.current = true;
    void useImageStore.getState().loadPlayerImages(gameId);
  }, [restored, loading, loaded, gameId]);

  const select = async (imageId: number) => {
    setSelecting(true);
    setResult(null);
    try {
      await useImageStore.getState().selectPlayerImage(imageId);
      if (collectionSource(useSessionStore.getState()) !== source) return;
      if (useImageStore.getState().selectedImageId !== imageId) return;
      setResult("success");
      void refresh();
    } catch {
      setResult("error");
    } finally {
      setSelecting(false);
    }
  };

  return (
    <>
      <PortraitGallery portraits={portraits} disabled={selecting} onSelect={select} />
      {result === "error" && (
        <p className="text-sm text-destructive" role="alert">
          {english ? "Could not select this portrait. Refresh and try again." : "无法选择该形象，请刷新后重试。"}
        </p>
      )}
      {result === "success" && (
        <p className="text-sm text-[var(--text-secondary)]" role="status">
          {english ? "Portrait updated." : "主角形象已更新。"}
        </p>
      )}
    </>
  );
}
