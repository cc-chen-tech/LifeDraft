"use client";

import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { storyVideoApi } from "@/lib/api";
import type { components } from "@/types/api-generated";

type VideoState = components["schemas"]["StoryVideoResponse"];

interface StoryVideoPanelProps {
  gameId: number;
  eventId?: string;
  revision: number;
}

export function StoryVideoPanel({ gameId, eventId, revision }: StoryVideoPanelProps) {
  const [video, setVideo] = useState<VideoState>();
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState<string>();
  const [refreshCount, setRefreshCount] = useState(0);

  useEffect(() => {
    if (isSubmitting) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let quotaRefreshAt: number | undefined;
    let refreshing = false;

    function refreshQuotaIfDue() {
      if (controller.signal.aborted || refreshing ||
          quotaRefreshAt === undefined || Date.now() < quotaRefreshAt) return;
      clearTimeout(timer);
      void refresh(false);
    }

    function onVisible() {
      if (document.visibilityState === "visible") refreshQuotaIfDue();
    }

    async function refresh(retry: boolean) {
      const requestedAt = Date.now();
      refreshing = true;
      try {
        const state = await storyVideoApi.get(gameId, controller.signal);
        if (controller.signal.aborted) return;
        setVideo(state);
        quotaRefreshAt = undefined;
        if (state.job?.status === "submitting" || state.job?.status === "processing") {
          timer = setTimeout(() => void refresh(true), 16_000);
        } else if (state.member && state.enabled && state.daily_limit_reached) {
          // Match the server's UTC+8 quota day, independent of the browser timezone.
          // Use request start time so a response crossing midnight cannot skip a day.
          const dayMs = 24 * 60 * 60 * 1000;
          const offsetMs = 8 * 60 * 60 * 1000;
          const midnight = Math.floor((requestedAt + offsetMs) / dayMs) * dayMs - offsetMs;
          // A slightly fast device may see yesterday's quota at midnight. Check once
          // at 00:00:30 before waiting for the next day if the limit still applies.
          const recheckAt = midnight + 30_000;
          quotaRefreshAt = requestedAt < recheckAt ? recheckAt : midnight + dayMs;
          timer = setTimeout(() => void refresh(false), Math.max(0, quotaRefreshAt - Date.now()));
        }
      } catch {
        if (retry && !controller.signal.aborted) {
          timer = setTimeout(() => void refresh(true), 20_000);
        }
        // A failed quota refresh remains due: retry on return, not on an idle poll.
      } finally {
        refreshing = false;
      }
    }

    document.addEventListener("visibilitychange", onVisible);
    window.addEventListener("focus", refreshQuotaIfDue);
    void refresh(false);
    return () => {
      controller.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
      window.removeEventListener("focus", refreshQuotaIfDue);
    };
  }, [gameId, isSubmitting, refreshCount]);

  if (!video?.member || (!video.enabled && !video.job)) return null;

  const job = video.job;
  const active = job?.status === "submitting" || job?.status === "processing";
  const currentScene = job?.event_id === eventId && job?.revision === revision;
  const canGenerate = video.enabled && eventId && !active && !currentScene && !video.daily_limit_reached;

  async function generate(sceneEventId: string) {
    setIsSubmitting(true);
    setError(undefined);
    try {
      setVideo(await storyVideoApi.create(gameId, { event_id: sceneEventId, revision }));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "短片生成请求失败");
    } finally {
      setIsSubmitting(false);
    }
  }

  return (
    <section aria-label="故事短片" className="my-6 space-y-3 rounded-xl border border-border p-4">
      <h2 className="font-semibold">故事短片</h2>
      {canGenerate && (
        <>
          <p className="text-sm text-muted-foreground">
            把今天的剧情拍成 6 秒短片。生成时会将部分剧情发送给 MiniMax。
          </p>
          <Button type="button" variant="outline" size="sm" disabled={isSubmitting}
            onClick={() => void generate(eventId)}>
            {isSubmitting ? "正在提交…" : "生成故事短片"}
          </Button>
        </>
      )}
      <div role="status" className="space-y-2 text-sm text-muted-foreground">
        {active && <p>正在生成 {job.story_date} 的短片，返回此故事后可查看进度。</p>}
        {job?.status === "failed" && <p>{job.story_date} 的短片生成失败。</p>}
        {job?.status === "ready" && <p>{job.story_date} 的故事短片</p>}
        {video.daily_limit_reached && !active && <p>今日生成额度已用完，北京时间每天 00:00 重置。</p>}
      </div>
      {job?.playback_url && (
        <video
          key={job.playback_url}
          aria-label={`${job.story_date} 的故事短片`}
          className="w-full max-w-2xl rounded-lg bg-black"
          src={job.playback_url}
          controls
          playsInline
          preload="metadata"
          onError={() => setError("短片暂时无法播放，可尝试刷新播放链接。")}
        />
      )}
      {job?.status === "ready" && (!job.playback_url || error) && (
        <Button type="button" variant="outline" size="sm" onClick={() => {
          setError(undefined);
          setRefreshCount((count) => count + 1);
        }}>
          刷新播放链接
        </Button>
      )}
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
    </section>
  );
}
