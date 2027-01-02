/**
 * Welcome Page Tests
 * Tests all interactive elements on the welcome/home page
 */
import React from 'react';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import WelcomePage from '@/app/page';
import { useUserStore } from '@/stores/useUserStore';
import { useGameStore } from '@/stores/useGameStore';
import { spyOnStoreMethods } from '@/__tests__/helpers/store-spy';
import * as utils from '@/lib/utils';
import { api } from '@/lib/api';
import { MEMBERSHIP_CHANGED, OPEN_MEMBERSHIP } from '@/lib/membership';

// Mock useRouter
const mockPush = jest.fn();
jest.mock('next/navigation', () => ({
  useRouter: () => ({
    push: mockPush,
    replace: jest.fn(),
    back: jest.fn(),
  }),
}));

const USER_METHODS = ['register', 'login', 'logout', 'fetchMe'] as const;
const GAME_METHODS = ['resetCreation', 'fetchSavedGames', 'fetchPresets', 'setGameSession', 'setCreationStep', 'nextCreationStep', 'prevCreationStep', 'updateCharacterSetting', 'setPlayerName', 'setLifeVision', 'loadGameState', 'setOpeningStory'] as const;

type UserStoreSpy = ReturnType<typeof spyOnStoreMethods<typeof useUserStore, (typeof USER_METHODS)[number]>>;
type GameStoreSpy = ReturnType<typeof spyOnStoreMethods<typeof useGameStore, (typeof GAME_METHODS)[number]>>;

function setupDefaultState() {
  useUserStore.setState({
    user: null,
    token: null,
    isAuthenticated: false,
  });
  useGameStore.setState({
    gameId: null,
    sessionId: null,
    playerState: null,
    progress: null,
    roundInfo: null,
    currentEvent: null,
    storyText: '',
    isGameOver: false,
    savedGames: [],
    presets: [],
    creationStep: 0,
    characterSettings: {},
    playerName: '',
    lifeVision: '',
    openingStory: '',
    isPresetLoaded: false,
    lastSummary: null,
  });
}

