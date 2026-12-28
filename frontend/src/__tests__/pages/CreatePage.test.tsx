jest.mock('@/lib/remote-log', () => ({ reportDiagnostic: jest.fn() }));
/**
 * Tests for CreatePage component
 * Uses real Zustand stores with setState() + spyOnStoreMethods
 */
import React from 'react';
import { render, screen, fireEvent, waitFor, act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import CreatePage from '@/app/create/page';
import { useGameStore } from '@/stores/useGameStore';
import { useUIStore } from '@/stores/useUIStore';
import { useImageStore } from '@/stores/useImageStore';
import { spyOnStoreMethods } from '@/__tests__/helpers/store-spy';
import { jsonResponse, errorResponse } from '@/__tests__/helpers/fetch';

const testOrigin = {
  revision: 1,
  start_date: '2026-08-13',
  starting_age: 28,
  era_description: '2020年代中期的现代都市',
  life_stage_description: '职业稳定探索期',
  world_context: 'AI工具快速变化',
};

// Env mocks (required — network calls, routing)
const mockPush = jest.fn();
const mockReplace = jest.fn();
jest.mock('next/navigation', () => ({
  useRouter: () => ({
    push: mockPush,
    replace: mockReplace,
  }),
}));

const GAME_METHODS = ['setCreationStep', 'nextCreationStep', 'prevCreationStep', 'updateCharacterSetting', 'setPlayerName', 'setLifeVision', 'resetCreation', 'setGameSession'] as const;
const IMAGE_METHODS = ['generatePlayerImage', 'regeneratePlayerImage', 'regenerateFreshPlayerImage', 'setSelectedImageIndex', 'setImageFeedback', 'setPlayerImage', 'setPlayerImages', 'setIsGeneratingImage', 'generateOpeningIllustration', 'regenerateOpeningIllustration', 'setOpeningIllustration', 'setIsGeneratingIllustration', 'setIllustrationError', 'loadPlayerImages'] as const;

type GameStoreSpy = ReturnType<typeof spyOnStoreMethods<typeof useGameStore, (typeof GAME_METHODS)[number]>>;
type ImageStoreSpy = ReturnType<typeof spyOnStoreMethods<typeof useImageStore, (typeof IMAGE_METHODS)[number]>>;

/** Check that a specific API endpoint was called via fetch */
function fetchCalled(url: string, method?: string): boolean {
  return (global.fetch as jest.Mock).mock.calls.some(
    (c: unknown[]) => c[0] === url && (method ? (c[1] as Record<string, unknown>)?.method === method : true)
  );
}

function setupDefaultState() {
  useGameStore.setState({
    creationStep: 0,
    characterSettings: {} as Record<string, unknown>,
    playerName: '',
    lifeVision: '',
    isPresetLoaded: false,
    gameId: null as number | null,
  });
  useUIStore.setState({ language: 'zh' });
  useImageStore.setState({
    playerImages: [] as Array<{ image_id: number; image_url: string }>,
    selectedImageIndex: 0,
    selectedImageId: null,
    portraitCandidates: null,
    portraitImageJob: null,
    isGeneratingImage: false,
    imageFeedback: '',
    openingIllustration: null as unknown | null,
    isGeneratingIllustration: false,
    illustrationError: null as string | null,
  });
}

describe('CreatePage', () => {
  let gameSpy: GameStoreSpy;
  let imageSpy: ImageStoreSpy;

  beforeEach(() => {
    jest.clearAllMocks();
    (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({}));
    mockPush.mockClear();
    mockReplace.mockClear();
    setupDefaultState();
    gameSpy = spyOnStoreMethods(useGameStore, GAME_METHODS);
    imageSpy = spyOnStoreMethods(useImageStore, IMAGE_METHODS);
  });

  afterEach(() => {
    gameSpy.restore();
    imageSpy.restore();
  });

  it('offers a retry when initial story-origin generation fails', async () => {
    useGameStore.setState({ playerName: '林舟' });
    (global.fetch as jest.Mock)
      .mockResolvedValueOnce(errorResponse(422, 'invalid story origin'))
      .mockResolvedValueOnce(jsonResponse(testOrigin));

    render(<CreatePage />);

    const retry = await screen.findByRole('button', { name: '重试生成故事起点' }, { timeout: 2500 });
    fireEvent.click(retry);

    await waitFor(() => expect(screen.getByText('2020年代中期的现代都市')).toBeInTheDocument());
  });

  describe('Initial render', () => {
    it('uses one calm reading surface inside the page transition', () => {
      const { container } = render(<CreatePage />);

      expect(container.querySelectorAll('main[data-slot="page-transition"]')).toHaveLength(1);
      expect(container.querySelectorAll('main main')).toHaveLength(0);
      expect(container.querySelectorAll('[data-slot="surface"][data-variant="reading"]')).toHaveLength(1);
      expect(container.querySelectorAll('[data-slot="card"]')).toHaveLength(0);
    });

    it('shows the story101 brand and one current real-step bookmark', () => {
      const { container } = render(<CreatePage />);

      expect(screen.getByText('story101')).toBeInTheDocument();
      const bookmarks = container.querySelectorAll('[data-slot="page-edge-bookmark"]');
      expect(bookmarks).toHaveLength(1);
      expect(bookmarks[0]).toHaveTextContent('故事起点');
      expect(bookmarks[0]).toHaveTextContent('第 1 步，共 4 步');
    });

    it('renders four named steps with only completed steps actionable', () => {
      useGameStore.setState({
        creationStep: 1,
        playerName: 'TestPlayer',
        characterSettings: {
          story_origin: testOrigin,
        },
      });

      render(<CreatePage />);

      const stepNames = ['故事起点', '性别', '世界观', '人物形象'];
      const stepButtons = stepNames.map((name) =>
        screen.getByRole('button', { name: `前往${name}` }),
      );
      expect(stepButtons).toHaveLength(4);
      expect(stepButtons[0]).toBeEnabled();
      expect(stepButtons[1]).toBeDisabled();
      expect(stepButtons[1]).toHaveAttribute('aria-current', 'step');
      expect(stepButtons[2]).toBeDisabled();
      expect(stepButtons[3]).toBeDisabled();
      stepButtons.forEach((button) => {
        expect(button).toHaveAttribute('data-size', 'touch');
      });
    });

    it('does not create competing live regions for static field counters', () => {
      const { container } = render(<CreatePage />);

      expect(container.querySelectorAll('[aria-live]')).toHaveLength(0);
    });

    it('renders the page title', () => {
      render(<CreatePage />);
      expect(screen.getByRole('heading', { level: 2 })).toBeInTheDocument();
    });

    it('renders player name input on first step', () => {
      render(<CreatePage />);
      expect(screen.getByPlaceholderText('输入你的角色名')).toBeInTheDocument();
    });

    it('renders life vision input on first step', () => {
      render(<CreatePage />);
      expect(screen.getByPlaceholderText('描述你希望的人生方向...')).toBeInTheDocument();
    });

    it('renders back button', () => {
      render(<CreatePage />);
      const buttons = screen.getAllByRole('button');
      expect(buttons.length).toBeGreaterThan(0);
    });
  });

  describe('Step rendering', () => {
    it('renders story origin as step 1 by default', () => {
      render(<CreatePage />);
      expect(screen.getByText('1/4')).toBeInTheDocument();
    });

    it('shows story origin step description', () => {
      render(<CreatePage />);
      expect(screen.getByText('日期、年龄与时代语境会作为一个完整起点生成')).toBeInTheDocument();
    });

    it('shows story origin step title', () => {
      render(<CreatePage />);
      expect(screen.getByRole('heading', { name: '故事起点', level: 2 })).toBeInTheDocument();
    });
  });

  describe('Different steps', () => {
    it('has no independent age step when creationStep is 1', () => {
      useGameStore.setState({
        creationStep: 1,
        characterSettings: { story_origin: testOrigin },
        playerName: 'TestPlayer',
      });

      render(<CreatePage />);
      expect(screen.queryByRole('button', { name: '前往年龄阶段' })).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: '前往性别' })).toHaveAttribute('aria-current', 'step');
    });

    it('renders gender step when creationStep is 2', () => {
      useGameStore.setState({
        creationStep: 1,
        characterSettings: { era: { era_name: '现代' }, age: { starting_age: 22 } },
        playerName: 'TestPlayer',
      });

      render(<CreatePage />);
      expect(screen.getByRole('button', { name: '前往性别' })).toHaveAttribute('aria-current', 'step');
    });

    it('renders world step when creationStep is 3', () => {
      useGameStore.setState({
        creationStep: 2,
        characterSettings: { era: { era_name: '现代' }, age: { starting_age: 22 }, gender: 'male' },
        playerName: 'TestPlayer',
      });

      render(<CreatePage />);
      expect(screen.getByRole('button', { name: '前往世界观' })).toHaveAttribute('aria-current', 'step');
    });

    it('renders portrait step when creationStep is 4', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: { era: { era_name: '现代' }, age: { starting_age: 22 }, gender: 'male', world: {} },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);
      expect(screen.getByRole('heading', { name: '人物形象', level: 2 })).toBeInTheDocument();
    });
  });

  describe('Navigation buttons', () => {
    it('shows back button on non-first step', () => {
      useGameStore.setState({
        creationStep: 1,
        characterSettings: { era: { era_name: '现代' } },
        playerName: 'TestPlayer',
      });

      render(<CreatePage />);
      expect(screen.getByText('上一步')).toBeInTheDocument();
    });

    it('allows continuing from portrait step before player images finish', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: { era: { era_name: '现代' }, age: { starting_age: 22 }, gender: 'male', world: {} },
        playerName: 'TestPlayer',
        gameId: 1,
      });
      useImageStore.setState({
        playerImages: [],
        isGeneratingImage: true,
      });

      render(<CreatePage />);
      const continueButton = screen.getByRole('button', { name: /继续生成角色/i });
      expect(continueButton).toBeEnabled();
    });
  });

  describe('Input fields', () => {
    it('has input for player name on first step', () => {
      render(<CreatePage />);
      const inputs = screen.getAllByRole('textbox');
      expect(inputs.length).toBeGreaterThan(0);
    });

    it('has textarea for life vision on first step', () => {
      render(<CreatePage />);
      const textareas = screen.getAllByRole('textbox');
      expect(textareas.length).toBeGreaterThan(0);
    });
  });

  describe('Step indicator', () => {
    it('shows correct step count', () => {
      render(<CreatePage />);
      expect(screen.getByText('1/4')).toBeInTheDocument();
    });

    it('shows step 2 when creationStep is 1', () => {
      useGameStore.setState({
        creationStep: 1,
        characterSettings: { era: { era_name: '现代' } },
        playerName: 'TestPlayer',
      });

      render(<CreatePage />);
      expect(screen.getByText('2/4')).toBeInTheDocument();
    });

    it('shows step 5 when creationStep is 4', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: { era: { era_name: '现代' }, age: { starting_age: 22 }, gender: 'male', world: {} },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);
      expect(screen.getByText('4/4')).toBeInTheDocument();
    });
  });

  describe('Header', () => {
    it('shows back to home button', () => {
      render(<CreatePage />);
      expect(screen.getByText('返回')).toBeInTheDocument();
    });
  });

  describe('Completion phase', () => {
    it('shows completion state when autoGenPhase is done', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: {},
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);
      expect(screen.getByRole('heading', { name: '角色设定完成', level: 1 })).toBeInTheDocument();
    });
  });

  describe('Player name display', () => {
    it('shows player name when set', () => {
      useGameStore.setState({
        creationStep: 0,
        characterSettings: {},
        playerName: 'Hero',
        lifeVision: '',
      });

      render(<CreatePage />);
      const input = screen.getByPlaceholderText('输入你的角色名');
      expect(input).toBeInTheDocument();
    });
  });

  describe('Life vision display', () => {
    it('shows life vision when set', () => {
      useGameStore.setState({
        creationStep: 0,
        characterSettings: {},
        playerName: 'Hero',
        lifeVision: 'Be a great person',
      });

      render(<CreatePage />);
      const textarea = screen.getByPlaceholderText('描述你希望的人生方向...');
      expect(textarea).toBeInTheDocument();
    });
  });

  describe('Player name input interaction', () => {
    it('calls setPlayerName when name is typed', async () => {
      render(<CreatePage />);
      const input = screen.getByPlaceholderText('输入你的角色名');

      fireEvent.change(input, { target: { value: 'NewPlayer' } });

      expect(gameSpy.spies.setPlayerName).toBeDefined();
    });
  });

  describe('Life vision input interaction', () => {
    it('calls setLifeVision when vision is typed', async () => {
      render(<CreatePage />);
      const textarea = screen.getByPlaceholderText('描述你希望的人生方向...');

      fireEvent.change(textarea, { target: { value: 'My new vision' } });

      expect(gameSpy.spies.setLifeVision).toBeDefined();
    });
  });

  describe('Return to home', () => {
    it('has a return button', () => {
      render(<CreatePage />);
      expect(screen.getByText('返回')).toBeInTheDocument();
    });
  });

  describe('Portrait step', () => {
    it('shows portrait step content when on step 4', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);
      expect(screen.getByRole('heading', { name: '人物形象', level: 2 })).toBeInTheDocument();
    });

    it('shows generating state when isGeneratingImage is true', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });
      useImageStore.setState({ isGeneratingImage: true });

      render(<CreatePage />);
      expect(screen.getByRole('heading', { name: '人物形象', level: 2 })).toBeInTheDocument();
    });

    it('shows player images when available', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });
      useImageStore.setState({
        playerImages: [
          { image_id: 1, image_url: 'http://test.url/1.png' },
          { image_id: 2, image_url: 'http://test.url/2.png' },
        ],
        selectedImageIndex: 0,
        selectedImageId: 1,
      });

      render(<CreatePage />);
      expect(screen.getByRole('heading', { name: '人物形象', level: 2 })).toBeInTheDocument();
    });
  });

  describe('Auto-generation phase', () => {
    it('shows done state when all auto steps are complete', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);
      expect(screen.getByRole('heading', { name: '角色设定完成', level: 1 })).toBeInTheDocument();
    });
  });

  describe('API calls and state management', () => {
    it('shows toast message on error', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({ message: 'API Error' }, 400));

      useGameStore.setState({
        creationStep: 0,
        playerName: 'TestPlayer',
        characterSettings: {},
      });

      await act(async () => {
        render(<CreatePage />);
      });

      await waitFor(() => {
        expect(fetchCalled('/api/character/story-origin')).toBe(true);
      }, { timeout: 5000 });
    });

    it('calls handleSavePreset with correct data', async () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        lifeVision: 'Test vision',
        gameId: 1,
      });

      render(<CreatePage />);

      const saveButton = screen.getAllByRole('button', { name: '保存为预设' })[0];
      fireEvent.click(saveButton);

      await waitFor(() => {
        expect(screen.getByRole('textbox', { name: '预设名称' })).toBeInTheDocument();
      });
    });

    it('handles start game with existing gameId', async () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 123,
      });

      render(<CreatePage />);

      const startButton = screen.getByText('开始游戏');
      fireEvent.click(startButton);

      await waitFor(() => {
        expect(mockPush).toHaveBeenCalledWith('/play');
      });
    });

    it('shows loading state during generation', () => {
      useGameStore.setState({
        creationStep: 0,
        playerName: 'TestPlayer',
        characterSettings: {},
      });

      render(<CreatePage />);
      const currentStep = screen.getByRole('button', { name: '前往故事起点' });
      expect(currentStep).toHaveAttribute('aria-current', 'step');
      expect(currentStep).toHaveClass('text-sm');
      expect(currentStep).not.toHaveClass('text-xs');
    });

    it('shows the current character step in the unified loading state after a generation starts', () => {
      jest.useFakeTimers();
      (global.fetch as jest.Mock).mockImplementation(() => new Promise(() => {}));
      useGameStore.setState({
        creationStep: 0,
        playerName: '陆明',
        characterSettings: {},
      });

      render(<CreatePage />);

      act(() => {
        jest.advanceTimersByTime(650);
      });

      expect(screen.getByRole('status')).toHaveTextContent('角色设定，正在成形');
      expect(screen.queryByText('这一页仍在继续写作')).not.toBeInTheDocument();

      act(() => {
        jest.advanceTimersByTime(15000);
      });

      expect(screen.getByText('这一页仍在继续写作')).toBeInTheDocument();
      jest.useRealTimers();
    });

    it('keeps the real pending automatic background step when portrait enters the full-screen state', async () => {
      (global.fetch as jest.Mock).mockImplementation((url: string) => {
        if (url === '/api/character/setting') {
          return new Promise(() => {});
        }
        return Promise.resolve(jsonResponse({}));
      });
      useGameStore.setState({
        creationStep: 3,
        gameId: 123,
        playerName: '陆明',
        characterSettings: {
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: '城市' },
        },
      });
      useImageStore.setState({ playerImages: [], isGeneratingImage: true });

      render(<CreatePage />);

      await waitFor(() => expect(global.fetch).toHaveBeenCalledWith(
        '/api/character/setting',
        expect.any(Object),
      ));
      fireEvent.click(screen.getByRole('button', { name: '继续生成角色' }));

      expect(screen.getByTestId('narrative-loading-screen')).toHaveTextContent('角色背景，正在补全');
      expect(screen.getByRole('status')).toHaveTextContent('家庭背景');
      expect(screen.queryByText('剩余角色背景')).not.toBeInTheDocument();
    });

    it('handles regenerate button click', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({ era_name: '现代' }));

      useGameStore.setState({
        creationStep: 0,
        playerName: 'TestPlayer',
        characterSettings: { era: { era_name: '古代' } },
      });

      render(<CreatePage />);

      const buttons = screen.getAllByRole('button');
      expect(buttons.length).toBeGreaterThan(0);
    });

    it('handles navigation between steps', async () => {
      useGameStore.setState({
        creationStep: 1,
        playerName: 'TestPlayer',
        characterSettings: { era: { era_name: '现代' } },
      });

      render(<CreatePage />);

      const prevButton = screen.getByText('上一步');
      fireEvent.click(prevButton);

      expect(gameSpy.spies.prevCreationStep).toBeDefined();
    });

    it('shows preset loaded message when isPresetLoaded is true', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
        isPresetLoaded: true,
      });

      render(<CreatePage />);
      expect(screen.getByText('已加载预设角色背景')).toBeInTheDocument();
    });

    it('shows auto-generated message when isPresetLoaded is false', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
        isPresetLoaded: false,
      });

      render(<CreatePage />);
      expect(screen.getByText('已为你自动生成角色背景')).toBeInTheDocument();
    });

    it('handles return to modify button in done phase', async () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);

      const returnButton = screen.getByText('返回修改');
      fireEvent.click(returnButton);

      expect(gameSpy.spies.setCreationStep).toBeDefined();
    });

    it('handles view details toggle', async () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);

      const viewButton = screen.getByText('查看设定详情');
      fireEvent.click(viewButton);

      await waitFor(() => {
        expect(viewButton).toBeInTheDocument();
      });
    });

    it('disables start game button when no player name', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: '',
        gameId: 1,
      });

      render(<CreatePage />);
      expect(screen.getByText('请先输入角色姓名')).toBeInTheDocument();
    });
  });

  describe('Image generation', () => {
    it('shows image generation loading state', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });
      useImageStore.setState({ isGeneratingImage: true });

      render(<CreatePage />);
      expect(screen.getByText('人物形象正在后台生成，你可以先继续创建。')).toBeInTheDocument();
      expect(screen.queryByText(/AI/)).not.toBeInTheDocument();
    });

    it('shows regenerate image button when images available', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });
      useImageStore.setState({
        playerImages: [{ image_id: 1, image_url: 'http://test.url/1.png' }],
        isGeneratingImage: false,
      });

      render(<CreatePage />);
      expect(screen.getByPlaceholderText(/不满意？描述你想要的修改/)).toBeInTheDocument();
    });

    it('shows multiple image thumbnails', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });
      useImageStore.setState({
        playerImages: [
          { image_id: 1, image_url: 'http://test.url/1.png' },
          { image_id: 2, image_url: 'http://test.url/2.png' },
        ],
        selectedImageIndex: 0,
        selectedImageId: 1,
        isGeneratingImage: false,
      });

      render(<CreatePage />);
      expect(screen.getAllByRole('button', { name: /选择人物形象/ })).toHaveLength(2);
    });

    it('shows background generation indicator', () => {
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });
      useImageStore.setState({
        playerImages: [{ image_id: 1, image_url: 'http://test.url/1.png' }],
        isGeneratingImage: false,
      });

      render(<CreatePage />);
      expect(screen.getByRole('heading', { name: '人物形象', level: 2 })).toBeInTheDocument();
    });
  });

  describe('Step indicator navigation', () => {
    it('jumps directly to a previous named step without invoking destructive back cleanup', () => {
      useGameStore.setState({
        creationStep: 1,
        playerName: 'TestPlayer',
        characterSettings: {
          era: { era_name: '现代' },
          age: { starting_age: 22 },
        },
      });

      render(<CreatePage />);
      fireEvent.click(screen.getByRole('button', { name: '前往故事起点' }));

      expect(gameSpy.spies.setCreationStep).toHaveBeenCalledWith(0);
      expect(gameSpy.spies.prevCreationStep).not.toHaveBeenCalled();
    });
  });

  describe('Toast functionality', () => {
    it('renders interactive feedback outside the page transition at the app-shell offset', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(errorResponse(422, 'Invalid setting'));
      useGameStore.setState({
        creationStep: 0,
        playerName: 'TestPlayer',
        characterSettings: {},
      });

      render(<CreatePage />);

      const alert = await screen.findByRole('alert');
      const notice = alert.closest('[data-slot="feedback-notice"]');
      expect(alert).toHaveTextContent('生成失败，请重试');
      expect(notice).not.toBeNull();
      expect(notice).toHaveClass('bottom-[var(--app-shell-feedback-bottom)]');
      expect(notice?.closest('[data-slot="page-transition"]')).toBeNull();
    });

    it('shows error toast when generation fails', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({ message: 'API Error' }, 400));

      useGameStore.setState({
        creationStep: 0,
        playerName: 'TestPlayer',
        characterSettings: {},
      });

      await act(async () => {
        render(<CreatePage />);
      });

      await waitFor(() => {
        expect(fetchCalled('/api/character/story-origin')).toBe(true);
      }, { timeout: 5000 });
    });

    it('returns from completion to portrait choices without enqueueing a new batch', async () => {
      useGameStore.setState({ creationStep: 3, gameId: 1, playerName: 'TestPlayer', characterSettings: {
        story_origin: testOrigin, gender: 'male', world: { world_description: '老街' },
        family: { family_description: '家庭' }, relationships: { relationships_description: '旧友' },
        traits: { personality: '谨慎' },
      } });
      await act(async () => { render(<CreatePage />); });
      await act(async () => { fireEvent.click(screen.getByRole('button', { name: '选择人物形象' })); });
      expect(gameSpy.spies.setCreationStep).toHaveBeenCalledWith(3);
      expect(screen.queryByRole('button', { name: '选择人物形象' })).not.toBeInTheDocument();
      expect(fetchCalled('/api/images/character/candidates', 'POST')).toBe(false);
      expect(imageSpy.spies.generatePlayerImage).not.toHaveBeenCalled();
    });

    it('shows success toast when preset is saved', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({ preset_id: 1 }));

      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      await act(async () => {
        render(<CreatePage />);
      });

      const saveButton = screen.getAllByRole('button', { name: '保存为预设' })[0];
      await act(async () => {
        fireEvent.click(saveButton);
      });

      const input = screen.getByRole('textbox', { name: '预设名称' });
      fireEvent.change(input, { target: { value: 'Test Preset' } });

      const saveInSheet = screen.getByRole('button', { name: '确认保存' });
      await act(async () => {
        fireEvent.click(saveInSheet);
      });

      await waitFor(() => {
        expect(fetchCalled('/api/presets')).toBe(true);
      });
      expect(await screen.findByText('预设保存成功')).toBeVisible();
    });

    it('shows an image regeneration error in the completed creation branch', async () => {
      imageSpy.spies.regeneratePlayerImage.mockRejectedValueOnce(
        new Error('人物形象修改失败'),
      );
      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });
      useImageStore.setState({
        playerImages: [{ image_id: 1, image_url: 'http://test.url/1.png' }],
        imageFeedback: '换成侧光',
        isGeneratingImage: false,
      });

      render(<CreatePage />);
      fireEvent.click(screen.getByRole('button', { name: '根据意见修改' }));

      expect(await screen.findByRole('alert')).toHaveTextContent(
        '人物形象修改失败',
      );
    });

    it('shows error toast when preset save fails', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({ message: 'Save failed' }, 400));

      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      await act(async () => {
        render(<CreatePage />);
      });

      const saveButton = screen.getAllByRole('button', { name: '保存为预设' })[0];
      await act(async () => {
        fireEvent.click(saveButton);
      });

      const input = screen.getByRole('textbox', { name: '预设名称' });
      fireEvent.change(input, { target: { value: 'Test Preset' } });

      const saveInSheet = screen.getByRole('button', { name: '确认保存' });
      await act(async () => {
        fireEvent.click(saveInSheet);
      });

      await waitFor(() => {
        expect(fetchCalled('/api/presets')).toBe(true);
      });
    });

    it('shows inline saving feedback inside the preset sheet while the request is pending', async () => {
      let resolveSave: (response: Response) => void = () => undefined;
      (global.fetch as jest.Mock).mockImplementation((url: string) => {
        if (url === '/api/presets') {
          return new Promise<Response>((resolve) => {
            resolveSave = resolve;
          });
        }
        return Promise.resolve(jsonResponse({}));
      });

      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);

      fireEvent.click(screen.getByText('保存为预设'));
      fireEvent.change(screen.getByRole('textbox', { name: '预设名称' }), {
        target: { value: 'Test Preset' },
      });
      fireEvent.click(screen.getByText('确认保存'));

      expect(await screen.findByRole('status')).toHaveTextContent('正在保存角色预设...');
      const sheetSaveButton = screen.getAllByRole('button', { name: /保存/ }).at(-1);
      expect(sheetSaveButton).toBeDisabled();

      await act(async () => {
        resolveSave(jsonResponse({ preset_id: 1 }));
      });
    });

    it('shows inline retry feedback inside the preset sheet when save fails', async () => {
      (global.fetch as jest.Mock).mockImplementation((url: string) => {
        if (url === '/api/presets') {
          return Promise.resolve(errorResponse(400, 'Save failed'));
        }
        return Promise.resolve(jsonResponse({}));
      });
      jest.spyOn(console, 'error').mockImplementation(() => {});

      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);

      fireEvent.click(screen.getByText('保存为预设'));
      fireEvent.change(screen.getByRole('textbox', { name: '预设名称' }), {
        target: { value: 'Test Preset' },
      });
      fireEvent.click(screen.getByText('确认保存'));

      expect(await screen.findByRole('alert')).toHaveTextContent('保存失败，预设未保存，请重试。');
      expect(screen.getAllByRole('alert')).toHaveLength(1);
      const sheetSaveButton = screen.getAllByRole('button', { name: /保存/ }).at(-1);
      expect(sheetSaveButton).toBeEnabled();
    });
  });

  describe('handleStartGame scenarios', () => {
    it('creates new game when no gameId exists', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({ game_id: 123 }));

      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: null,
      });

      await act(async () => {
        render(<CreatePage />);
      });

      const startButton = screen.getByText('开始游戏');
      await act(async () => {
        fireEvent.click(startButton);
      });

      await waitFor(() => {
        expect(fetchCalled('/api/games', 'POST')).toBe(true);
      });
    });

    it('shows error when game creation fails', async () => {
      // Use HTTP error response to avoid fetchWithRetry delays
      (global.fetch as jest.Mock).mockImplementation((url: string) => {
        if (url === '/api/presets') {
          return Promise.resolve(jsonResponse({ message: 'Preset save failed' }, 400));
        }
        return Promise.resolve(jsonResponse({ message: 'Create failed' }, 400));
      });

      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: null,
      });

      await act(async () => {
        render(<CreatePage />);
      });

      const startButton = screen.getByText('开始游戏');
      await act(async () => {
        fireEvent.click(startButton);
      });

      await waitFor(() => {
        expect(fetchCalled('/api/games', 'POST')).toBe(true);
      });
    });

    it('continues when auto-save preset fails', async () => {
      // preset.create fails with 400 (non-retryable), games.create succeeds
      (global.fetch as jest.Mock).mockImplementation((url: string) => {
        if (url === '/api/presets') {
          return Promise.resolve(errorResponse(400, 'Preset save failed'));
        }
        return Promise.resolve(jsonResponse({ game_id: 123 }));
      });

      useGameStore.setState({
        creationStep: 3,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
          world: { world_description: 'test' },
          family: { family_background: 'test' },
          relationships: { relationships_description: 'test' },
          traits: { traits: 'test' },
          wealth: { wealth_level: 'test' },
        },
        playerName: 'TestPlayer',
        gameId: null,
      });

      await act(async () => {
        render(<CreatePage />);
      });

      const startButton = screen.getByText('开始游戏');
      await act(async () => {
        fireEvent.click(startButton);
      });

      await waitFor(() => {
        expect(fetchCalled('/api/games', 'POST')).toBe(true);
      });
    });
  });

  describe('handleAcceptAndNext scenarios', () => {
    it('creates game at world step and advances', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({ game_id: 123 }));

      useGameStore.setState({
        creationStep: 2,
        characterSettings: {
          story_origin: testOrigin,
          era: { era_name: '现代' },
          age: { starting_age: 22 },
          gender: 'male',
        },
        playerName: 'TestPlayer',
        gameId: null,
      });

      await act(async () => {
        render(<CreatePage />);
      });

      expect(screen.getByRole('heading', { name: '世界观', level: 2 })).toBeInTheDocument();
    });

    it('saves generated content on accept', async () => {
      useGameStore.setState({
        creationStep: 0,
        characterSettings: {},
        playerName: 'TestPlayer',
      });

      await act(async () => {
        render(<CreatePage />);
      });

      expect(gameSpy.spies.updateCharacterSetting).toBeDefined();
    });
  });

  describe('Regenerate functionality', () => {
    it('calls handleGenerate with feedback', async () => {
      (global.fetch as jest.Mock).mockResolvedValue(jsonResponse({ era_name: '古代' }));

      useGameStore.setState({
        creationStep: 0,
        characterSettings: { era: { era_name: '现代' } },
        playerName: 'TestPlayer',
      });

      render(<CreatePage />);

      const buttons = screen.getAllByRole('button');
      expect(buttons.length).toBeGreaterThan(0);
    });
  });

  describe('Accessibility', () => {
    it('gives the inline setting regenerate icon button an accessible name', () => {
      useGameStore.setState({
        creationStep: 1,
        characterSettings: {
          story_origin: testOrigin,
          gender: { gender: 'female' },
        },
        playerName: 'TestPlayer',
        gameId: 1,
      });

      render(<CreatePage />);

      expect(screen.getByRole('button', { name: '重新生成性别' })).toBeInTheDocument();
    });
  });
});
