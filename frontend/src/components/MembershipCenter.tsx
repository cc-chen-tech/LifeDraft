"use client";

import { useEffect, useRef, useState, type FormEvent } from "react";
import { Bookmark, Check, Copy, X } from "lucide-react";
import { FeedbackNotice, Surface } from "@/components/story101";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Sheet, SheetClose, SheetContent, SheetDescription, SheetTitle } from "@/components/ui/sheet";
import api from "@/lib/api";
import { MEMBERSHIP_CHANGED, OPEN_MEMBERSHIP } from "@/lib/membership";
import { copyToClipboard } from "@/lib/utils";
import type { components } from "@/types/api-generated";

type Account = components["schemas"]["MembershipStatus"];
const names = { trial: "免费体验", starter: "首购包", monthly: "月卡" };

function expiry(value: string) {
  return new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "numeric", day: "numeric",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).format(new Date(value));
}

function Balance({ account }: { account: Account }) {
  const { remaining, paid_remaining: paid, expires_at: until } = account;
  return (
    <div aria-live="polite" className="space-y-1">
      <p className="text-xl font-semibold text-[var(--text-primary)]">
        {remaining == null ? "限量试运营" : remaining > 0 ? `还可续写 ${remaining} 章` : "本期章节已用完"}
      </p>
      {!account.enrolled && <p>首次兑换即加入试运营。章数用完需续购，旧故事仍可读。</p>}
      {account.active_plan && until && (
        <p>{account.active_plan === "starter" ? names.starter : names.monthly}余 {paid} 章，{expiry(until)} 到期（北京时间）</p>
      )}
      {remaining != null && remaining > paid && (
        <p>免费体验还剩 {remaining - paid} 章{paid ? "，优先使用付费章节。" : "，长期有效。"}</p>
      )}
      {remaining === 0 && <p>兑换后可继续原来的故事。已保存的章节仍可阅读和重听。</p>}
    </div>
  );
}

