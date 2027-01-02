"use client";

import { useState, useEffect, useRef } from "react";
import { useRouter } from "next/navigation";
import Link from "next/link";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { LengthIndicator } from "@/components/ui/length-indicator";
import {
  Sheet,
  SheetContent,
  SheetHeader,
  SheetTitle,
  SheetDescription,
  SheetClose,
} from "@/components/ui/sheet";
import {
  FeedbackNotice,
  FormField,
  PageTransition,
  Surface,
} from "@/components/story101";
import { checkSessionOnNextFrame, useUserStore } from "@/stores/useUserStore";
import { useGameStore } from "@/stores/useGameStore";
import { StoryImportEntry } from "@/components/StoryImportEntry";
import type { GameListItem } from "@/lib/types";
import { useHydration } from "@/hooks/useHydration";
import { openMembership } from "@/lib/membership";
import {
  isWithinInputLimit,
  unicodeCharacterLength,
} from "@/lib/inputLimits";
import { INPUT_LIMITS } from "@/types/input-limits.generated";
import {
  Sparkles,
  FolderOpen,
  BookOpen,
  Loader2,
  LogIn,
  UserPlus,
  Copy,
  Check,
  Play,
  X,
} from "lucide-react";

type AuthMode = "login" | "register" | null;

export default function WelcomePage() {
  const router = useRouter();
  const { isAuthenticated, user, register, login, logout, fetchMe } = useUserStore();
  const {
    gameId, sessionId, playerState, fetchSavedGames, fetchPresets,
    resetCreation, loadGameState, setGameSession,
  } = useGameStore();
  const hydrated = useHydration();
  const [authChecked, setAuthChecked] = useState(false);

  // 页面加载时检查 session（从 Cookie 恢复登录状态）
  useEffect(() => {
    if (!hydrated) return;
    // Verify once regardless of the locally cached sign-in hint.
    return checkSessionOnNextFrame(fetchMe, () => setAuthChecked(true));
  }, [hydrated, fetchMe]);

  const userId = isAuthenticated ? user?.user_id : undefined;
  const [recent, setRecent] = useState<{ owner: number; save: GameListItem } | null>(null);
  const [resuming, setResuming] = useState(false);
  const [resumeFailed, setResumeFailed] = useState(false);
  const resumeRequest = useRef(0);
  const save = recent && recent.owner === userId ? recent.save : null;

  const [authMode, setAuthMode] = useState<AuthMode>(null);
  const [importOpen, setImportOpen] = useState(false);
  const loginToImport = useRef(false);
  const [displayName, setDisplayName] = useState("");
  const [privateId, setPrivateId] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState("");
  const [showPrivateId, setShowPrivateId] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const [membershipIntent, setMembershipIntent] = useState(false);
  const followedInvite = useRef(false);
  useEffect(() => {
    if (!authChecked) return;
    if (!followedInvite.current) {
      followedInvite.current = true;
      if (new URLSearchParams(window.location.search).get("membership") === "1") {
        setMembershipIntent(true);
        if (!userId) setAuthMode("login");
      }
    }
    if (membershipIntent && userId && !authMode && !showPrivateId) {
      setMembershipIntent(false);
      openMembership();
    }
  }, [authChecked, userId, authMode, showPrivateId, membershipIntent]);
  const displayNameWithinLimit = isWithinInputLimit(displayName, INPUT_LIMITS.name);
  const displayNameRemaining = INPUT_LIMITS.name - unicodeCharacterLength(displayName);

  // The server lists unfinished saves newest first. A persisted device ID alone
  // may belong to an earlier login or an unfinished character draft.
  useEffect(() => {
    if (!authChecked || userId == null) return;
    let cancelled = false;
    setRecent(null);
    setResumeFailed(false);
    setResuming(false);
    fetchSavedGames().then((games) => {
      if (cancelled) return;
      const latest = games.find((item) => item.has_progress ?? ((item.week ?? 0) > 0));
      if (latest) setRecent({ owner: userId, save: latest });
    }).catch(() => {});
    fetchPresets().catch(() => {});
    return () => {
      cancelled = true;
      resumeRequest.current += 1;
    };
  }, [authChecked, userId, fetchSavedGames, fetchPresets]);

  const openGame = async (id: number, imported = false) => {
    if (resuming) return;
    const request = ++resumeRequest.current;
    setResuming(true);
    setResumeFailed(false);
    try {
      if (gameId !== id || !sessionId || !playerState) {
        await loadGameState(id);
        if (request !== resumeRequest.current) return;
        setGameSession(id, `session_${id}`);
      }
      router.push("/play");
    } catch {
      if (request === resumeRequest.current) {
        if (imported) throw new Error("故事已保存，暂时没能打开，请重试。");
        setResumeFailed(true);
      }
    } finally {
      if (request === resumeRequest.current) setResuming(false);
    }
  };

  const handleRegister = async () => {
    if (!displayName.trim() || !displayNameWithinLimit) return;
    setIsLoading(true);
    setError("");
    try {
      const userInfo = await register(displayName.trim());
      // Show private ID to user — critical for login
      if (userInfo.private_id) {
        setShowPrivateId(userInfo.private_id);
      }
    } catch (err) {
      setError(String((err as Error).message || "注册失败"));
    } finally {
      setIsLoading(false);
    }
  };

  const handleLogin = async () => {
    if (!privateId.trim()) return;
    setIsLoading(true);
    setError("");
    try {
      await login(privateId.trim());
      setAuthMode(null);
      if (loginToImport.current) setImportOpen(true);
      loginToImport.current = false;
    } catch (err) {
      setError(String((err as Error).message || "登录失败，请检查密钥"));
    } finally {
      setIsLoading(false);
    }
  };

  const handleCopyPrivateId = () => {
    if (showPrivateId) {
      import("@/lib/utils").then(({ copyToClipboard }) => {
        copyToClipboard(showPrivateId).then((success) => {
          if (success) {
            setCopied(true);
            setTimeout(() => setCopied(false), 2000);
          }
        });
      });
    }
  };

  const authFieldId = authMode === "register" ? "display-name-input" : "private-id-input";
  const authErrorId = `${authFieldId}-server-error`;
  const displayNameLengthId = "display-name-input-length";

  return (
    <PageTransition
      aria-label="story101 首页"
      className="mx-auto flex min-h-[100dvh] w-full max-w-3xl flex-col justify-center px-4 py-10 sm:px-6"
    >
      <header className="mb-7 text-center sm:mb-9">
        <h1 className="font-brand text-4xl font-semibold tracking-[-0.04em] text-[var(--text-primary)] sm:text-5xl">
          story101
        </h1>
        <p className="mt-2 text-sm tracking-[0.16em] text-[var(--text-secondary)]">
          人生草稿本
        </p>
      </header>

      <Surface variant="reading" className="w-full border-0 p-4 sm:p-6">
        <div className="grid gap-3">
          {save && (
            <Button
              size="touch"
              className="w-full text-base"
              disabled={resuming}
              onClick={() => openGame(save.game_id)}
            >
              {resuming ? <Loader2 className="size-5 animate-spin" /> : <Play className="size-5" />}
              {resuming ? "正在打开" : "继续游戏"}
              <span className="min-w-0 max-w-[50%] truncate text-sm">{save.player_name}</span>
            </Button>
          )}

          {save && resumeFailed && (
            <FeedbackNotice tone="danger">未能打开这个故事，请重试，或从“加载存档”选择其他故事。</FeedbackNotice>
          )}

          <h2 className="mt-1 text-xs font-medium tracking-wider text-muted-foreground">开始新故事</h2>
          <Button
            variant={save ? "narrative" : "default"}
            size="touch"
            className="w-full text-base"
            asChild={isAuthenticated}
            onClick={isAuthenticated ? undefined : () => setAuthMode("register")}
          >
            {isAuthenticated ? (
              <Link
                href="/create"
                role="button"
                aria-label="新游戏"
                onClick={resetCreation}
              >
                <Sparkles className="size-5" />
                新游戏
              </Link>
            ) : (
              <>
                <Sparkles className="size-5" />
                新游戏
              </>
            )}
          </Button>

          <StoryImportEntry
            key={userId ?? "guest"}
            userId={userId}
            verified={authChecked}
            open={importOpen && userId != null}
            onOpenChange={setImportOpen}
            onLogin={() => { loginToImport.current = true; setAuthMode("login"); }}
            onPlay={(id) => openGame(id, true)}
          />

          <div className="mt-2 grid gap-1 sm:grid-cols-3">
            <Button variant="quiet" size="touch" className="w-full justify-start sm:justify-center" asChild>
              <Link href="/plaza" prefetch={false}><BookOpen className="size-4" /> 浏览故事广场</Link>
            </Button>
            <Button
              variant="quiet"
              size="touch"
              className="w-full justify-start sm:justify-center"
              onClick={() => {
                if (!isAuthenticated) {
                  setAuthMode("login");
                } else {
                  router.push("/saves");
                }
              }}
            >
              <FolderOpen className="size-5" />
              加载存档
            </Button>

            <Button
              variant="quiet"
              size="touch"
              className="w-full justify-start sm:justify-center"
              onClick={() => {
                if (!isAuthenticated) {
                  setAuthMode("login");
                } else {
                  router.push("/presets");
                }
              }}
            >
              <BookOpen className="size-5" />
              角色预设
            </Button>
          </div>
        </div>

        <div className="mt-4 border-t border-[var(--border-default)] pt-2 text-center">
          {isAuthenticated ? (
            <div className="flex flex-wrap items-center justify-center gap-1 text-sm text-[var(--text-secondary)]">
              <span className="px-2">欢迎回来，{user?.display_name || "旅行者"}</span>
              <Button variant="quiet" size="touch" className="text-[var(--warning-foreground)]" onClick={openMembership}>
                会员中心
              </Button>
              <Button variant="quiet" size="touch" onClick={logout}>
                登出
              </Button>
            </div>
          ) : (
            <div className="flex flex-wrap items-center justify-center gap-1">
              <Button variant="quiet" size="touch" onClick={() => setAuthMode("login")}>
                <LogIn className="size-4" />
                登录
              </Button>
              <Button variant="quiet" size="touch" onClick={() => setAuthMode("register")}>
                <UserPlus className="size-4" />
                注册
              </Button>
            </div>
          )}
        </div>
      </Surface>

      {/* Auth Sheet */}
      <Sheet
        open={authMode !== null && !showPrivateId}
        onOpenChange={(open) => {
          if (!open) {
            loginToImport.current = false;
            setAuthMode(null);
            setError("");
            setMembershipIntent(false);
          }
        }}
      >
        <SheetContent
          side="bottom"
          showCloseButton={false}
          className="border-0 bg-transparent p-0 shadow-none"
          overlayClassName="bg-black/60"
        >
          <Surface
            variant="overlay"
            className="relative mx-auto w-full max-w-2xl rounded-b-none border-b-0 px-4 pb-[calc(1rem+var(--safe-area-inset-bottom))] pt-4 sm:px-6"
          >
            <SheetClose asChild>
              <Button
                type="button"
                variant="quiet"
                size="icon-touch"
                className="absolute right-2 top-2"
                aria-label="关闭认证面板"
              >
                <X className="size-4" />
              </Button>
            </SheetClose>

            <SheetHeader className="p-0 pr-12 text-left">
              <SheetTitle className="text-[var(--text-primary)]">
                {authMode === "register" ? "创建账户" : membershipIntent ? "会员邀请" : "登录"}
              </SheetTitle>
              <SheetDescription className="text-[var(--text-secondary)]">
                {authMode === "register"
                  ? "输入一个显示名称开始你的人生旅程"
                  : membershipIntent
                    ? "已有账户请用私有密钥登录，第一次来请先注册。兑换码在登录后填写。"
                    : "使用你的私有密钥登录"}
              </SheetDescription>
            </SheetHeader>

            <form
              className="mt-5 grid gap-4"
              aria-label={authMode === "register" ? "创建账户" : "登录账户"}
              aria-busy={isLoading}
              onSubmit={(event) => {
                event.preventDefault();
                if (authMode === "register") {
                  void handleRegister();
                } else {
                  void handleLogin();
                }
              }}
            >
              {authMode === "register" ? (
                <FormField
                  id="display-name-input"
                  label="显示名称"
                  description="将在首页这样称呼你"
                  required
                >
                  {({ describedBy, required }) => (
                    <>
                      <Input
                        id="display-name-input"
                        name="displayName"
                        value={displayName}
                        onChange={(event) => setDisplayName(event.target.value)}
                        placeholder="你的名字"
                        surface="filled"
                        controlSize="touch"
                        className="text-base"
                        disabled={isLoading}
                        autoFocus
                        required={required}
                        aria-required={required}
                        aria-invalid={Boolean(error) || !displayNameWithinLimit}
                        aria-describedby={[describedBy, displayNameLengthId, error ? authErrorId : undefined].filter(Boolean).join(" ") || undefined}
                      />
                      <div id={displayNameLengthId}>
                        {error ? (
                          <p
                            className={
                              displayNameRemaining < 0
                                ? "mt-1 text-right text-xs text-[var(--danger-foreground)]"
                                : "mt-1 text-right text-xs text-[var(--text-secondary)]"
                            }
                          >
                            {displayNameRemaining < 0
                              ? `已超出 ${Math.abs(displayNameRemaining)} 字`
                              : `还可输入 ${displayNameRemaining} 字`}
                          </p>
                        ) : (
                          <LengthIndicator
                            value={displayName}
                            limit={INPUT_LIMITS.name}
                          />
                        )}
                      </div>
                    </>
                  )}
                </FormField>
              ) : (
                <FormField
                  id="private-id-input"
                  label="私有密钥"
                  description="使用注册时保存的唯一密钥"
                  required
                >
                  {({ describedBy, required }) => (
                    <Input
                      id="private-id-input"
                      name="privateId"
                      value={privateId}
                      onChange={(event) => setPrivateId(event.target.value)}
                      placeholder="私有密钥 (如: XXXX-XXXX-XXXX-...)"
                      surface="filled"
                      controlSize="touch"
                      className="font-mono text-base"
                      disabled={isLoading}
                      autoFocus
                      required={required}
                      aria-required={required}
                      aria-label="私有密钥"
                      aria-invalid={Boolean(error)}
                      aria-describedby={[describedBy, error ? authErrorId : undefined].filter(Boolean).join(" ") || undefined}
                      data-testid="private-id-input"
                    />
                  )}
                </FormField>
              )}

              {error && (
                <div id={authErrorId}>
                  <FeedbackNotice
                    tone="danger"
                    title={authMode === "register" ? "无法创建账户" : "无法登录"}
                  >
                    {error}
                  </FeedbackNotice>
                </div>
              )}

              <Button
                type="submit"
                size="touch"
                className="w-full text-base"
                disabled={
                  isLoading ||
                  (authMode === "register"
                    ? !displayName.trim() || !displayNameWithinLimit
                    : !privateId.trim())
                }
              >
                {isLoading && <Loader2 className="size-4 animate-spin" aria-hidden="true" />}
                {authMode === "register" ? "创建账户" : "登录"}
              </Button>

              <Button
                type="button"
                variant="quiet"
                size="touch"
                className="w-full"
                onClick={() => {
                  setAuthMode(authMode === "register" ? "login" : "register");
                  setError("");
                }}
              >
                {authMode === "register"
                  ? "已有账户？登录"
                  : "没有账户？注册"}
              </Button>
            </form>
          </Surface>
        </SheetContent>
      </Sheet>

      {/* Private ID display after registration */}
      <Sheet
        open={!!showPrivateId}
        onOpenChange={(open) => {
          if (!open) {
            setShowPrivateId(null);
            setAuthMode(null);
          }
        }}
      >
        <SheetContent
          side="bottom"
          showCloseButton={false}
          className="border-0 bg-transparent p-0 shadow-none"
          overlayClassName="bg-black/60"
        >
          <Surface
            variant="overlay"
            className="relative mx-auto w-full max-w-2xl rounded-b-none border-b-0 px-4 pb-[calc(1rem+var(--safe-area-inset-bottom))] pt-4 sm:px-6"
          >
            <SheetClose asChild>
              <Button
                type="button"
                variant="quiet"
                size="icon-touch"
                className="absolute right-2 top-2"
                aria-label="关闭私有密钥面板"
              >
                <X className="size-4" />
              </Button>
            </SheetClose>

            <SheetHeader className="p-0 pr-12 text-left">
              <SheetTitle className="text-[var(--text-primary)]">
                账户创建成功！
              </SheetTitle>
              <SheetDescription className="text-[var(--text-secondary)]">
                请务必保存以下私有密钥，这是你唯一的登录凭证
              </SheetDescription>
            </SheetHeader>

            <div className="mt-5 grid gap-4">
              <Surface
                variant="subtle"
                className="flex items-center gap-2 p-3 font-mono text-sm text-[var(--text-primary)]"
              >
                <code className="min-w-0 flex-1 break-all">{showPrivateId}</code>
                <Button
                  type="button"
                  size="icon-touch"
                  variant="quiet"
                  className="shrink-0"
                  onClick={handleCopyPrivateId}
                  aria-label={copied ? "已复制私有密钥" : "复制私有密钥"}
                >
                  {copied ? (
                    <Check className="size-4 text-[var(--success-foreground)]" />
                  ) : (
                    <Copy className="size-4" />
                  )}
                </Button>
              </Surface>

              <FeedbackNotice
                tone={copied ? "success" : "warning"}
                title={copied ? "私有密钥已复制" : "仅显示一次"}
              >
                {copied
                  ? "请继续把密钥保存在只有你能访问的地方。"
                  : "此密钥仅显示一次，丢失后无法找回"}
              </FeedbackNotice>

              <Button
                size="touch"
                className="w-full text-base"
                onClick={() => {
                  setShowPrivateId(null);
                  setAuthMode(null);
                }}
              >
                我已保存密钥，开始体验
              </Button>
            </div>
          </Surface>
        </SheetContent>
      </Sheet>
    </PageTransition>
  );
}