describe('WelcomePage', () => {
  let userSpy: UserStoreSpy;
  let gameSpy: GameStoreSpy;

  beforeEach(() => {
    jest.clearAllMocks();
    mockPush.mockClear();
    setupDefaultState();
    userSpy = spyOnStoreMethods(useUserStore, USER_METHODS);
    gameSpy = spyOnStoreMethods(useGameStore, GAME_METHODS);
    userSpy.spies.fetchMe.mockImplementation(() => new Promise(() => {}));
  });

  afterEach(() => {
    userSpy.restore();
    gameSpy.restore();
    jest.restoreAllMocks();
  });

  describe('会员导入故事', () => {
    const job = { job_id: "a".repeat(32), status: "reading", game_id: null, message: "", retryable: false };
    const entry = () => screen.getByRole("button", { name: "导入故事 会员功能" });
    function member(available = true, remaining: number | null = null) {
      useUserStore.setState({ isAuthenticated: true, user: { user_id: 6, display_name: "禾", public_id: "READER01" } });
      userSpy.spies.fetchMe.mockResolvedValue(undefined);
      jest.spyOn(api.storyImports, "access").mockResolvedValue({ available, job: null, remaining });
    }

    it("keeps the ordinary entry, prompts login for guests and never asks for a source", async () => {
      render(<WelcomePage />);
      expect(screen.getByRole("heading", { name: "开始新故事" })).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "新游戏" })).toBeInTheDocument();
      await userEvent.click(entry());
      expect(await screen.findByLabelText("关闭认证面板")).toBeInTheDocument();
      expect(screen.queryByLabelText("章节链接")).toBeNull();
    });

    it("does not expose an input to an account without permission", async () => {
      member(false);
      render(<WelcomePage />);
      await userEvent.click(entry());
      expect(await screen.findByText(/暂未开通/)).toBeInTheDocument();
      expect(screen.getByText(/购买会员不会自动开通/)).toBeInTheDocument();
      expect(screen.queryByLabelText("章节链接")).toBeNull();
      expect(document.querySelector('input[type=file]')).toBeNull();
    });

    it("explains the one new chapter debit and refreshes the balance after redemption", async () => {
      member(true, 0);
      const open = jest.fn();
      window.addEventListener(OPEN_MEMBERSHIP, open, { once: true });
      render(<WelcomePage />);
      await userEvent.click(entry());
      expect(screen.queryByLabelText("章节链接")).toBeNull();
      await userEvent.click(await screen.findByRole("button", { name: "前往会员中心" }));
      expect(open).toHaveBeenCalledTimes(1);
      jest.mocked(api.storyImports.access).mockResolvedValue({ available: true, job: null, remaining: 10 });
      fireEvent(window, new Event(MEMBERSHIP_CHANGED));
      await userEvent.click(entry());
      expect(await screen.findByLabelText("章节链接")).toBeInTheDocument();
      expect(screen.getByText(/还剩 10 章.*续写成功扣 1 章.*原文不扣/)).toBeInTheDocument();
    });

    it("delivers a link without resetting a draft or routing through character creation", async () => {
      member();
      const start = jest.spyOn(api.storyImports, "start").mockResolvedValue(job);
      jest.spyOn(api.storyImports, "status").mockResolvedValue({ ...job, status: "completed", game_id: 42 });
      render(<WelcomePage />);
      const user = userEvent.setup();
      await user.click(entry());
      await user.type(await screen.findByLabelText("章节链接"), "https://books.example/12");
      expect(screen.queryByText(/续写成功扣/)).toBeNull();
      await user.click(screen.getByRole("button", { name: "开始续写" }));
      expect(start).toHaveBeenCalledWith("https://books.example/12", expect.stringMatching(/^[a-f0-9]{32}$/));
      await waitFor(() => expect(mockPush).toHaveBeenCalledWith("/play"), {timeout: 3500});
      expect(gameSpy.spies.loadGameState).toHaveBeenCalledWith(42);
      expect(gameSpy.spies.setGameSession).toHaveBeenCalledWith(42, "session_42");
      expect(gameSpy.spies.resetCreation).not.toHaveBeenCalled();
    });

    it("lets the reader start again when a background job expires", async () => {
      member();
      jest.mocked(api.storyImports.access).mockResolvedValue({available: true, job});
      jest.spyOn(api.storyImports, "status").mockRejectedValue(Object.assign(
        new Error("导入记录不存在或已过期。"), {status: 404},
      ));
      render(<WelcomePage />);
      await userEvent.click(entry());
      expect(await screen.findByText("导入记录不存在或已过期。", {}, {timeout: 3500})).toBeInTheDocument();
      expect(screen.getByLabelText("章节链接")).toBeInTheDocument();
    });

    it("submits PDF bytes and shows source errors without creating a story", async () => {
      member();
      const start = jest.spyOn(api.storyImports, "start").mockResolvedValue({
        ...job, status: "failed", message: "请上传文字版 PDF。",
      });
      render(<WelcomePage />);
      const user = userEvent.setup();
      await user.click(entry());
      await user.click(await screen.findByRole("button", { name: "上传 PDF" }));
      const file = new File(["%PDF-1.7"], "回水渡.pdf", {type: "application/pdf"});
      await user.upload(screen.getByLabelText("选择 PDF 文件"), file);
      await user.click(screen.getByRole("button", { name: "开始续写" }));
      expect(start).toHaveBeenCalledWith(file, expect.any(String));
      expect(await screen.findByText("请上传文字版 PDF。")).toBeInTheDocument();
      expect(mockPush).not.toHaveBeenCalled();
    });
  });

  describe('Page rendering', () => {
    it('renders the lowercase story101 brand and keeps the Chinese name descriptive', () => {
      const { container } = render(<WelcomePage />);

      expect(screen.getByRole('heading', { level: 1, name: 'story101' })).toHaveClass('font-brand');
      expect(screen.getByText('人生草稿本')).toBeInTheDocument();
      expect(screen.queryByText('Story Life')).not.toBeInTheDocument();
      expect(screen.queryByText(/AI驱动/)).not.toBeInTheDocument();
      expect(container.querySelector('[class*="gradient"], [class*="glow"]')).toBeNull();
    });

    it('keeps the main actions in one reading surface with explicit hierarchy and touch sizes', () => {
      const { container } = render(<WelcomePage />);
      const surfaces = container.querySelectorAll('[data-slot="surface"][data-variant="reading"]');
      expect(surfaces).toHaveLength(1);

      const surface = surfaces[0] as HTMLElement;
      const newGame = within(surface).getByRole('button', { name: /新游戏/i });
      const loadGame = within(surface).getByRole('button', { name: /加载存档/i });
      const presets = within(surface).getByRole('button', { name: /角色预设/i });

      expect(newGame).toHaveAttribute('data-variant', 'default');
      expect(loadGame).toHaveAttribute('data-variant', 'quiet');
      expect(presets).toHaveAttribute('data-variant', 'quiet');
      expect(surface.querySelector('button, a')).toBe(newGame);
      for (const action of [newGame, loadGame, presets]) {
        expect(action).toHaveAttribute('data-size', 'touch');
      }
      expect(container.querySelector('[data-slot="card"]')).toBeNull();
    });

    it('gives the unauthenticated portal actions touch-sized controls', () => {
      render(<WelcomePage />);

      expect(screen.getByRole('button', { name: '登录' })).toHaveAttribute('data-size', 'touch');
      expect(screen.getByRole('button', { name: '注册' })).toHaveAttribute('data-size', 'touch');
    });
  });

  it('distinguishes a membership invitation from a login key before signing in', async () => {
    userSpy.spies.fetchMe.mockResolvedValue(undefined);
    window.history.replaceState(null, '', '/?membership=1');
    try {
      render(<WelcomePage />);
      const sheet = await screen.findByRole('dialog', { name: '会员邀请' });
      expect(sheet).toHaveTextContent('兑换码在登录后填写');
      expect(within(sheet).getByRole('button', { name: '没有账户？注册' })).toBeVisible();
      await userEvent.click(within(sheet).getByRole('button', { name: '关闭认证面板' }));
      await userEvent.click(screen.getByRole('button', { name: '登录' }));
      expect(await screen.findByText('使用你的私有密钥登录')).toBeVisible();
    } finally {
      window.history.replaceState(null, '', '/');
    }
  });

  describe('Unauthenticated user interactions', () => {
    it('shows login/register buttons when not authenticated', () => {
      render(<WelcomePage />);
      expect(screen.getByText('登录')).toBeInTheDocument();
      expect(screen.getByText('注册')).toBeInTheDocument();
    });

    it('opens register sheet when clicking "新游戏" while not authenticated', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      const newGameButton = screen.getByRole('button', { name: /新游戏/i });
      expect(newGameButton).toBeInTheDocument();

      await user.click(newGameButton);
      expect(screen.getByRole('dialog', { name: '创建账户' })).toBeInTheDocument();
    });

    it('opens login sheet when clicking "加载存档" while not authenticated', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: /加载存档/i }));

      await waitFor(() => {
        expect(screen.getByText('使用你的私有密钥登录')).toBeInTheDocument();
      });
    });

    it('opens login sheet when clicking "角色预设" while not authenticated', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: /角色预设/i }));

      await waitFor(() => {
        expect(screen.getByText('使用你的私有密钥登录')).toBeInTheDocument();
      });
    });

    it('opens login sheet when clicking "登录" link', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('登录'));

      await waitFor(() => {
        expect(screen.getByPlaceholderText(/私有密钥/i)).toBeInTheDocument();
      });
    });

    it('opens register sheet when clicking "注册" link', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('注册'));

      await waitFor(() => {
        expect(screen.getByPlaceholderText(/你的名字/i)).toBeInTheDocument();
      });
    });
  });

  describe('Registration flow', () => {
    it('uses a real required form field with a visible label and description', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: '注册' }));

      const form = await screen.findByRole('form', { name: '创建账户' });
      const input = within(form).getByRole('textbox', { name: '显示名称' });
      const description = within(form).getByText('将在首页这样称呼你');

      expect(input).toBeRequired();
      expect(input).toHaveAttribute('aria-invalid', 'false');
      expect(input).toHaveAttribute('aria-describedby', expect.stringContaining(description.id));
      expect(within(form).getByRole('button', { name: '创建账户' })).toHaveAttribute('type', 'submit');
    });

    it('describes the Unicode limit without a UTF-16 native maxlength', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: '注册' }));

      const form = await screen.findByRole('form', { name: '创建账户' });
      const input = within(form).getByRole('textbox', { name: '显示名称' });
      const limit = within(form).getByText('还可输入 50 字');
      const describedByTokens = input.getAttribute('aria-describedby')?.split(/\s+/) ?? [];

      expect(input).not.toHaveAttribute('maxlength');
      expect(document.getElementById('display-name-input-length')).toContainElement(limit);
      expect(limit).toHaveClass('text-[var(--text-secondary)]');
      expect(describedByTokens).toContain('display-name-input-description');
      expect(describedByTokens).toContain('display-name-input-length');
      expect(document.querySelectorAll('[aria-live]')).toHaveLength(1);
    });

    it('accepts exactly 50 emoji as 50 Unicode code points', async () => {
      const emojiName = '😀'.repeat(50);
      userSpy.spies.register.mockResolvedValue({
        user_id: 1,
        display_name: emojiName,
        public_id: 'pub-emoji',
      });
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: '注册' }));
      const form = await screen.findByRole('form', { name: '创建账户' });
      const input = within(form).getByRole('textbox', { name: '显示名称' });
      await user.click(input);
      await user.paste(emojiName);

      expect(input).toHaveValue(emojiName);
      expect(within(form).getByText('还可输入 0 字')).toBeInTheDocument();
      await user.click(within(form).getByRole('button', { name: '创建账户' }));

      await waitFor(() => {
        expect(userSpy.spies.register).toHaveBeenCalledTimes(1);
        expect(userSpy.spies.register).toHaveBeenCalledWith(emojiName);
      });
    });

    it('keeps a pasted 51-character Chinese name visible and blocks registration', async () => {
      const overlimitName = '名'.repeat(51);
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: '注册' }));
      const form = await screen.findByRole('form', { name: '创建账户' });
      const input = within(form).getByRole('textbox', { name: '显示名称' });
      await user.click(input);
      await user.paste(overlimitName);

      expect(input).toHaveValue(overlimitName);
      expect(input).toHaveAttribute('aria-invalid', 'true');
      expect(within(form).getByRole('alert')).toHaveTextContent('已超出 1 字');
      expect(within(form).getByRole('button', { name: '创建账户' })).toBeDisabled();

      fireEvent.submit(form);
      expect(userSpy.spies.register).not.toHaveBeenCalled();
    });

    it('keeps a programmatic 51-emoji name visible and blocks registration', async () => {
      const overlimitName = '😀'.repeat(51);
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: '注册' }));
      const form = await screen.findByRole('form', { name: '创建账户' });
      const input = within(form).getByRole('textbox', { name: '显示名称' });
      fireEvent.change(input, { target: { value: overlimitName } });

      expect(input).toHaveValue(overlimitName);
      expect(input).toHaveAttribute('aria-invalid', 'true');
      expect(within(form).getByRole('alert')).toHaveTextContent('已超出 1 字');
      expect(within(form).getByRole('button', { name: '创建账户' })).toBeDisabled();

      fireEvent.submit(form);
      expect(userSpy.spies.register).not.toHaveBeenCalled();
    });

    it('associates a registration failure with the description and static count in one live region', async () => {
      userSpy.spies.register.mockRejectedValue(new Error('显示名称已存在'));
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: '注册' }));
      const form = await screen.findByRole('form', { name: '创建账户' });
      const input = within(form).getByRole('textbox', { name: '显示名称' });
      await user.type(input, 'TestUser');
      await user.click(within(form).getByRole('button', { name: '创建账户' }));

      const alert = await within(form).findByRole('alert');
      const describedByTokens = input.getAttribute('aria-describedby')?.split(/\s+/) ?? [];
      const liveRegions = document.querySelectorAll('[aria-live], [role="alert"], [role="status"]');

      expect(alert).toHaveTextContent('显示名称已存在');
      expect(liveRegions).toHaveLength(1);
      expect(describedByTokens).toEqual(expect.arrayContaining([
        'display-name-input-description',
        'display-name-input-length',
        'display-name-input-server-error',
      ]));
      const count = document.getElementById('display-name-input-length');
      expect(count).toHaveTextContent('还可输入 42 字');
      expect(within(count as HTMLElement).getByText('还可输入 42 字')).toHaveClass(
        'text-[var(--text-secondary)]',
      );

      fireEvent.change(input, { target: { value: '名'.repeat(51) } });
      expect(within(count as HTMLElement).getByText('已超出 1 字')).toHaveClass(
        'text-[var(--danger-foreground)]',
      );
    });

    it('allows user to input display name', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('注册'));
      await waitFor(() => {
        expect(screen.getByPlaceholderText(/你的名字/i)).toBeInTheDocument();
      });

      const input = screen.getByPlaceholderText(/你的名字/i);
      await user.type(input, 'TestUser');

      expect(input).toHaveValue('TestUser');
    });

    it('calls register when clicking register button', async () => {
      userSpy.spies.register.mockResolvedValue({
        user_id: 1,
        display_name: 'TestUser',
        public_id: 'pub-123',
        private_id: 'priv-456',
      });

      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('注册'));
      await waitFor(() => {
        expect(screen.getByPlaceholderText(/你的名字/i)).toBeInTheDocument();
      });

      await user.type(screen.getByPlaceholderText(/你的名字/i), 'TestUser');
      await user.click(screen.getByRole('button', { name: '创建账户' }));

      await waitFor(() => {
        expect(userSpy.spies.register).toHaveBeenCalledWith('TestUser');
      });
    });

    it('shows private ID after successful registration', async () => {
      userSpy.spies.register.mockResolvedValue({
        user_id: 1,
        display_name: 'TestUser',
        public_id: 'pub-123',
        private_id: 'priv-456-789',
      });

      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('注册'));
      await user.type(screen.getByPlaceholderText(/你的名字/i), 'TestUser');
      await user.click(screen.getByRole('button', { name: '创建账户' }));

      await waitFor(() => {
        expect(screen.getByText('账户创建成功！')).toBeInTheDocument();
        expect(screen.getByText('priv-456-789')).toBeInTheDocument();
      });
    });

    it('handles Enter key in register input', async () => {
      userSpy.spies.register.mockResolvedValue({
        user_id: 1,
        display_name: 'TestUser',
        private_id: 'priv-123',
      });

      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('注册'));
      const input = screen.getByPlaceholderText(/你的名字/i);
      await user.type(input, 'TestUser{Enter}');

      await waitFor(() => {
        expect(userSpy.spies.register).toHaveBeenCalled();
      });
    });
  });

  describe('Login flow', () => {
    it('uses a real required form field with a visible label and description', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: '登录' }));

      const form = await screen.findByRole('form', { name: '登录账户' });
      const input = within(form).getByRole('textbox', { name: '私有密钥' });
      const description = within(form).getByText('使用注册时保存的唯一密钥');

      expect(input).toBeRequired();
      expect(input).toHaveAttribute('aria-invalid', 'false');
      expect(input).toHaveAttribute('aria-describedby', expect.stringContaining(description.id));
      expect(within(form).getByRole('button', { name: '登录' })).toHaveAttribute('type', 'submit');
    });

    it('allows user to input private ID', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('登录'));
      const input = screen.getByPlaceholderText(/私有密钥/i);
      await user.type(input, 'test-private-id');

      expect(input).toHaveValue('test-private-id');
    });

    it('calls login when clicking login button', async () => {
      userSpy.spies.login.mockResolvedValue({
        user_id: 1,
        display_name: 'TestUser',
      });

      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('登录'));
      await user.type(screen.getByPlaceholderText(/私有密钥/i), 'test-key');
      await user.click(screen.getByRole('button', { name: '登录' }));

      await waitFor(() => {
        expect(userSpy.spies.login).toHaveBeenCalledWith('test-key');
      });
    });

    it('handles Enter key in login input', async () => {
      userSpy.spies.login.mockResolvedValue({});

      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('登录'));
      const input = screen.getByPlaceholderText(/私有密钥/i);
      await user.type(input, 'test-key{Enter}');

      await waitFor(() => {
        expect(userSpy.spies.login).toHaveBeenCalled();
      });
    });

    it('associates a single alert with the field on login failure', async () => {
      userSpy.spies.login.mockRejectedValue(new Error('Invalid key'));

      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('登录'));
      const input = screen.getByRole('textbox', { name: '私有密钥' });
      await user.type(input, 'bad-key');
      await user.click(screen.getByRole('button', { name: '登录' }));

      const alert = await screen.findByRole('alert');
      expect(screen.getAllByRole('alert')).toHaveLength(1);
      expect(alert).toHaveTextContent('Invalid key');
      expect(input).toHaveAttribute('aria-invalid', 'true');
      const describedByTokens = input.getAttribute('aria-describedby')?.split(/\s+/) ?? [];
      expect(describedByTokens).toContain('private-id-input-description');
      expect(describedByTokens).toContain('private-id-input-server-error');

      const errorElement = document.getElementById('private-id-input-server-error');
      expect(errorElement).not.toBeNull();
      expect(errorElement).toContainElement(alert);
    });

    it('marks the form busy and disables its controls while login is pending', async () => {
      let resolveLogin: (value: { user_id: number; display_name: string }) => void = () => {};
      userSpy.spies.login.mockImplementation(() => new Promise((resolve) => {
        resolveLogin = resolve;
      }));

      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: '登录' }));
      const form = screen.getByRole('form', { name: '登录账户' });
      const input = within(form).getByRole('textbox', { name: '私有密钥' });
      await user.type(input, 'test-key');
      await user.click(within(form).getByRole('button', { name: '登录' }));

      expect(form).toHaveAttribute('aria-busy', 'true');
      expect(input).toBeDisabled();
      expect(within(form).getByRole('button', { name: '登录' })).toBeDisabled();
      expect(userSpy.spies.login).toHaveBeenCalledTimes(1);

      resolveLogin({ user_id: 1, display_name: 'TestUser' });
      await waitFor(() => expect(screen.queryByRole('form', { name: '登录账户' })).not.toBeInTheDocument());
    });
  });

  describe('Authenticated user interactions', () => {
    beforeEach(() => {
      useUserStore.setState({
        isAuthenticated: true,
        user: {
          user_id: 1,
          display_name: 'Test User',
          public_id: 'pub-123',
        },
        token: 'test-token',
      });
    });

    it('shows user greeting when authenticated', () => {
      render(<WelcomePage />);
      expect(screen.getByText(/欢迎回来，Test User/)).toBeInTheDocument();
    });

    it('shows logout button when authenticated', () => {
      render(<WelcomePage />);
      expect(screen.getByText('登出')).toBeInTheDocument();
    });

    it('calls logout when clicking logout button', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('登出'));
      expect(userSpy.spies.logout).toHaveBeenCalled();
    });

    it('navigates to /create when clicking "新游戏"', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      const newGameLink = screen.getByRole('button', { name: /新游戏/i });
      newGameLink.addEventListener('click', (event) => event.preventDefault(), { once: true });
      await user.click(newGameLink);

      expect(gameSpy.spies.resetCreation).toHaveBeenCalled();
      expect(screen.getByRole('button', { name: /新游戏/i })).toHaveAttribute('href', '/create');
      expect(mockPush).not.toHaveBeenCalled();
    });

    it('navigates to /saves when clicking "加载存档"', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: /加载存档/i }));

      expect(mockPush).toHaveBeenCalledWith('/saves');
    });

    it('navigates to /presets when clicking "角色预设"', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByRole('button', { name: /角色预设/i }));

      expect(mockPush).toHaveBeenCalledWith('/presets');
    });
  });

  describe('Session recovery and prefetch', () => {
    it('validates the session once and keeps both authenticated prefetch calls', async () => {
      useUserStore.setState({
        isAuthenticated: true,
        user: {
          user_id: 1,
          display_name: 'Test User',
          public_id: 'pub-123',
        },
      });
      userSpy.spies.fetchMe.mockResolvedValue(undefined);

      render(<WelcomePage />);

      await waitFor(() => expect(userSpy.spies.fetchMe).toHaveBeenCalledTimes(1));
      await waitFor(() => {
        expect(gameSpy.spies.fetchSavedGames).toHaveBeenCalledTimes(1);
        expect(gameSpy.spies.fetchPresets).toHaveBeenCalledTimes(1);
      });
    });
  });

  describe('Continue game feature', () => {
    beforeEach(() => {
      useUserStore.setState({
        isAuthenticated: true,
        user: {
          user_id: 1,
          display_name: 'Test User',
          public_id: 'pub-123',
        },
        token: 'test-token',
      });
    });

    const savedStory = { game_id: 7, player_name: '陈澄', has_progress: true };

    it('continues the most recently updated playable story on a fresh device', async () => {
      userSpy.spies.fetchMe.mockResolvedValue(undefined);
      gameSpy.spies.fetchSavedGames.mockResolvedValue([
        { game_id: 8, player_name: '未开局', has_progress: false },
        savedStory,
        { game_id: 2, player_name: '旧故事', has_progress: true },
      ]);
      const user = userEvent.setup();
      render(<WelcomePage />);

      const resume = await screen.findByRole('button', { name: /继续游戏.*陈澄/ });
      expect(resume).toHaveAttribute('data-variant', 'default');
      expect(gameSpy.spies.loadGameState).not.toHaveBeenCalled();
      await user.click(resume);
      expect(gameSpy.spies.loadGameState).toHaveBeenCalledWith(7);
      expect(gameSpy.spies.setGameSession).toHaveBeenCalledWith(7, 'session_7');
      expect(mockPush).toHaveBeenCalledWith('/play');
    });

    it('does not offer a cached ID or draft on a different account', async () => {
      useGameStore.setState({ gameId: 7, savedGames: [savedStory] });
      userSpy.spies.fetchMe.mockResolvedValue(undefined);
      gameSpy.spies.fetchSavedGames.mockResolvedValue([
        { game_id: 8, player_name: '未开局', has_progress: false },
      ]);
      render(<WelcomePage />);
      expect(screen.queryByRole('button', { name: /继续游戏/ })).not.toBeInTheDocument();
      await waitFor(() => expect(gameSpy.spies.fetchSavedGames).toHaveBeenCalled());
      expect(screen.queryByRole('button', { name: /继续游戏/ })).not.toBeInTheDocument();
    });

    it('navigates directly for the current verified live session', async () => {
      useGameStore.setState({ gameId: 7, sessionId: 'session_7', playerState: { player_name: '陈澄' } });
      userSpy.spies.fetchMe.mockResolvedValue(undefined);
      gameSpy.spies.fetchSavedGames.mockResolvedValue([savedStory]);
      const user = userEvent.setup();
      render(<WelcomePage />);
      await user.click(await screen.findByRole('button', { name: /继续游戏/ }));
      expect(gameSpy.spies.loadGameState).not.toHaveBeenCalled();
      expect(mockPush).toHaveBeenCalledWith('/play');
    });

    it('stays on the home page with an actionable notice when the save fails to open', async () => {
      userSpy.spies.fetchMe.mockResolvedValue(undefined);
      gameSpy.spies.fetchSavedGames.mockResolvedValue([savedStory]);
      gameSpy.spies.loadGameState.mockRejectedValueOnce(new Error('network error'));
      const user = userEvent.setup();
      render(<WelcomePage />);
      await user.click(await screen.findByRole('button', { name: /继续游戏/ }));
      expect(await screen.findByRole('alert')).toHaveTextContent('加载存档');
      expect(gameSpy.spies.setGameSession).not.toHaveBeenCalled();
      expect(mockPush).not.toHaveBeenCalled();
      await user.click(screen.getByRole('button', { name: /继续游戏/ }));
      expect(mockPush).toHaveBeenCalledWith('/play');
    });
  });

  describe('Auth mode switching', () => {
    it('switches from login to register mode', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('登录'));
      await waitFor(() => {
        expect(screen.getByPlaceholderText(/私有密钥/i)).toBeInTheDocument();
      });

      await user.click(screen.getByText('没有账户？注册'));

      await waitFor(() => {
        expect(screen.getByPlaceholderText(/你的名字/i)).toBeInTheDocument();
      });
    });

    it('switches from register to login mode', async () => {
      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('注册'));
      await waitFor(() => {
        expect(screen.getByPlaceholderText(/你的名字/i)).toBeInTheDocument();
      });

      await user.click(screen.getByText('已有账户？登录'));

      await waitFor(() => {
        expect(screen.getByPlaceholderText(/私有密钥/i)).toBeInTheDocument();
      });
    });
  });

  describe('Copy private ID feature', () => {
    it('announces the one-time warning and copy success in one status region', async () => {
      const copySpy = jest.spyOn(utils, 'copyToClipboard').mockResolvedValue(true);
      userSpy.spies.register.mockResolvedValue({
        user_id: 1,
        display_name: 'TestUser',
        private_id: 'priv-copy-test-123',
      });

      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('注册'));
      await user.type(screen.getByPlaceholderText(/你的名字/i), 'TestUser');
      await user.click(screen.getByRole('button', { name: '创建账户' }));

      await waitFor(() => {
        expect(screen.getByText('priv-copy-test-123')).toBeInTheDocument();
      });

      const warning = screen.getByRole('status');
      expect(screen.getAllByRole('status')).toHaveLength(1);
      expect(warning).toHaveTextContent('此密钥仅显示一次，丢失后无法找回');

      const copyButton = screen.getByRole('button', { name: '复制私有密钥' });
      expect(copyButton).toHaveAttribute('data-size', 'icon-touch');
      await user.click(copyButton);

      await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent('私有密钥已复制'));
      expect(screen.getAllByRole('status')).toHaveLength(1);
      expect(copySpy).toHaveBeenCalledTimes(1);
      expect(copySpy).toHaveBeenCalledWith('priv-copy-test-123');
      copySpy.mockRestore();
    });
  });

  describe('Dismiss private ID sheet', () => {
    it('closes private ID sheet when clicking confirm button', async () => {
      userSpy.spies.register.mockResolvedValue({
        user_id: 1,
        display_name: 'TestUser',
        private_id: 'priv-123',
      });

      const user = userEvent.setup();
      render(<WelcomePage />);

      await user.click(screen.getByText('注册'));
      await user.type(screen.getByPlaceholderText(/你的名字/i), 'TestUser');
      await user.click(screen.getByRole('button', { name: '创建账户' }));

      await waitFor(() => {
        expect(screen.getByText('我已保存密钥，开始体验')).toBeInTheDocument();
      });

      await user.click(screen.getByText('我已保存密钥，开始体验'));

      await waitFor(() => {
        expect(screen.queryByText('priv-123')).not.toBeInTheDocument();
      });
    });
  });
});