function MembershipContent() {
  const [account, setAccount] = useState<Account | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [failed, setFailed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [code, setCode] = useState("");
  const [notice, setNotice] = useState("");
  const [success, setSuccess] = useState(false);
  const [copied, setCopied] = useState(false);
  const submitting = useRef(false);
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    void api.membership.status(controller.signal).then(value => {
      if (!controller.signal.aborted) setAccount(value);
    }).catch(() => {
      if (!controller.signal.aborted) setFailed(true);
    });
    return () => {
      mounted.current = false;
      controller.abort();
    };
  }, [attempt]);

  async function activate(event: FormEvent) {
    event.preventDefault();
    if (!code.trim() || !account || submitting.current) return;
    submitting.current = true;
    setBusy(true);
    setNotice("");
    setSuccess(false);
    try {
      const next = await api.membership.redeem(code.trim());
      window.dispatchEvent(new Event(MEMBERSHIP_CHANGED));
      if (!mounted.current) return;
      setAccount(next);
      setCode("");
      setNotice(next.already_redeemed
        ? "这个码已经兑换过，章数和有效期不会重复增加。"
        : "兑换成功，章数已更新。");
      setSuccess(true);
    } catch (error) {
      if (!mounted.current) return;
      setNotice(error instanceof Error && "status" in error && error.status === 400
        ? error.message
        : "暂时无法确认结果。请重新打开会员中心查看章数，或用原码重试，无需再次付款。");
    } finally {
      submitting.current = false;
      if (mounted.current) setBusy(false);
    }
  }

  if (failed) return (
    <FeedbackNotice tone="danger" action={
      <Button variant="narrative" size="touch" onClick={() => { setFailed(false); setAttempt(n => n + 1); }}>
        重新读取
      </Button>
    }>暂时无法读取会员信息，请确认已登录。</FeedbackNotice>
  );
  if (!account) return <p role="status">正在读取会员信息…</p>;
  const pending = account.plans.find(plan => plan.plan === account.pending_plan);

  return (
    <>
      <Balance account={account} />
      <div className="flex flex-wrap items-center justify-between gap-x-2">
        <span>公开 ID <strong className="ml-2 select-all font-brand tracking-widest text-[var(--text-primary)]">{account.public_id}</strong></span>
        <Button variant="quiet" size="touch" className="px-2 text-[var(--text-supporting)]" aria-label="复制公开 ID"
          onClick={async () => setCopied(await copyToClipboard(account.public_id))}>
          {copied ? <><Check />已复制</> : <><Copy />复制</>}
        </Button>
      </div>
      {pending ? (
        <p className="text-sm leading-6">
          {names[pending.plan]} {pending.chapters} 章待兑换。遗失请联系邀请人补发，无需重复付款。
        </p>
      ) : account.paid_remaining > 0 ? (
        <p>付费章节用完或到期后可续购，无需提前付款。</p>
      ) : (
        <p className="text-sm leading-6">
          先向邀请人确认名额和收款方式，到账后领码。只发公开 ID，请勿发送登录密钥。
        </p>
      )}
      <form className="grid gap-2" onSubmit={activate}>
        <label htmlFor="membership-code" className="font-medium text-[var(--text-primary)]">兑换码</label>
        <div className="flex gap-2">
          <Input id="membership-code" controlSize="touch" autoComplete="off" spellCheck={false}
            placeholder="粘贴邀请或会员兑换码" maxLength={96} value={code} readOnly={busy}
            aria-invalid={Boolean(notice && !success)}
            onChange={event => { setCode(event.target.value); setNotice(""); }} />
          <Button type="submit" size="touch" disabled={!code.trim() || busy}>
            {busy ? "兑换中" : "兑换"}
          </Button>
        </div>
        {notice && <FeedbackNotice tone={success ? "success" : "danger"} className="p-3">{notice}</FeedbackNotice>}
      </form>
      <div>
        <ul className="divide-y divide-[var(--border-default)] border-y border-[var(--border-default)]">
          {account.plans.map(plan => (
            <li key={plan.plan} className="grid grid-cols-[1fr_auto_4.25rem] items-center gap-2 py-2.5 tabular-nums">
              <span className="text-[var(--text-primary)]">{names[plan.plan]}
                {plan.plan === "trial" && account.enrolled && <span className="ml-2 text-xs">不可领取</span>}
                {plan.plan === "starter" && <span className="ml-2 text-xs text-[var(--warning-foreground)]">
                  {account.pending_plan === "starter" ? "待兑换" : account.starter_available ? "仅限首次" : "不可再购"}
                </span>}
              </span>
              <span>{plan.chapters} 章</span>
              <strong className="text-right font-brand text-base text-[var(--text-primary)]">
                {plan.price_fen ? `¥${plan.price_fen / 100}` : "免费"}
              </strong>
            </li>
          ))}
        </ul>
        <div className="mt-3 grid gap-1 text-[13px] leading-5">
          <p>所有故事共用章数。新章保存成功扣 1 章，含插画和高清朗读。生成失败、重读和重听不扣。</p>
          <p>付费包从兑换起 {account.plans.find(plan => plan.plan === "monthly")?.days} 天有效，含睡眠模式。用完或到期可再购，不自动续费。</p>
        </div>
      </div>
    </>
  );
}

export function MembershipCenter() {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const show = () => setOpen(true);
    window.addEventListener(OPEN_MEMBERSHIP, show);
    return () => window.removeEventListener(OPEN_MEMBERSHIP, show);
  }, []);
  return (
    <Sheet open={open} onOpenChange={setOpen}>
      <SheetContent side="bottom" showCloseButton={false} className="border-0 bg-transparent p-0 shadow-none"
        overlayClassName="bg-black/60">
        <Surface variant="overlay"
          className="relative mx-auto max-h-[92dvh] w-full max-w-lg overflow-y-auto overscroll-contain rounded-b-none border-b-0 px-5 pb-[calc(1.5rem+var(--safe-area-inset-bottom))] sm:px-7">
          <div className="sticky top-0 z-10 -mx-1 flex items-center justify-between bg-[var(--surface-overlay)] py-2">
            <SheetTitle className="flex items-center gap-2 text-base">
              <Bookmark className="size-5 fill-current text-[var(--warning-foreground)]" aria-hidden />会员中心
            </SheetTitle>
            <SheetClose asChild>
              <Button type="button" variant="quiet" size="icon-touch" aria-label="关闭会员中心"><X /></Button>
            </SheetClose>
          </div>
          <SheetDescription className="sr-only">查看章数与有效期，用当前账号兑换。</SheetDescription>
          <div className="grid gap-3 text-sm leading-6 text-[var(--text-supporting)]">
            {open && <MembershipContent />}
          </div>
        </Surface>
      </SheetContent>
    </Sheet>
  );
}
