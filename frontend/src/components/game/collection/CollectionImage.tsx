"use client";

import { useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";

/** Mount with a URL key so a failed request cannot hide a later image. */
export function CollectionImage({ src, name, className, fallback }: {
  src: string;
  name: string;
  className: string;
  fallback?: ReactNode;
}) {
  const [failed, setFailed] = useState(false);
  if (failed) {
    return fallback ?? (
      <div className="flex h-full flex-col items-center justify-center gap-2 text-sm text-muted-foreground">
        图片暂时无法显示
        <Button variant="outline" size="touch" onClick={() => setFailed(false)}>
          重新加载图片
        </Button>
      </div>
    );
  }
  // The same-origin file route needs the reader's session cookie.
  // eslint-disable-next-line @next/next/no-img-element
  return <img src={src} alt={name} className={className} loading="lazy" onError={() => setFailed(true)} />;
}
