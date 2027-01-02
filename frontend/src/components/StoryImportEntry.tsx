"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { BookUp, ChevronRight, Crown, FileText, Link2, Loader2, LockKeyhole, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Sheet, SheetClose, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { FeedbackNotice, FormField, Surface } from "@/components/story101";
import { api, type ImportStatus } from "@/lib/api";
import { MEMBERSHIP_CHANGED, openMembership } from "@/lib/membership";

const progress: Record<string, string> = {
  reading: "正在读取原文",
  analyzing: "正在整理前情和人物设定",
  writing: "正在接着最后一幕写",
};

function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
}

interface Props {
  userId?: number;
  verified: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onLogin: () => void;
  onPlay: (gameId: number) => Promise<void>;
}

export function StoryImportEntry({ userId, verified, open, onOpenChange, onLogin, onPlay }: Props) {
  const [member, setMember] = useState<boolean | null>(null);
  const [remaining, setRemaining] = useState<number | null>(null);
  const [job, setJob] = useState<ImportStatus | null>(null);
  const [mode, setMode] = useState<"url" | "pdf">("url");
  const [link, setLink] = useState("");
  const [pdf, setPdf] = useState<File | null>(null);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  const [opening, setOpening] = useState(false);
  const [ready, setReady] = useState(false);
  const key = useRef("");
  const opened = useRef("");
  const request = useRef(0);
  const phase = job && progress[job.status];
  const busy = Boolean(phase) || sending || opening;

  const refresh = useCallback(async (balanceOnly = false) => {
    const current = ++request.current;
    try {
      const access = await api.storyImports.access();
      if (current !== request.current) return;
      setMember(access.available);
      setRemaining(access.remaining ?? null);
      if (!access.available) { setJob(null); return; }
      if (balanceOnly) return;
      // A visit to the homepage must never reopen an already delivered save.
      const latest = access.job;
      if (latest?.status === "completed" && latest.job_id !== key.current) return;
      setJob(latest);
      setReady(latest?.status === "completed");
      setError("");
    } catch {
      if (current === request.current) setError("暂时无法确认导入权限，请重试。");
    }
  }, []);

  useEffect(() => {
    if (!verified || userId == null) return;
    void refresh();
    const changed = () => { void refresh(); };
    window.addEventListener(MEMBERSHIP_CHANGED, changed);
    const revision = request;
    return () => {
      revision.current++;
      window.removeEventListener(MEMBERSHIP_CHANGED, changed);
    };
  }, [verified, userId, refresh]);

  const handleError = useCallback((err: unknown) => {
    const status = (err as {status?: number})?.status;
    if (status === 401) {
      setMember(null);
      setJob(null);
      setError("当前登录已失效，请刷新后重新登录。");
      return;
    }
    if (status === 402) {
      // The shared API client has already opened the membership center.
      setRemaining(0);
      onOpenChange(false);
      return;
    }
    if (status === 403) {
      setMember(false);
      setJob(null);
      return;
    }
    if (status === 404) {
      // A job can expire or be deleted while this tab is in the background.
      setJob(null);
      setReady(false);
      key.current = "";
    }
    if (status === 409) { void refresh(); return; }
    setError(err instanceof Error && status && status < 500 ? err.message : "连接暂时中断，请重新查看进度。");
  }, [refresh, onOpenChange]);

  useEffect(() => {
    if (!job || !phase || sending) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      try {
        const update = await api.storyImports.status(job.job_id);
        if (stopped) return;
        setJob(update.status === "cancelled" ? null : update);
        if (update.status === "cancelled") key.current = "";
        setError("");
        if (update.status === "completed") setReady(true);
        // A balance lookup must never replace a delivered receipt from the poll.
        if (update.status === "failed") void refresh(true);
      } catch (err) {
        if (stopped) return;
        handleError(err);
        if (![401, 403, 404].includes((err as {status?: number})?.status ?? 0)) timer = setTimeout(poll, 5000);
      }
    };
    timer = setTimeout(poll, open ? 1200 : 6000);
    return () => { stopped = true; clearTimeout(timer); };
  }, [job, phase, open, sending, handleError, refresh]);

  const play = useCallback(async (id: number) => {
    setOpening(true);
    setError("");
    try { await onPlay(id); }
    catch { setError("故事已保存，暂时没能打开，请重试。"); }
    finally { setOpening(false); }
  }, [onPlay]);

  useEffect(() => {
    if (!open || !ready || !job?.game_id || opened.current === job.job_id) return;
    opened.current = job.job_id;
    void play(job.game_id);
  }, [open, ready, job, play]);

  async function send(action: "start" | "cancel" | "retry") {
    if (sending) return;
    const source = mode === "pdf" ? pdf : link.trim();
    if (action === "start") {
      if (!source) return;
      if (typeof source === "string" && !/^https:\/\//i.test(source)) {
        setError("请填写以 https:// 开头的公开章节链接。");
        return;
      }
      if (typeof source !== "string" && (!source.size || source.size > 10 * 1024 * 1024)) {
        setError("请选择不超过 10 MB 的文字版 PDF。");
        return;
      }
    }
    request.current++;
    setSending(true);
    setError("");
    try {
      if (!key.current) key.current = requestId();
      const result = action === "start"
        ? await api.storyImports.start(source!, key.current)
        : await api.storyImports[action](job!.job_id);
      setJob(result.status === "cancelled" ? null : result);
      setReady(result.status === "completed");
      if (action === "cancel" || result.status === "failed") key.current = "";
      setLink("");
      setPdf(null);
    } catch (err) {
      handleError(err);
      if (action === "start" && !(err as {status?: number})?.status) await refresh();
    } finally { setSending(false); }
  }

  function resetForm() {
    setJob(null);
    setReady(false);
    setError("");
    key.current = "";
    void refresh(true);
  }

  const creditNotice = remaining !== null && remaining > 0 ? (
    <p className="text-sm text-muted-foreground">还剩 {remaining} 章。续写成功扣 1 章，导入的原文不扣章。</p>
  ) : null;

  return (
    <>
      <Button
        type="button" variant="narrative" size="touch" aria-label="导入故事 会员功能"
        className="h-auto min-h-[4.5rem] w-full justify-start gap-3 whitespace-normal border-warning-border bg-warning-subtle/50 px-4 py-3 text-left hover:bg-warning-subtle"
        onClick={() => {
          if (userId == null) { onLogin(); return; }
          onOpenChange(true);
          if (verified && member === null && error) void refresh();
        }}
      >
        <BookUp className="size-5 shrink-0 text-warning-foreground" />
        <span className="grid min-w-0 flex-1 gap-1">
          <span className="flex flex-wrap items-center gap-2 text-base">
            导入故事
            <span className="inline-flex items-center gap-1 rounded border border-warning-border px-1.5 py-0.5 text-xs text-warning-foreground">
              <Crown className="size-3" />会员功能
            </span>
          </span>
          <span className="text-xs font-normal leading-relaxed text-muted-foreground">
            {phase || (ready ? "续写已完成，打开故事" : "粘贴章节链接或上传 PDF，接着写")}
          </span>
        </span>
        {member ? <ChevronRight className="size-4" /> : <LockKeyhole className="size-4 text-warning-foreground" />}
      </Button>
      <Sheet open={open} onOpenChange={onOpenChange}>
        <SheetContent side="bottom" showCloseButton={false} className="border-0 bg-transparent p-0 shadow-none">
          <Surface variant="overlay" className="relative mx-auto grid max-h-[90dvh] w-full max-w-2xl gap-5 overflow-y-auto rounded-b-none border-b-0 px-5 pt-5 pb-[calc(1.5rem+var(--safe-area-inset-bottom))] sm:px-7">
            <SheetClose asChild>
              <Button variant="quiet" size="icon-touch" className="absolute right-2 top-2" disabled={opening} aria-label="关闭导入面板">
                <X className="size-4" />
              </Button>
            </SheetClose>
            <SheetHeader className="gap-2 p-0 pr-9 text-left">
              <SheetTitle className="flex items-center gap-2"><BookUp className="size-5 text-warning-foreground" />导入故事</SheetTitle>
              <SheetDescription>AI 会先整理前文和设定，再从原文结尾续写。</SheetDescription>
            </SheetHeader>
            {member === null ? (
              error ? <Button variant="narrative" size="touch" onClick={() => void refresh()}>重新检查</Button> : <p role="status">正在确认会员权限…</p>
            ) : !member ? (
              <p className="text-sm leading-6">当前账号暂未开通故事导入。这项功能单独邀请，购买会员不会自动开通。你仍可以开始新游戏，或继续已有的故事。</p>
            ) : phase || sending ? (
              <div className="grid gap-4">
                <p role="status" className="flex items-center gap-2"><Loader2 className="size-4 animate-spin" />{phase || "正在提交原稿"}</p>
                <p className="text-sm text-muted-foreground">可以先关闭面板，稍后从这里查看进度。</p>
                {phase && <Button size="touch" variant="quiet" disabled={sending} onClick={() => send("cancel")}>取消导入</Button>}
              </div>
            ) : job?.status === "completed" && job.game_id ? (
              <div className="grid gap-2">
                <Button size="touch" disabled={opening} onClick={() => play(job.game_id!)}>{opening ? "正在打开" : "打开故事"}</Button>
                <Button size="touch" variant="quiet" disabled={opening} onClick={resetForm}>导入其他故事</Button>
              </div>
            ) : remaining === 0 ? (
              <div className="grid gap-3">
                <p className="text-sm leading-6">本期章节已用完。兑换后可继续导入，已保存的故事仍可阅读和重听。</p>
                <Button size="touch" onClick={() => { onOpenChange(false); openMembership(); }}>前往会员中心</Button>
                {job?.status === "failed" && (
                  <Button size="touch" variant="quiet" onClick={() => send("cancel")}>放弃这次导入</Button>
                )}
              </div>
            ) : job?.status === "failed" ? (
              <div className="grid gap-3">
                <FeedbackNotice tone="danger">{job.message}</FeedbackNotice>
                {job.retryable && creditNotice}
                {job.retryable && <Button size="touch" onClick={() => send("retry")}>重试</Button>}
                <Button size="touch" variant="narrative" onClick={() => send("cancel")}>重新选择原稿</Button>
              </div>
            ) : (
              <form className="grid gap-5" onSubmit={event => { event.preventDefault(); void send("start"); }}>
                <div className="grid grid-cols-2 gap-1 rounded-lg bg-[var(--surface-subtle)] p-1">
                  {(["url", "pdf"] as const).map(value => (
                    <Button key={value} type="button" size="touch" variant={mode === value ? "narrative" : "quiet"}
                      aria-pressed={mode === value} onClick={() => {
                        if (mode !== value) { setMode(value); setPdf(null); setError(""); key.current = ""; }
                      }}>
                      {value === "url" ? <><Link2 />网页链接</> : <><FileText />上传 PDF</>}
                    </Button>
                  ))}
                </div>
                {mode === "url" ? (
                  <FormField key="url" id="story-link" label="章节链接" description="从开篇读到指定章节末尾。仅支持公开的 HTTPS 网页。">
                    {({describedBy}) => (
                      <Input id="story-link" className="h-11" type="url" autoComplete="off" value={link}
                        aria-describedby={describedBy} placeholder="https://…" maxLength={2048}
                        onChange={event => {setLink(event.target.value); key.current = "";}} />
                    )}
                  </FormField>
                ) : (
                  <FormField key="pdf" id="story-file" label="选择 PDF 文件" description="从最后一处正文接着写。支持可复制文字的 PDF，最大 10 MB。">
                    {({describedBy}) => (
                      <div className="relative flex h-12 min-w-0 items-center gap-2 rounded-md border border-[var(--border-interactive)] px-3 text-sm focus-within:ring-2 focus-within:ring-ring">
                        <FileText className="size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                        <span className="min-w-0 flex-1 truncate" aria-live="polite">{pdf?.name || "从设备选择…"}</span>
                        <span className="shrink-0 text-xs text-muted-foreground">{pdf ? "更换文件" : "浏览"}</span>
                        <input type="file" id="story-file" aria-describedby={describedBy} className="absolute inset-0 h-full w-full cursor-pointer opacity-0"
                          accept="application/pdf,.pdf" onChange={event => {setPdf(event.target.files?.[0] ?? null); key.current = "";}} />
                      </div>
                    )}
                  </FormField>
                )}
                <p className="text-xs leading-relaxed text-muted-foreground">
                  请只提交你有权使用的内容。前文会保存到你的私人存档，可随存档删除。最多 120 章、30 万字。
                </p>
                {creditNotice}
                <Button size="touch" type="submit" disabled={busy || (mode === "url" ? !link.trim() : !pdf)}>开始续写</Button>
              </form>
            )}
            {error && <FeedbackNotice tone="danger">{error}</FeedbackNotice>}
          </Surface>
        </SheetContent>
      </Sheet>
    </>
  );
}
