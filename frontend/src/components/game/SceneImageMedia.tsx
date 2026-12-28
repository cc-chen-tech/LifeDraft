"use client";

import { useState } from "react";
import { ImageIcon, Loader2, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

interface SceneImageMediaProps {
  scene: {
    scene_id: number;
    image_url: string;
    scene_description: string;
    created_at?: string;
  };
  busy: boolean;
}

/** A failed download must not clear the gallery, discard edits or start a new generation. */
export function SceneImageMedia({ scene, busy }: SceneImageMediaProps) {
  const url = scene.image_url;
  const src = scene.created_at
    ? `${url}${url.includes("?") ? "&" : "?"}t=${new Date(scene.created_at).getTime()}`
    : url;
  return <SceneImageDownload key={`${scene.scene_id}:${src}`} src={src} alt={scene.scene_description} busy={busy} />;
}

function SceneImageDownload({ src, alt, busy }: { src: string; alt: string; busy: boolean }) {
  const [attempt, setAttempt] = useState(0);
  const [status, setStatus] = useState<"loading" | "ready" | "failed">("loading");

  // Remount only this image and bypass a cached failed response. A persistent
  // error gets one automatic retry, then waits for explicit user input.
  const retry = () => {
    setStatus("loading");
    setAttempt(attempt + 1);
  };
  const url = attempt && !/^(data|blob):/.test(src)
    ? `${src}${src.includes("?") ? "&" : "?"}retry=${attempt}`
    : src;

  return (
    <div data-reader-image={status === "ready" ? "ready" : undefined} className="relative aspect-video bg-[var(--surface-subtle)]">
      {status === "loading" && (
        <div className="absolute inset-0 flex items-center justify-center">
          <Loader2 className="w-6 h-6 animate-spin text-muted-foreground" />
        </div>
      )}
      <img
        key={attempt}
        src={url}
        alt={alt}
        className={cn(
          "w-full h-full object-cover transition-opacity duration-300",
          status === "ready" ? "opacity-100" : "opacity-0"
        )}
        onLoad={() => setStatus("ready")}
        onError={() => attempt === 0 ? retry() : setStatus("failed")}
      />
      {status === "failed" && (
        <div className="absolute inset-0 flex flex-col items-center justify-center bg-[var(--surface-reading)] gap-2">
          <ImageIcon className="w-8 h-8 text-muted-foreground opacity-50" />
          <span role="status" className="text-xs text-muted-foreground">图片加载失败</span>
          <Button variant="narrative" size="touch" onClick={retry} disabled={busy}>
            <RefreshCw className="w-3 h-3 mr-1" />
            重新加载
          </Button>
        </div>
      )}
    </div>
  );
}
