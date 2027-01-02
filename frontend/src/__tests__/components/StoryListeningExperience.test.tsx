import { Profiler } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import {
  StoryListeningExperience,
} from "@/components/game/StoryListeningExperience";
import { createStoryAudioSession } from "@/components/game/StoryAudioBuffer";
import { api } from "@/lib/api";
import { reportDiagnostic } from "@/lib/remote-log";
jest.mock("@/lib/remote-log", () => ({ reportDiagnostic: jest.fn() }));

jest.mock("@/lib/api", () => ({
  api: {
    voice_reading: {
      getSettings: jest.fn(),
      getCast: jest.fn(),
      updateCast: jest.fn(),
      preview: jest.fn(),
      updateSettings: jest.fn(),
      requestReading: jest.fn(),
      lookupHistoryCast: jest.fn(),
      lookupCurrent: jest.fn(),
      getJob: jest.fn(),
      getProgress: jest.fn(),
      updateProgress: jest.fn(),
    },
  },
}));

jest.mock("@/lib/storyVoiceTextHash", () => ({
  ...jest.requireActual("@/lib/storyVoiceTextHash"),
  storyVoiceTextToHash: jest.fn().mockResolvedValue("chapter-text-hash"),
}));

const voiceApi = api.voice_reading as jest.Mocked<typeof api.voice_reading>;

const context = {
  source_type: "current_story" as const,
  game_id: 42,
  week: 2,
  round_number: 1,
  stage: "event",
  attempt_id: "day-7",
  day_index: 7,
  story_date: "2026-08-15",
  text_hash: "pending-client-hash",
  text: "第一段故事。\n\n第二段故事。",
};

const segments = [
  {
    paragraph_index: 0,
    status: "ready",
    audio_url: "/api/voice-reading/audio/chapter.mp3",
    asset_id: 1,
    duration_ms: 4_000,
    start_ms: 0,
    end_ms: 4_000,
    media_type: "audio/mpeg",
  },
  {
    paragraph_index: 1,
    status: "ready",
    audio_url: "/api/voice-reading/audio/chapter.mp3",
    asset_id: 1,
    duration_ms: 5_000,
    start_ms: 4_000,
    end_ms: 9_000,
    media_type: "audio/mpeg",
  },
];

function deferred<T>() {
  let resolve!: (value: T | PromiseLike<T>) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

function setupApi() {
  voiceApi.getCast.mockResolvedValue({ enabled: false, revision: 0, actors: [] });
  voiceApi.getSettings.mockResolvedValue({
    speech_controls: { pronunciations: [], mix_voice_id: null, mix_percent: 30, pauses: [] },
    member_required: false,
    enabled: true,
    available_voice_colors: ["warm_female", "calm_male", "clear_neutral"],
    selected_voice_color: "warm_female",
    selected_speed: 1,
    uploaded_voice_available: false,
    auto_read_enabled: true,
    tts_provider: "minimax",
    tts_model: "speech-2.8-turbo",
    tts_provider_available: true,
    backend_audio_enabled: true,
    playback_mode: "audio",
    voice_catalog: [
      {
        voice_id: "female-shaonv",
        label: "少女音色",
        language: "普通话",
        group: "标准音色",
        recommended: true,
      },
      {
        voice_id: "male-qn-qingse",
        label: "青涩青年音色",
        language: "普通话",
        group: "标准音色",
        recommended: true,
      },
      {
        voice_id: "female-yujie",
        label: "御姐音色",
        language: "普通话",
        group: "标准音色",
        recommended: true,
      },
      {
        voice_id: "female-chengshu",
        label: "成熟女性音色",
        language: "普通话",
        group: "标准音色",
        recommended: true,
      },
      {
        voice_id: "Chinese (Mandarin)_Gentleman",
        label: "温润男声",
        language: "普通话",
        group: "主播与叙事",
        recommended: false,
      },
      {
        voice_id: "Cantonese_GentleLady",
        label: "温柔女声",
        language: "粤语",
        group: "粤语音色",
        recommended: false,
      },
    ],
  });
  voiceApi.updateSettings.mockResolvedValue({} as never);
  voiceApi.requestReading.mockResolvedValue({
    job_id: 19,
    status: "queued",
    playback_mode: "unavailable",
    provider: "minimax",
    model: "speech-2.8-turbo",
    message: "",
    segments: segments.map((segment) => ({ ...segment, status: "queued", audio_url: null })),
  });
  voiceApi.getJob.mockResolvedValue({
    job_id: 19,
    status: "ready",
    playback_mode: "audio",
    provider: "minimax",
    model: "speech-2.8-turbo",
    message: "",
    segments,
  });
  voiceApi.getProgress.mockRejectedValue(Object.assign(new Error("not found"), { status: 404 }));
  voiceApi.updateProgress.mockResolvedValue({} as never);
}

describe("StoryListeningExperience", () => {
  const play = jest.fn().mockResolvedValue(undefined);
  const pause = jest.fn();
  const load = jest.fn();

  beforeEach(() => {
    jest.clearAllMocks();
    jest.spyOn(console, "info").mockImplementation();
    setupApi();
    Object.defineProperty(HTMLMediaElement.prototype, "play", { configurable: true, value: play });
    Object.defineProperty(HTMLMediaElement.prototype, "pause", { configurable: true, value: pause });
    Object.defineProperty(HTMLMediaElement.prototype, "load", { configurable: true, value: load });
  });

  afterEach(() => {
    jest.useRealTimers();
    jest.restoreAllMocks();
  });

  function renderExperience(
    onSelectChoice = jest.fn(),
    extraProps: Partial<React.ComponentProps<typeof StoryListeningExperience>> = {},
  ) {
    const view = render(
      <StoryListeningExperience
        context={context}
        storyText={context.text}
        options={[{ text: "推开那扇门" }, { text: "留在原地" }]}
        onSelectChoice={onSelectChoice}
        {...extraProps}
      />,
    );
    return { ...view, onSelectChoice };
  }

  describe("sleep mode", () => {
    const menu = [{ text: "推开那扇门" }, { text: "留在原地", likely_choice: true }];
    const toggle = () => screen.getByRole("checkbox", { name: "睡眠模式" });
    const open = () => fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    const close = () => fireEvent.click(screen.getByRole("button", { name: "关闭朗读设置" }));
    async function mount(member = true, days: 3 | 5 | 10 | null = null) {
      voiceApi.getSettings.mockResolvedValue({
        ...await voiceApi.getSettings(), auto_read_enabled: false, sleep_mode_available: member,
      });
      const onChange = jest.fn(), advance = jest.fn(() => true);
      const view = renderExperience(jest.fn(), { options: menu, sleepMode: { days, onChange, advance } });
      const audio = await waitFor(() => {
        expect(document.querySelector("audio")).not.toBeNull();
        return document.querySelector("audio")!;
      });
      return { ...view, audio, onChange, advance };
    }

    it("keeps access inside reading settings only and never grants it to a nonmember", async () => {
      const { onChange } = await mount(false);
      expect(screen.queryByText("睡眠模式")).not.toBeInTheDocument();
      open();
      expect(toggle()).toBeDisabled();
      expect(screen.queryByLabelText("连听天数")).toBeNull();
      expect(onChange).not.toHaveBeenCalled();
    });

    it("starts an idle reader on the toggle without changing the ordinary preference", async () => {
      const { audio, onChange } = await mount();
      expect(play).not.toHaveBeenCalled();
      open();
      expect(toggle()).not.toBeChecked();
      fireEvent.click(toggle());
      expect(onChange).toHaveBeenCalledWith(10);
      expect(play.mock.instances).toContain(audio);
      expect(screen.getByRole("checkbox", { name: "下一章自动播放" })).not.toBeChecked();
      expect(voiceApi.updateSettings).not.toHaveBeenCalled();
    });

    it("awaits a natural ending, preserves completed progress and never prompts between days", async () => {
      const { audio, advance, onChange } = await mount(true, 10);
      expect(play.mock.instances).toContain(audio);
      fireEvent.playing(audio);
      open();
      expect(toggle()).toBeChecked();
      fireEvent.change(screen.getByLabelText("连听天数"), { target: { value: "3" } });
      expect(onChange).toHaveBeenCalledWith(3);
      close();
      fireEvent.wheel(screen.getByRole("button", { name: "第二段故事。" }), { deltaY: 100 });
      expect(advance).not.toHaveBeenCalled();
      fireEvent.ended(audio);
      fireEvent.ended(audio);
      expect(advance).toHaveBeenCalledTimes(1);
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({ completed: true }));
    });

    it("lets an explicitly paused reader stay paused and cancels on manual choice", async () => {
      const { audio, advance, onChange, onSelectChoice } = await mount();
      fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
      fireEvent.playing(audio);
      fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
      play.mockClear();
      open();
      fireEvent.click(toggle());
      expect(play.mock.instances).not.toContain(audio);
      close();
      fireEvent.ended(audio);
      fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
      expect(onChange).toHaveBeenLastCalledWith(null);
      expect(onSelectChoice).toHaveBeenCalledWith(0);
      expect(advance).not.toHaveBeenCalled();
    });

    it("ends the run if the next chapter loses membership or cannot load its settings", async () => {
      const { onChange, advance, unmount } = await mount(false, 10);
      expect(onChange).toHaveBeenCalledWith(null);
      expect(play).not.toHaveBeenCalled();
      expect(advance).not.toHaveBeenCalled();
      unmount();
      onChange.mockClear();
      voiceApi.getSettings.mockRejectedValueOnce(new Error("offline"));
      renderExperience(jest.fn(), { options: menu, sleepMode: { days: 10, onChange, advance } });
      expect(await screen.findByText("无法读取朗读设置，请重试")).toBeVisible();
      expect(onChange).toHaveBeenCalledWith(null);
      expect(advance).not.toHaveBeenCalled();
    });

    it("disarms sleep mode if the browser asks for another gesture", async () => {
      play.mockRejectedValueOnce(new DOMException("Tap required", "NotAllowedError"));
      const { onChange, advance } = await mount(true, 3);
      expect(await screen.findByText("语音已就绪，点播放继续朗读")).toBeVisible();
      expect(onChange).toHaveBeenCalledWith(null);
      expect(advance).not.toHaveBeenCalled();
    });

    it("does not substitute a choice when seeking to the end", async () => {
      const { audio, advance, onChange } = await mount(true, 5);
      fireEvent.playing(audio);
      const seek = screen.getByLabelText("朗读进度");
      fireEvent.change(seek, { target: { value: seek.getAttribute("max") } });
      fireEvent.ended(audio);
      expect(onChange).toHaveBeenCalledWith(null);
      expect(advance).not.toHaveBeenCalled();
    });

    it.each([true, false])("requires the final system utterance to start before choosing (started=%s)", async started => {
      const { spoken, restore } = captureBrowserNarration();
      try {
        voiceApi.getSettings.mockResolvedValue({
          ...await voiceApi.getSettings(), auto_read_enabled: false, sleep_mode_available: true,
        });
        voiceApi.requestReading.mockRejectedValueOnce(new Error("unavailable"));
        const onChange = jest.fn(), advance = jest.fn(() => true);
        const reader = (days: 10 | null) => (
          <StoryListeningExperience context={context} storyText={context.text} options={menu}
            onSelectChoice={jest.fn()} sleepMode={{ days, onChange, advance }} />
        );
        const { rerender } = render(reader(null));
        fireEvent.click(await screen.findByRole("button", { name: "使用系统朗读" }));
        open();
        fireEvent.click(toggle());
        expect(onChange).toHaveBeenCalledWith(10);
        rerender(reader(10));
        close();
        act(() => spoken[0].onstart?.(new Event("start") as SpeechSynthesisEvent));
        act(() => spoken[0].onend?.(new Event("end") as SpeechSynthesisEvent));
        expect(advance).not.toHaveBeenCalled();
        if (started) act(() => spoken[1].onstart?.(new Event("start") as SpeechSynthesisEvent));
        act(() => spoken[1].onend?.(new Event("end") as SpeechSynthesisEvent));
        expect(advance).toHaveBeenCalledTimes(started ? 1 : 0);
        if (!started) expect(onChange).toHaveBeenLastCalledWith(null);
      } finally {
        restore();
      }
    });
  });

  it("primes sourced players on a choice even when the first chapter was skipped", async () => {
    play.mockRejectedValueOnce(new DOMException("Tap required", "NotAllowedError"));
    const view = renderExperience();
    await screen.findByText("语音已就绪，点播放继续朗读");
    const primed = new Set<HTMLAudioElement>();
    function duringTap(this: HTMLAudioElement) {
      if (this.getAttribute("src")?.startsWith("data:audio/wav;base64,UklGR")) primed.add(this);
      return Promise.resolve();
    }
    play.mockImplementationOnce(duringTap).mockImplementationOnce(duringTap);
    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    expect(primed.size).toBe(2);
    for (const player of primed) expect(player).not.toHaveAttribute("src");
    play.mockClear();
    view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }} storyText="天亮了。"
      options={[]} onSelectChoice={jest.fn()} />);
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    expect(primed.has(play.mock.instances[0])).toBe(true);
  });

  it.each([true, false])("preloads behind the transition and respects autoplay=%s at reveal", async enabled => {
    voiceApi.getSettings.mockResolvedValue({ ...await voiceApi.getSettings(), auto_read_enabled: enabled });
    const chapter = (deferPlayback: boolean) => (
      <StoryListeningExperience context={context} storyText={context.text} deferPlayback={deferPlayback}
        options={[]} onSelectChoice={jest.fn()} />
    );
    const view = render(chapter(true));
    const audio = await waitFor(() => {
      const player = document.querySelector("audio")!;
      expect(player).toHaveAttribute("src", segments[0].audio_url);
      return player;
    });
    fireEvent.loadedMetadata(audio);
    fireEvent.canPlay(audio);
    expect(play).not.toHaveBeenCalled();
    expect(screen.queryByText("第一段故事。")).not.toBeInTheDocument();
    expect(voiceApi.updateProgress).not.toHaveBeenCalled();
    view.rerender(chapter(false));
    expect(screen.getByText("第一段故事。")).toBeVisible();
    expect(document.querySelector("audio")).toBe(audio);
    fireEvent.canPlay(audio);
    expect(play).toHaveBeenCalledTimes(enabled ? 1 : 0);
    expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
  });

  it.each([null, { paragraph_index: 1, position_ms: 750 }])("uses the inline bookmark %j without a separate request", async progress => {
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "ready", segments, progress } as never);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    expect(voiceApi.requestReading).toHaveBeenCalledWith(expect.objectContaining({ include_progress: true }), expect.any(AbortSignal));
    expect(voiceApi.getProgress).not.toHaveBeenCalled();
    const audio = document.querySelector("audio")!;
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(progress ? 4.75 : 0);
  });

  it.each(["before reveal", "after reveal", "different recording"])("keeps speculative cast audio muted when confirmation changes (%s)", async scenario => {
    const checked = deferred<Awaited<ReturnType<typeof voiceApi.requestReading>>>();
    voiceApi.getCast.mockResolvedValue({ enabled: true, revision: 2, actors: [] });
    voiceApi.lookupCurrent.mockResolvedValueOnce({ job_id: 19, status: "ready", segments, progress: null } as never);
    voiceApi.requestReading.mockReturnValueOnce(checked.promise);
    const chapter = (provisional: boolean, deferPlayback: boolean) => (
      <StoryListeningExperience context={context} storyText={context.text} provisional={provisional}
        deferPlayback={deferPlayback} options={[]} onSelectChoice={jest.fn()} />
    );
    const view = render(chapter(true, true));
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    const old = document.querySelector("audio")!;
    expect(old.muted).toBe(true);
    expect(voiceApi.requestReading).not.toHaveBeenCalled();
    view.rerender(chapter(false, scenario === "before reveal"));
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(1));
    fireEvent.loadedMetadata(old);
    fireEvent.canPlay(old);
    expect(play).not.toHaveBeenCalled();
    if (scenario === "different recording") {
      await act(async () => checked.resolve({ job_id: 20, status: "ready", progress: null,
        segments: segments.map(segment => ({ ...segment, audio_url: "/final.mp3" })),
      } as never));
      expect(document.querySelector("audio")).toHaveAttribute("src", "/final.mp3");
      expect(play.mock.instances).toEqual([document.querySelector("audio")]);
    } else {
      await act(async () => checked.reject(Object.assign(new Error("conflict"), { status: 409 })));
      view.rerender(chapter(false, false));
      expect(screen.getByRole("button", { name: "重新读取朗读设置" })).toBeVisible();
      expect(document.querySelector("audio")).toBeNull();
      expect(play).not.toHaveBeenCalled();
    }
    expect(old.muted).toBe(true);
    expect(old).not.toHaveAttribute("src");
  });

  it("reconciles a lost initial response without forcing another synthesis", async () => {
    voiceApi.requestReading.mockRejectedValueOnce(new DOMException("timeout", "AbortError"));
    renderExperience();
    fireEvent.click(await screen.findByRole("button", { name: "重试高质量语音" }));
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    expect(voiceApi.requestReading).toHaveBeenLastCalledWith(expect.objectContaining({
      include_progress: true, force_retry: false,
    }), expect.any(AbortSignal));
  });

  it("consumes retry authority once if the retry response itself is lost", async () => {
    voiceApi.requestReading.mockResolvedValueOnce({ status: "failed", job_id: 19, segments: [], progress: null } as never)
      .mockRejectedValueOnce(new DOMException("timeout", "AbortError"));
    renderExperience();
    for (let i = 0; i < 2; i++) {
      fireEvent.click(await screen.findByRole("button", { name: "重试高质量语音" }));
    }
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    expect(voiceApi.requestReading.mock.calls.map(([request]) => request.force_retry)).toEqual([false, true, false]);
  });

  it("supports a legacy response and waits for its bookmark before playing", async () => {
    const progress = deferred<Awaited<ReturnType<typeof voiceApi.getProgress>>>();
    voiceApi.getProgress.mockReturnValueOnce(progress.promise);
    renderExperience();
    await waitFor(() => expect(voiceApi.getProgress).toHaveBeenCalled());
    expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
    expect(play).not.toHaveBeenCalled();
    await act(async () => progress.resolve({ paragraph_index: 1, position_ms: 500 } as never));
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(4.5);
  });

  it("waits for saved casting on network failures and retries without starting solo audio", async () => {
    voiceApi.getCast.mockRejectedValueOnce(new Error("配音读取超时"))
      .mockResolvedValue({ enabled: true, revision: 7, actors: [] });
    renderExperience();
    const retry = await screen.findByRole("button", { name: "重新读取朗读设置" });
    expect(voiceApi.requestReading).not.toHaveBeenCalled();
    fireEvent.click(retry);
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledWith(
      expect.objectContaining({ cast_revision: 7 }), expect.any(AbortSignal)));
    expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
  });

  it("reloads a stale cast revision on conflict without retrying the obsolete job", async () => {
    voiceApi.getCast.mockResolvedValueOnce({ enabled: true, revision: 1, actors: [] })
      .mockResolvedValue({ enabled: true, revision: 2, actors: [] });
    voiceApi.requestReading.mockRejectedValueOnce(Object.assign(new Error("conflict"), { status: 409 }));
    renderExperience();
    fireEvent.click(await screen.findByRole("button", { name: "重新读取朗读设置" }));
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenLastCalledWith(
      expect.objectContaining({ cast_revision: 2, force_retry: false }), expect.any(AbortSignal)));
    expect(voiceApi.requestReading).toHaveBeenCalledTimes(2);
  });

  it("previews draft speech controls, saves once and requests the updated reading", async () => {
    const controls = {
      pronunciations: [{ word: "重庆", pinyin: "chong2 qing4" }],
      mix_voice_id: "female-chengshu", mix_percent: 35, pauses: [{ after: "银行", ms: 420 }],
    };
    voiceApi.updateSettings.mockResolvedValueOnce({ speech_controls: controls } as never);
    voiceApi.preview.mockResolvedValue({ audio_url: "/preview.mp3" } as never);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByText("发音、混音与停顿").closest("summary")!);
    const change = (name: string, value: string) =>
      fireEvent.change(screen.getByLabelText(name), { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "添加读音" }));
    change("词语 1", "重庆");
    change("拼音 1", "Chong2  qing4");
    change("混入音色", "female-chengshu");
    change("混入比例", "35");
    expect(screen.getByText(/65%.*35%/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "添加停顿" }));
    change("停顿位置 1", "银行");
    change("停顿毫秒 1", "420");
    fireEvent.click(screen.getByRole("button", { name: "试听效果" }));
    await waitFor(() => expect(voiceApi.preview).toHaveBeenCalledWith("female-shaonv", { speech_controls: controls }));
    expect(voiceApi.updateSettings).not.toHaveBeenCalled();
    expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "保存并应用" }));
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(2));
    expect(voiceApi.updateSettings).toHaveBeenCalledWith({ speech_controls: controls });
    expect(screen.getByRole("button", { name: "保存并应用" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "关闭朗读设置" }));
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByText("发音、混音与停顿").closest("summary")!);
    expect(screen.getByLabelText("拼音 1")).toHaveValue("chong2 qing4");
    expect(screen.getByLabelText("停顿毫秒 1")).toHaveValue(420);
  });

  it("keeps invalid or unsaved speech controls out of the active reading", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByText("发音、混音与停顿").closest("summary")!);
    fireEvent.click(screen.getByRole("button", { name: "添加读音" }));
    fireEvent.change(screen.getByLabelText("词语 1"), { target: { value: "单明" } });
    fireEvent.change(screen.getByLabelText("拼音 1"), { target: { value: "shan4" } });
    fireEvent.click(screen.getByRole("button", { name: "试听效果" }));
    expect(screen.getByRole("alert")).toHaveTextContent("每个汉字");
    expect(voiceApi.preview).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("拼音 1"), { target: { value: "shan4 ming2" } });
    voiceApi.updateSettings.mockRejectedValueOnce(new Error("offline"));
    fireEvent.click(screen.getByRole("button", { name: "保存并应用" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("保存失败");
    expect(screen.getByLabelText("词语 1")).toHaveValue("单明");
    expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "恢复默认" }));
    expect(screen.queryByLabelText("词语 1")).toBeNull();
    expect(screen.getByRole("button", { name: "保存并应用" })).toBeDisabled();
  });

  it("requires a deliberate budget decision and does not offer design without entitlement", async () => {
    const basic = { enabled: true, revision: 1, actors: [] };
    const granted = { ...basic, design_max: 3, design_limit: 0, design_count: 0 };
    voiceApi.getCast.mockResolvedValue(granted);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByText("原创音色设计").closest("summary")!);
    fireEvent.change(screen.getByLabelText("本存档设计人数上限"), { target: { value: "2" } });
    expect(screen.getByText(/19\.80/)).toBeVisible();
    expect(voiceApi.updateCast).not.toHaveBeenCalled();
    const active = { ...granted, design_limit: 2, design_count: 1, revision: 2 };
    voiceApi.getCast.mockResolvedValue(active);
    voiceApi.updateCast.mockResolvedValueOnce(active);
    fireEvent.click(screen.getByRole("button", { name: "确认启用，最多 2 人" }));
    await waitFor(() => expect(voiceApi.updateCast).toHaveBeenCalledWith(42, { revision: 1, design_limit: 2 }));
    await waitFor(() => expect(screen.getByText("已占用 1 / 2")).toBeInTheDocument());
    fireEvent.click(screen.getByText("原创音色设计").closest("summary")!);
    voiceApi.getCast.mockResolvedValue({ ...basic, revision: 3 });
    voiceApi.updateCast.mockResolvedValueOnce({ ...basic, revision: 3 });
    fireEvent.click(screen.getByRole("button", { name: "停用原创音色" }));
    await waitFor(() => expect(voiceApi.updateCast).toHaveBeenLastCalledWith(42, { revision: 2, design_limit: 0 }));
    await waitFor(() => expect(screen.queryByText("原创音色设计")).toBeNull());
  });

  it("identifies designed voices separately from unsupported voice fallbacks", async () => {
    const base = { voice_id: "female-chengshu", manual: false, suggestions: [], tone: "温润" };
    voiceApi.getCast.mockResolvedValue({
      enabled: true, revision: 2,
      actors: [
        { ...base, id: "zhou", name: "周芸", sample: "“走吧。”", design_status: "ready" },
        { ...base, id: "lin", name: "林岚", sample: "“等等。”", design_status: "unsupported" },
      ],
    });
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    expect(screen.getByText("周芸").closest("summary")).toHaveTextContent("原创");
    fireEvent.click(screen.getByText("林岚").closest("summary")!);
    expect(screen.getByText(/当前套餐不支持音色设计/)).toBeVisible();
    expect(screen.queryByText("原创音色设计")).toBeNull();
  });

  it("previews the automatic character blend separately from its unmixed primary", async () => {
    const actor = {
      id: "an", name: "周芸", age: 28, sample: "“我看到灯塔了。”",
      voice_id: "female-chengshu", manual: false, suggestions: ["female-chengshu"],
      tone: "温润", pitch: -1, mix_voice_id: "female-yujie", mix_percent: 24,
    };
    voiceApi.getCast.mockResolvedValue({ enabled: true, revision: 1, actors: [actor] });
    voiceApi.preview.mockResolvedValue({ audio_url: "/preview.mp3" } as never);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByText("周芸").closest("summary")!);
    expect(screen.getByText(/成熟女性音色 76%.*御姐音色 24%/)).toBeVisible();
    expect(screen.getByRole("button", { name: "使用此声音" })).toBeDisabled();
    fireEvent.click(screen.getByLabelText("试听周芸"));
    expect(voiceApi.preview).toHaveBeenLastCalledWith("female-chengshu", { game_id: 42, actor_id: "an" });
    fireEvent.change(screen.getByLabelText("周芸的音色"), { target: { value: "female-chengshu" } });
    fireEvent.click(screen.getByLabelText("试听周芸"));
    expect(voiceApi.preview).toHaveBeenLastCalledWith("female-chengshu", {
      game_id: 42, actor_id: "an", as_preset: true,
    });
    expect(voiceApi.updateCast).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "使用此声音" })).toBeEnabled();
  });

  it("enables cast mode, previews the actor's line, overrides and resets the voice", async () => {
    const actor = {
      id: "father", name: "陈建国", age: 46, sample: "“你想清楚了吗？”",
      voice_id: "Chinese (Mandarin)_Gentleman", manual: false,
      suggestions: ["Chinese (Mandarin)_Gentleman"],
    };
    const enabled = { enabled: true, revision: 1, actors: [actor] };
    voiceApi.updateCast.mockResolvedValueOnce(enabled);
    voiceApi.preview.mockResolvedValue({ audio_url: "/preview.mp3" } as never);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    voiceApi.getCast.mockResolvedValue(enabled);
    fireEvent.click(screen.getByRole("button", { name: "多人配音" }));
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenLastCalledWith(
      expect.objectContaining({ cast_revision: 1 }), expect.any(AbortSignal)));
    expect(voiceApi.updateCast).toHaveBeenCalledWith(42, { enabled: true, revision: 0 });
    expect(screen.getByText("旁白音色")).toBeInTheDocument();
    fireEvent.click(screen.getByText("陈建国").closest("summary")!);
    expect(screen.getByText(actor.sample)).toBeVisible();
    fireEvent.change(screen.getByLabelText("陈建国的音色"), { target: { value: "male-qn-qingse" } });
    fireEvent.click(screen.getByLabelText("试听陈建国"));
    expect(voiceApi.preview).toHaveBeenCalledWith("male-qn-qingse", { game_id: 42, actor_id: "father" });
    const manual = { ...enabled, revision: 2, actors: [{ ...actor, manual: true, voice_id: "male-qn-qingse" }] };
    voiceApi.updateCast.mockResolvedValueOnce(manual);
    voiceApi.getCast.mockResolvedValue(manual);
    fireEvent.click(screen.getByRole("button", { name: "使用此声音" }));
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenLastCalledWith(
      expect.objectContaining({ cast_revision: 2 }), expect.any(AbortSignal)));
    expect(voiceApi.updateCast).toHaveBeenLastCalledWith(42, { revision: 1, actor_id: "father", voice_id: "male-qn-qingse" });
    fireEvent.click(screen.getByText("陈建国").closest("summary")!);
    voiceApi.updateCast.mockResolvedValueOnce({ ...enabled, revision: 3 });
    fireEvent.click(screen.getByRole("button", { name: "恢复自动匹配" }));
    await waitFor(() => expect(voiceApi.updateCast).toHaveBeenLastCalledWith(42, { revision: 2, actor_id: "father", voice_id: null }));
    await waitFor(() => expect(voiceApi.getProgress).toHaveBeenLastCalledWith(
      expect.objectContaining({ text_hash: "chapter-text-hash-cast-3" }), expect.any(AbortSignal)));
  });

  it("keeps the current mode and explains a failed settings update", async () => {
    voiceApi.updateCast.mockRejectedValueOnce(new Error("conflict"));
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("button", { name: "多人配音" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("未能保存配音");
    expect(screen.getByRole("button", { name: "单人朗读" })).toHaveAttribute("aria-pressed", "true");
    expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
  });

  it("queues the completed chapter and automatically starts high-quality audio", async () => {
    renderExperience();

    expect(await screen.findByRole("heading", { name: /听故事/ })).toBeInTheDocument();
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    fireEvent.canPlay(document.querySelector("audio") as HTMLAudioElement);
    await waitFor(() => expect(play).toHaveBeenCalled());
    expect(screen.queryByText("浏览器语音")).not.toBeInTheDocument();
  });

  it("opens choices after manual playback and preserves completed progress when choosing", async () => {
    voiceApi.getSettings.mockResolvedValueOnce({
      ...(await voiceApi.getSettings()),
      auto_read_enabled: false,
    });
    const { onSelectChoice } = renderExperience();
    const audio = await waitFor(() => {
      expect(document.querySelector("audio")).not.toBeNull();
      return document.querySelector("audio")!;
    });
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    fireEvent.playing(audio);
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.ended(audio);
    const choices = screen.getByRole("dialog", { name: "你的选择" });
    expect(within(choices).getByRole("button", { name: "关闭选项" })).toHaveFocus();
    fireEvent.click(within(choices).getByRole("button", { name: /留在原地/ }));
    expect(onSelectChoice).toHaveBeenCalledWith(1);
    expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({ completed: true }));
  });

  it("keeps chapter taps and playback working when play returns no promise", async () => {
    const session = createStoryAudioSession(context.game_id);
    play.mockReturnValueOnce(undefined).mockImplementationOnce(() => {
      throw new DOMException("Not ready", "InvalidStateError");
    });
    expect(() => session.prepare()).not.toThrow();
    expect(load).toHaveBeenCalledTimes(2);
    play.mockClear().mockReturnValueOnce(undefined);
    renderExperience(jest.fn(), { audioSession: session });
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    fireEvent.playing(document.querySelector("audio")!);
    expect(screen.getByRole("button", { name: "暂停朗读" })).toBeVisible();
  });

  it.each(["resolve", "reject"])("ignores a previous chapter's late play %s on the reused player", async outcome => {
    const audioSession = createStoryAudioSession(context.game_id);
    audioSession.prepare();
    play.mockClear();
    const previous = deferred<void>();
    play.mockReturnValueOnce(previous.promise);
    const props = { audioSession, context: { ...context, source_type: "history_round" as const, stage: "history" } };
    const view = renderExperience(jest.fn(), props);
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    view.rerender(<StoryListeningExperience {...props}
      context={{ ...props.context, day_index: 9 }} storyText="另一章故事。" options={[]} onSelectChoice={jest.fn()} />);
    await waitFor(() => expect(play).toHaveBeenCalledTimes(2));
    expect(document.querySelector("audio")).toBe(audio);
    fireEvent.playing(audio);
    pause.mockClear();
    await act(async () => {
      if (outcome === "reject") previous.reject(new DOMException("Old request", "NotAllowedError"));
      else previous.resolve();
    });
    expect(pause).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "暂停朗读" })).toBeVisible();
    view.unmount();
    expect(audio.hasAttribute("src")).toBe(false);
  });

  it("shows only the latest autoplay save failure after quick switches", async () => {
    const first = deferred<Awaited<ReturnType<typeof api.voice_reading.updateSettings>>>();
    voiceApi.updateSettings.mockReturnValueOnce(first.promise);
    renderExperience(jest.fn(), { audioSession: createStoryAudioSession(context.game_id) });
    await waitFor(() => expect(play).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    const toggle = screen.getByRole("checkbox", { name: "下一章自动播放" });
    fireEvent.click(toggle);
    fireEvent.click(toggle);
    fireEvent.click(toggle);
    await act(async () => first.reject(new Error("first save failed")));
    expect(voiceApi.updateSettings.mock.calls.map(([setting]) => setting.auto_read_enabled)).toEqual([false, true, false]);
    expect(toggle).not.toBeChecked();
    expect(screen.queryByText(/自动播放设置未能保存/)).toBeNull();

    voiceApi.updateSettings.mockRejectedValueOnce(new Error("latest save failed"));
    fireEvent.click(toggle);
    expect(await screen.findByText(/自动播放设置未能保存/)).toBeVisible();
  });

  it("does not autoplay a new history chapter from a stale settings read after switching off", async () => {
    const audioSession = createStoryAudioSession(context.game_id);
    const write = deferred<Awaited<ReturnType<typeof api.voice_reading.updateSettings>>>();
    voiceApi.updateSettings.mockReturnValueOnce(write.promise);
    const { rerender } = renderExperience(jest.fn(), { audioSession });
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "下一章自动播放" }));
    await waitFor(() => expect(voiceApi.updateSettings).toHaveBeenCalledWith({ auto_read_enabled: false }));
    const stale = deferred<Awaited<ReturnType<typeof api.voice_reading.getSettings>>>();
    const settings = await voiceApi.getSettings();
    voiceApi.getSettings.mockReturnValueOnce(stale.promise);
    rerender(<StoryListeningExperience audioSession={audioSession}
      context={{ ...context, source_type: "history_round", stage: "history", day_index: 3 }}
      storyText="历史故事。" options={[]} onSelectChoice={jest.fn()} />);
    await act(async () => {
      write.resolve({ ...settings, auto_read_enabled: false });
      await write.promise;
      stale.resolve(settings);
    });
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(2));
    expect(voiceApi.requestReading).toHaveBeenLastCalledWith(expect.objectContaining({ auto_play: false }), expect.any(AbortSignal));
    expect(play).toHaveBeenCalledTimes(1);
  });

  describe("history chapter preloading", () => {
    const first = { ...context, source_type: "history_round" as const, stage: "history" };
    const nextChapter = { ...first, day_index: 8, attempt_id: "history-8", text: "下一章。\n\n下半段。" };
    const nextSource = "/next.mp3";
    const ready = {
      job_id: 20, status: "ready", playback_mode: "audio" as const, provider: "minimax", model: "speech-2.8-turbo",
      narration_plan_output_token_budgets: [],
      message: "", segments: segments.map(segment => ({ ...segment, audio_url: nextSource })),
    };

    async function startHistory(singlePlayer = false) {
      const audioSession = createStoryAudioSession(first.game_id);
      const onChapterComplete = jest.fn();
      const navigation = {
        currentIndex: 0, total: 2, nextChapter, onPrevious: jest.fn(), onNext: jest.fn(), onBackToCurrent: jest.fn(),
      };
      const view = renderExperience(jest.fn(), {
        audioSession, context: first, options: [], onChapterComplete, historyNavigation: navigation,
      });
      await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
      const audio = document.querySelector<HTMLAudioElement>("audio[data-active]")!;
      let bufferedTo = 40;
      if (singlePlayer) audioSession.prepare("manual", audio, false);
      let ended = false;
      audio.addEventListener("ended", () => { ended = true; }, { once: true });
      Object.defineProperties(audio, {
        duration: { value: 40 }, paused: { get: () => ended },
        buffered: { value: { length: 1, start: () => 0, end: () => bufferedTo } },
      });
      fireEvent.playing(audio);
      const advance = async (time: number, buffered = 40) => {
        bufferedTo = buffered;
        audio.currentTime = time;
        await act(async () => { fireEvent.timeUpdate(audio); });
      };
      const openNext = (text = nextChapter.text) => view.rerender(
        <StoryListeningExperience context={{ ...nextChapter, text }} storyText={text} options={[]}
          audioSession={audioSession} onSelectChoice={jest.fn()} historyNavigation={{ ...navigation,
            currentIndex: 1, nextChapter: undefined,
          }} />,
      );
      return { ...view, audio, advance, onChapterComplete, openNext };
    }

    it.each([
      ["warm_female", "female-shaonv"],
      ["calm_male", "male-qn-qingse"],
      ["clear_neutral", "female-yujie"],
    ])("keeps the saved %s voice and speed for both chapters", async (savedVoice, voice) => {
      const settings = await voiceApi.getSettings();
      voiceApi.getSettings.mockResolvedValue({ ...settings, selected_voice_color: savedVoice, selected_speed: 1.25 });
      const { advance } = await startHistory();
      await advance(35);
      for (const calls of [voiceApi.getProgress.mock.calls, voiceApi.requestReading.mock.calls]) {
        expect(calls.map(([input]) => [input.voice_id, input.speed])).toEqual([[voice, 1.25], [voice, 1.25]]);
      }
    });

    it("waits for the final 12 seconds and sufficient buffered audio, then reuses the ready cast job once", async () => {
      voiceApi.getCast.mockResolvedValue({ enabled: true, revision: 7, actors: [] });
      const { audio, advance, openNext, onChapterComplete } = await startHistory();
      voiceApi.lookupHistoryCast.mockResolvedValueOnce(ready);
      await advance(27);
      await advance(30, 31);
      expect(voiceApi.getSettings).toHaveBeenCalledTimes(1);
      await advance(31);
      await advance(32);
      const warmed = document.querySelector<HTMLAudioElement>('audio[src="/next.mp3"]')!;
      expect(warmed).toBeInTheDocument();
      expect(play).toHaveBeenCalledTimes(1);
      expect(onChapterComplete).not.toHaveBeenCalled();
      expect(voiceApi.getProgress).toHaveBeenLastCalledWith(expect.objectContaining({
        day_index: 8, text_hash: "chapter-text-hash-cast-7", legacy_text_hash: "chapter-text-hash-cast-7",
      }), expect.any(AbortSignal));
      expect(voiceApi.lookupHistoryCast).toHaveBeenCalledWith(expect.objectContaining({
        cast_revision: 7, context: { ...nextChapter, text_hash: "chapter-text-hash" },
      }), expect.any(AbortSignal));
      expect(voiceApi.updateProgress.mock.calls.every(([p]) => p.day_index === 7)).toBe(true);
      fireEvent.ended(audio);
      expect(onChapterComplete).toHaveBeenCalledTimes(1);
      openNext();
      await waitFor(() => expect(play.mock.instances).toEqual([audio, warmed]));
      expect(voiceApi.getSettings).toHaveBeenCalledTimes(2);
      expect(voiceApi.getJob).toHaveBeenCalledTimes(1);
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
    });

    it("does not request cast synthesis or custom voice design on a cache miss until entry", async () => {
      voiceApi.getCast.mockResolvedValue({ enabled: true, revision: 7, actors: [], design_limit: 2 });
      const { audio, advance, openNext } = await startHistory();
      voiceApi.lookupHistoryCast.mockRejectedValueOnce({ status: 404 });
      await advance(39);
      expect(voiceApi.lookupHistoryCast).toHaveBeenCalledTimes(1);
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
      fireEvent.ended(audio);
      openNext();
      await waitFor(() => expect(play).toHaveBeenCalledTimes(2));
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(2);
      expect(voiceApi.requestReading.mock.calls[1][0]).toMatchObject({ cast_revision: 7, context: { day_index: 8 } });
    });

    it("adopts a still pending next request without posting twice", async () => {
      const { audio, advance, openNext } = await startHistory();
      const request = deferred<Awaited<ReturnType<typeof voiceApi.requestReading>>>();
      voiceApi.requestReading.mockReturnValueOnce(request.promise);
      await advance(39);
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(2);
      fireEvent.ended(audio);
      openNext();
      await act(async () => request.resolve(ready));
      expect(play).toHaveBeenCalledTimes(2);
      expect(document.querySelector("audio[data-active]")).toHaveAttribute("src", nextSource);
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(2);
    });

    it.each(["timeout", "speed change"])("abandons a stalled preloaded request on %s after entry", async reason => {
      jest.useFakeTimers();
      const { audio, advance, openNext } = await startHistory();
      const late = deferred<typeof ready>();
      voiceApi.requestReading.mockReturnValueOnce(late.promise);
      await advance(39);
      const signal = voiceApi.requestReading.mock.calls[1][1]!;
      fireEvent.ended(audio);
      openNext();
      if (reason === "speed change") {
        fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
        fireEvent.change(screen.getByRole("combobox", { name: "语速" }), { target: { value: "1.25" } });
      }
      await act(async () => { await jest.advanceTimersByTimeAsync(reason === "timeout" ? 2000 : 0); });
      expect(signal.aborted).toBe(true);
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(3);
      expect(voiceApi.requestReading.mock.calls[2][0].speed).toBe(reason === "timeout" ? 1 : 1.25);
      await act(async () => late.resolve(ready));
      expect(document.querySelector("audio[data-active]")).toHaveAttribute("src", segments[0].audio_url);
      expect(play).toHaveBeenCalledTimes(2);
    });

    it("keeps the next history chapter silent through interruptions and unmutes on handoff only", async () => {
      const { audio, advance, openNext } = await startHistory();
      voiceApi.requestReading.mockResolvedValueOnce(ready);
      await advance(37);
      const warmed = document.querySelector<HTMLAudioElement>('audio[src="/next.mp3"]')!;
      expect(warmed.muted).toBe(true);
      fireEvent.playing(warmed);
      expect(pause.mock.instances).toContain(warmed);
      expect(audio.muted).toBe(false);
      fireEvent.ended(audio);
      openNext();
      await waitFor(() => expect(play.mock.instances.at(-1)).toBe(warmed));
      expect(audio.muted).toBe(true);
      expect(warmed.muted).toBe(false);
      fireEvent.playing(warmed);
      expect(screen.getByText("朗读中")).toBeVisible();
    });

    it("never hands off a stale speed while the new preference is saving", async () => {
      const { advance, openNext } = await startHistory();
      await advance(35);
      const previous = voiceApi.requestReading.mock.calls[1][1]!;
      const saved = await voiceApi.getSettings();
      const write = deferred<typeof saved>();
      voiceApi.updateSettings.mockReturnValueOnce(write.promise);
      fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
      fireEvent.change(screen.getByRole("combobox", { name: "语速" }), { target: { value: "1.25" } });
      await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(3));
      expect(previous.aborted).toBe(true);
      await waitFor(() => expect(document.querySelector("audio[data-active]")).toBeInTheDocument());
      const player = document.querySelector<HTMLAudioElement>("audio[data-active]")!;
      Object.defineProperties(player, {
        duration: { value: 40 }, paused: { value: false },
        buffered: { value: { length: 1, start: () => 0, end: () => 40 } },
      });
      fireEvent.playing(player);
      player.currentTime = 35;
      await act(async () => { fireEvent.timeUpdate(player); });
      expect(voiceApi.requestReading.mock.calls.filter(([r]) => r.context.day_index === 8)).toHaveLength(1);
      const updated = { ...saved, selected_speed: 1.25 };
      voiceApi.getSettings.mockResolvedValue(updated);
      await act(async () => write.resolve(updated));
      fireEvent.ended(player);
      openNext();
      await waitFor(() => expect(voiceApi.requestReading).toHaveBeenLastCalledWith(expect.objectContaining({
        speed: 1.25, context: expect.objectContaining({ day_index: 8 }),
      }), expect.any(AbortSignal)));
    });

    it.each(["media error", "single player"])("reuses the job without a broken or forbidden second player (%s)", async reason => {
      const { audio, advance, openNext } = await startHistory(reason === "single player");
      voiceApi.requestReading.mockResolvedValueOnce(ready);
      await advance(37);
      const warmed = document.querySelector<HTMLAudioElement>('audio[src="/next.mp3"]');
      if (reason === "media error") {
        expect(warmed).toBeInTheDocument();
        Object.defineProperty(warmed, "error", { value: { code: 2 } });
      } else {
        expect(warmed).toBeNull();
      }
      fireEvent.ended(audio);
      openNext();
      await waitFor(() => expect(document.querySelector("audio[data-active]")).toHaveAttribute("src", nextSource));
      expect(document.querySelector("audio[data-active]")).not.toBe(warmed);
      expect(play).toHaveBeenCalledTimes(2);
      if (reason === "single player") expect(play.mock.instances[1]).toBe(audio);
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(2);
    });

    it.each(["pause", "autoplay off", "go back", "unmount"])("cancels a late response on %s", async action => {
      const { audio, advance, unmount, onChapterComplete } = await startHistory();
      const request = deferred<Awaited<ReturnType<typeof voiceApi.requestReading>>>();
      voiceApi.requestReading.mockReturnValueOnce(request.promise);
      await advance(32);
      const signal = voiceApi.requestReading.mock.calls[1][1]!;
      if (action === "pause") fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
      if (action === "autoplay off") {
        fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
        fireEvent.click(screen.getByRole("checkbox", { name: "下一章自动播放" }));
      }
      if (action === "go back") await advance(8);
      if (action === "unmount") unmount();
      expect(signal.aborted).toBe(true);
      await act(async () => request.resolve(ready));
      expect(document.querySelector('audio[src="/next.mp3"]')).toBeNull();
      if (action === "autoplay off" || action === "pause") {
        await advance(39);
        fireEvent.ended(audio);
      }
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(2);
      expect(play).toHaveBeenCalledTimes(1);
      expect(onChapterComplete).not.toHaveBeenCalled();
    });

    it.each(["text changed", "request failed", "job failed partway"])("uses the normal load path if the %s", async reason => {
      const { audio, advance, openNext } = await startHistory();
      if (reason === "request failed") voiceApi.requestReading.mockRejectedValueOnce(new Error("network"));
      else if (reason === "job failed partway") voiceApi.getJob.mockResolvedValueOnce({
        ...ready, status: "failed", segments: [
          { ...ready.segments[0], status: "failed", audio_url: null }, ready.segments[1],
        ],
      });
      else voiceApi.requestReading.mockResolvedValueOnce(ready);
      await advance(35);
      const text = reason === "text changed" ? "改写的下一章。\n\n结尾。" : nextChapter.text;
      fireEvent.ended(audio);
      openNext(text);
      await waitFor(() => expect(play).toHaveBeenCalledTimes(2));
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(3);
      expect(voiceApi.requestReading.mock.calls[2][0].context.text).toBe(text);
      expect(document.querySelector('audio[src="/next.mp3"]')).toBeNull();
    });
  });

  it("notifies the history reader once when an automatically-read chapter finishes", async () => {
    const onChapterComplete = jest.fn();
    renderExperience(jest.fn(), {
      options: [],
      onChapterComplete,
      historyNavigation: {
        currentIndex: 0,
        total: 2,
        storyDate: "2026-08-15",
        onPrevious: jest.fn(),
        onNext: jest.fn(),
        onBackToCurrent: jest.fn(),
      },
    });

    const audio = await waitFor(() => {
      expect(document.querySelector("audio")).not.toBeNull();
      return document.querySelector("audio") as HTMLAudioElement;
    });
    fireEvent.ended(audio);
    fireEvent.ended(audio);

    expect(onChapterComplete).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("retries completed history progress after automatic chapter navigation unmounts the listener", async () => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    const finalWrite = deferred<Awaited<ReturnType<typeof api.voice_reading.updateProgress>>>();
    voiceApi.updateProgress.mockReturnValueOnce(finalWrite.promise);
    let view: ReturnType<typeof renderExperience>;
    const onChapterComplete = jest.fn(() => view.unmount());
    view = renderExperience(jest.fn(), {
      context: { ...context, source_type: "history_round", stage: "history" },
      options: [],
      onChapterComplete,
      historyNavigation: {
        currentIndex: 0,
        total: 2,
        storyDate: "2026-08-15",
        onPrevious: jest.fn(),
        onNext: jest.fn(),
        onBackToCurrent: jest.fn(),
      },
    });

    const audio = await waitFor(() => {
      expect(document.querySelector("audio")).not.toBeNull();
      return document.querySelector("audio") as HTMLAudioElement;
    });
    fireEvent.ended(audio);
    expect(onChapterComplete).toHaveBeenCalledTimes(1);
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);

    await act(async () => {
      finalWrite.reject(Object.assign(new Error("busy"), {
        status: 503,
        code: "progress_store_busy",
        retryAfterMs: 2_000,
      }));
    });
    await act(async () => { await jest.advanceTimersByTimeAsync(1_999); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    await act(async () => { await jest.advanceTimersByTimeAsync(1); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
    expect(voiceApi.updateProgress.mock.calls[1][0]).toMatchObject({
      day_index: 7,
      text_hash: "chapter-text-hash",
      paragraph_index: 1,
      position_ms: 5_000,
      completed: true,
    });
  });

  it("does not advance chapters when next-chapter auto-play is disabled", async () => {
    voiceApi.getSettings.mockResolvedValueOnce({
      ...(await voiceApi.getSettings()),
      auto_read_enabled: false,
    });
    const onChapterComplete = jest.fn();
    renderExperience(jest.fn(), { options: [], onChapterComplete });

    const audio = await waitFor(() => {
      expect(document.querySelector("audio")).not.toBeNull();
      return document.querySelector("audio") as HTMLAudioElement;
    });
    fireEvent.ended(audio);

    expect(onChapterComplete).not.toHaveBeenCalled();
  });

  it("plays a ready chapter when only the job-level audio URL is present", async () => {
    voiceApi.getJob.mockResolvedValueOnce({
      job_id: 19,
      status: "ready",
      audio_url: "/api/voice-reading/audio/chapter.mp3",
      playback_mode: "audio",
      provider: "minimax",
      model: "speech-2.8-turbo",
      message: "",
      segments: segments.map((segment) => ({
        ...segment,
        status: "ready",
        audio_url: null,
      })),
    });

    renderExperience();

    const audio = await waitFor(() => {
      const element = document.querySelector("audio");
      expect(element).not.toBeNull();
      return element as HTMLAudioElement;
    });

    expect(audio).toHaveAttribute("src", "/api/voice-reading/audio/chapter.mp3");
    expect(screen.getByRole("button", { name: "播放朗读" })).toBeEnabled();
  });

  it("keeps polling a long generation without switching voices", async () => {
    jest.useFakeTimers();
    voiceApi.getJob.mockResolvedValue({ job_id: 19, status: "processing", segments: [] } as never);
    renderExperience();
    await act(async () => { await Promise.resolve(); });
    await act(async () => { await jest.advanceTimersByTimeAsync(211_000); });
    expect(screen.queryByText("这一章暂时无法朗读")).not.toBeInTheDocument();
    voiceApi.getJob.mockResolvedValue({ job_id: 19, status: "ready", segments } as never);
    await act(async () => { await jest.advanceTimersByTimeAsync(15_000); });
    expect(document.querySelector("audio")).toHaveAttribute("src", "/api/voice-reading/audio/chapter.mp3");
  });

  it("preserves buffered audio through a polling timeout and resumes the original job", async () => {
    jest.useFakeTimers();
    voiceApi.requestReading.mockResolvedValue({ job_id: 19, status: "processing", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], audio_url: null, status: "queued" }] } as never);
    voiceApi.getJob.mockRejectedValueOnce(new Error("request timed out"));
    renderExperience();
    await act(async () => { await Promise.resolve(); });
    expect(document.querySelector("audio")).toHaveAttribute("src", "/first.mp3");
    expect(screen.queryByText("这一章暂时无法朗读")).not.toBeInTheDocument();
    await act(async () => { await jest.advanceTimersByTimeAsync(2_000); });
    expect(voiceApi.getJob).toHaveBeenCalledTimes(2);
    expect(reportDiagnostic).toHaveBeenCalledWith("voice_poll_retry", expect.objectContaining({ jobId: 19, phase: "polling" }));
    expect(reportDiagnostic).toHaveBeenCalledWith("voice_poll_recovered", expect.objectContaining({ jobId: 19 }));
    expect(document.querySelector("audio")).toHaveAttribute("src", "/first.mp3");
  });

  it("keeps ready segments playable when generation fails", async () => {
    voiceApi.requestReading.mockResolvedValue({ job_id: 19, status: "failed", message: "后续段落失败", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], status: "failed", audio_url: null }] } as never);
    renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).toHaveAttribute("src", "/first.mp3"));
    expect(screen.getByRole("button", { name: "播放朗读" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "重试高质量语音" })).toBeInTheDocument();
  });

  it.each(["failed job", "rejected request"])("shows a local retry action for a %s and clears it before autoplay", async (reason) => {
    const message = "High-quality narration could not be generated";
    if (reason === "failed job") {
      voiceApi.requestReading.mockResolvedValueOnce({
        job_id: 19, status: "failed", message,
        segments: segments.map(segment => ({ ...segment, status: "failed", audio_url: null })),
      } as never);
    } else {
      voiceApi.requestReading.mockRejectedValueOnce(new Error(message));
    }
    const retry = deferred<Awaited<ReturnType<typeof api.voice_reading.requestReading>>>();
    voiceApi.requestReading.mockReturnValueOnce(retry.promise);
    renderExperience();
    const button = await screen.findByRole("button", { name: "重试高质量语音" });
    expect(screen.getByText("这一章暂时无法朗读")).toBeVisible();
    expect(screen.queryByText(message)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "播放朗读" })).toBeDisabled();
    fireEvent.click(button);
    expect(screen.getByText("准备中")).toBeVisible();
    expect(screen.queryByText("这一章暂时无法朗读")).not.toBeInTheDocument();
    expect(screen.queryByRole("status")).toBeNull();
    await act(async () => retry.resolve({ job_id: 19, status: "ready", segments } as never));
    expect(screen.getByText("已就绪")).toBeVisible();
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByRole("button", { name: "重试高质量语音" })).toBeNull();
    expect(screen.getByRole("button", { name: "播放朗读" })).toBeEnabled();
    fireEvent.change(screen.getByLabelText("语速"), { target: { value: "1.25" } });
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenLastCalledWith(
      expect.objectContaining({ speed: 1.25, force_retry: false }), expect.any(AbortSignal)));
  });

  it.each(["tap", "end"])("resumes the missing paragraph on retry after %s, without stale warnings or replay", async (intent) => {
    const retry = deferred<Awaited<ReturnType<typeof api.voice_reading.requestReading>>>();
    voiceApi.requestReading.mockResolvedValueOnce({
      job_id: 19, status: "failed", message: "High-quality narration could not be generated",
      segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], status: "failed", audio_url: null }],
    } as never).mockReturnValueOnce(retry.promise);
    renderExperience();
    const button = await screen.findByRole("button", { name: "重试高质量语音" });
    expect(screen.getByText("部分可听")).toBeVisible();
    expect(screen.queryByText("已就绪")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("部分段落暂时无法朗读");
    const first = document.querySelector("audio")!;
    fireEvent.playing(first);
    expect(screen.getByText("朗读中")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("部分段落暂时无法朗读");
    if (intent === "tap") fireEvent.click(screen.getByRole("button", { name: "第二段故事。" }));
    else fireEvent.ended(first);
    expect(screen.getByText(intent === "tap" ? "本段暂无语音" : "下一段暂无语音")).toBeVisible();
    expect(screen.getByRole("button", { name: "播放朗读" })).toBeDisabled();
    expect(screen.queryByText("准备中")).toBeNull();
    fireEvent.click(button);
    expect(screen.getByText("准备中")).toBeVisible();
    expect(screen.queryByRole("status")).toBeNull();
    play.mockClear();
    await act(async () => retry.resolve({ job_id: 19, status: "ready", segments } as never));
    const chapter = document.querySelector("audio")!;
    Object.defineProperty(chapter, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(chapter);
    expect(chapter.currentTime).toBe(4);
    expect(screen.getByText("第 2 段")).toBeVisible();
    expect(screen.queryByRole("status")).toBeNull();
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("keeps every scene playable when only the chapter assembly failed", async () => {
    voiceApi.requestReading.mockResolvedValueOnce({
      job_id: 19, status: "failed", message: "High-quality narration could not be generated",
      segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], audio_url: "/second.mp3" }],
    } as never);
    renderExperience();
    expect(await screen.findByText("分段可听")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("可分段播放");
    expect(screen.getByRole("button", { name: "播放朗读" })).toBeEnabled();
    fireEvent.ended(document.querySelector("audio")!);
    expect(document.querySelector("audio")).toHaveAttribute("src", "/second.mp3");
  });

  it("does not replay a regenerated first segment while still waiting for the second", async () => {
    const completion = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    const unavailable = { ...segments[1], status: "failed", audio_url: null };
    voiceApi.requestReading.mockResolvedValueOnce({
      job_id: 19, status: "failed", segments: [{ ...segments[0], audio_url: "/first.mp3" }, unavailable],
    } as never).mockResolvedValueOnce({
      job_id: 19, status: "processing",
      segments: [{ ...segments[0], audio_url: "/replaced.mp3" }, { ...unavailable, status: "queued" }],
    } as never);
    voiceApi.getJob.mockReturnValueOnce(completion.promise);
    renderExperience();
    const retry = await screen.findByRole("button", { name: "重试高质量语音" });
    fireEvent.ended(document.querySelector("audio")!);
    play.mockClear();
    fireEvent.click(retry);
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    expect(play).not.toHaveBeenCalled();
    expect(screen.getByText("准备中")).toBeVisible();
    await act(async () => completion.resolve({ job_id: 19, status: "ready", segments } as never));
    const chapter = document.querySelector("audio")!;
    Object.defineProperty(chapter, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(chapter);
    expect(chapter.currentTime).toBe(4);
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("keeps the current segment source when the assembled chapter becomes ready", async () => {
    const completion = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    voiceApi.requestReading.mockResolvedValue({ job_id: 19, status: "processing", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], audio_url: null, status: "queued" }] } as never);
    voiceApi.getJob.mockReturnValue(completion.promise);
    renderExperience();
    const audio = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    fireEvent.playing(audio);
    audio.currentTime = 2;
    await act(async () => { completion.resolve({ job_id: 19, status: "ready", audio_url: "/chapter.mp3", segments: segments.map(s => ({ ...s, audio_url: "/chapter.mp3" })) } as never); });
    expect(document.querySelector("audio")).toBe(audio);
    expect(audio.currentTime).toBe(2);
  });

  it.each([
    { cachedStatus: "ready", assembled: false, missingUrl: true },
    { cachedStatus: "failed", assembled: false, missingUrl: true },
    { cachedStatus: "ready", assembled: true, missingUrl: true },
    { cachedStatus: "failed", assembled: true, missingUrl: true },
    { cachedStatus: "ready", assembled: true, missingUrl: false },
    { cachedStatus: "failed", assembled: true, missingUrl: false },
  ])("replaces a cached $cachedStatus scene after same-job regeneration (assembled=$assembled, missingUrl=$missingUrl) and resumes its local position", async ({ cachedStatus, assembled, missingUrl }) => {
    const completion = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    const sceneSegments = [
      { ...segments[0], audio_url: "/first.mp3" },
      { ...segments[1], status: cachedStatus, start_ms: 0, end_ms: 5000, audio_url: "/old-second.mp3" },
    ];
    voiceApi.getProgress.mockResolvedValueOnce({ paragraph_index: 1, position_ms: 1500 } as never);
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed", segments: sceneSegments } as never);
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "processing", segments: missingUrl ? [sceneSegments[0], { ...sceneSegments[1], status: "processing", audio_url: null }] : sceneSegments } as never);
    voiceApi.getJob.mockReturnValueOnce(completion.promise);
    renderExperience();
    const oldAudio = await waitFor(() => {
      expect(document.querySelector("audio")).toHaveAttribute("src", "/old-second.mp3");
      return document.querySelector("audio")!;
    });
    Object.defineProperty(oldAudio, "duration", { configurable: true, value: 5 });
    fireEvent.loadedMetadata(oldAudio);
    expect(oldAudio.currentTime).toBe(1.5);
    fireEvent.playing(oldAudio);
    oldAudio.currentTime = 2;
    fireEvent.click(screen.getByRole("button", { name: "重试高质量语音" }));
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    expect(voiceApi.requestReading).toHaveBeenLastCalledWith(expect.objectContaining({ force_retry: true }), expect.any(AbortSignal));
    expect(document.querySelector("audio")).toBe(oldAudio);
    expect(oldAudio.currentTime).toBe(2);

    await act(async () => completion.resolve(assembled
      ? { job_id: 19, status: "ready", audio_url: "/regenerated-chapter.mp3", segments: segments.map(segment => ({ ...segment, asset_id: 3, audio_url: "/regenerated-chapter.mp3" })) } as never
      : { job_id: 19, status: "ready", segments: [sceneSegments[0], { ...sceneSegments[1], status: "ready", asset_id: 3, audio_url: "/regenerated-second.mp3" }] } as never));

    const replacement = document.querySelector("audio")!;
    expect(replacement).toHaveAttribute("src", assembled ? "/regenerated-chapter.mp3" : "/regenerated-second.mp3");
    Object.defineProperty(replacement, "duration", { configurable: true, value: assembled ? 9 : 5 });
    fireEvent.loadedMetadata(replacement);
    expect(replacement.currentTime).toBe(assembled ? 6 : 2);
    expect(screen.getByText("第 2 段")).toBeInTheDocument();
    fireEvent.playing(replacement);
    fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
    expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({ game_id: 42, day_index: 7, text_hash: "chapter-text-hash", paragraph_index: 1, position_ms: 2000 }));
  });

  it("keeps live scene time instead of a stale bookmark when a retry response is lost", async () => {
    const bookmark = { paragraph_index: 1, position_ms: 1500 };
    const scenes = segments.map((segment, i) => ({
      ...segment, status: i ? "failed" : "ready", start_ms: 0, end_ms: segment.duration_ms, audio_url: `/scene-${i}.mp3`,
    }));
    voiceApi.requestReading
      .mockResolvedValueOnce({ job_id: 19, status: "failed", segments: scenes, progress: bookmark } as never)
      .mockRejectedValueOnce(new DOMException("timeout", "AbortError"))
      .mockResolvedValueOnce({ job_id: 19, status: "ready", segments, audio_url: segments[0].audio_url, progress: bookmark } as never);
    renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).toHaveAttribute("src", "/scene-1.mp3"));
    const player = document.querySelector("audio")!;
    fireEvent.loadedMetadata(player);
    fireEvent.playing(player);
    player.currentTime = 2;
    fireEvent.timeUpdate(player);
    for (let i = 0; i < 2; i++) {
      fireEvent.click(await screen.findByRole("button", { name: "重试高质量语音" }));
    }
    await waitFor(() => expect(document.querySelector("audio")).toHaveAttribute("src", segments[0].audio_url));
    const chapter = document.querySelector("audio")!;
    fireEvent.loadedMetadata(chapter);
    expect(chapter.currentTime).toBe(6);
    expect(voiceApi.requestReading.mock.calls.map(([r]) => r.include_progress)).toEqual([true, false, false]);
  });

  it("aborts polling on voice change and ignores the old response", async () => {
    const old = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    voiceApi.getJob.mockReturnValueOnce(old.promise);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    const signal = (voiceApi.getJob.mock.calls[0] as unknown as [number, AbortSignal])[1];
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("button", { name: "查看全部中文音色" }));
    fireEvent.click(screen.getByRole("button", { name: "使用推荐音色：青涩青年音色" }));
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(2));
    expect(signal?.aborted).toBe(true);
    // The new request can still be queued with no player mounted. Complete
    // the new voice first so an old response would overwrite a real source.
    const activeSource = segments[0].audio_url;
    await waitFor(() => expect(document.querySelector("audio")).toHaveAttribute("src", activeSource));
    await act(async () => { old.resolve({ job_id: 19, status: "ready", segments: [{ ...segments[0], audio_url: "/obsolete.mp3" }] } as never); });
    expect(document.querySelector("audio")).toHaveAttribute("src", activeSource);
    expect(document.querySelector('audio[src="/obsolete.mp3"]')).toBeNull();
  });

  it.each([0, 1])("keeps coherent chapter cues when a mixed retry completes with paragraph %s active", async (paragraphIndex) => {
    const completion = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    const oldScenes = [
      { ...segments[0], audio_url: "/old-first.mp3" },
      { ...segments[1], start_ms: 0, end_ms: 5000, audio_url: "/old-second.mp3" },
    ];
    voiceApi.getProgress.mockResolvedValueOnce({ paragraph_index: paragraphIndex, position_ms: 0 } as never);
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed", segments: oldScenes } as never);
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "processing", segments: [oldScenes[0], { ...oldScenes[1], audio_url: "/new-second.mp3", asset_id: 3 }] } as never);
    voiceApi.getJob.mockReturnValueOnce(completion.promise);
    renderExperience();
    const original = await waitFor(() => {
      expect(document.querySelector("audio")).toHaveAttribute("src", paragraphIndex === 0 ? "/old-first.mp3" : "/old-second.mp3");
      return document.querySelector("audio")!;
    });
    Object.defineProperty(original, "duration", { configurable: true, value: paragraphIndex === 0 ? 4 : 5 });
    fireEvent.loadedMetadata(original);
    fireEvent.playing(original);
    original.currentTime = 2;
    fireEvent.click(screen.getByRole("button", { name: "重试高质量语音" }));
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());
    const partial = document.querySelector("audio")!;
    expect(partial).toHaveAttribute("src", paragraphIndex === 0 ? "/old-first.mp3" : "/new-second.mp3");
    if (paragraphIndex === 1) {
      Object.defineProperty(partial, "duration", { configurable: true, value: 5 });
      fireEvent.loadedMetadata(partial);
      fireEvent.playing(partial);
    }
    expect(partial.currentTime).toBe(2);

    await act(async () => completion.resolve({ job_id: 19, status: "ready", audio_url: "/chapter.mp3", segments: segments.map(segment => ({ ...segment, audio_url: "/chapter.mp3", asset_id: 4 })) } as never));
    const chapter = document.querySelector("audio")!;
    expect(chapter).toHaveAttribute("src", "/chapter.mp3");
    Object.defineProperty(chapter, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(chapter);
    expect(document.querySelector("audio")).toBe(chapter);
    expect(chapter.currentTime).toBe(paragraphIndex === 0 ? 2 : 6);
    expect(screen.getByText(`第 ${paragraphIndex + 1} 段`)).toBeInTheDocument();
    fireEvent.playing(chapter);
    chapter.currentTime = paragraphIndex === 0 ? 4.5 : 6.5;
    fireEvent.timeUpdate(chapter);
    expect(document.querySelector("audio")).toBe(chapter);
    expect(screen.getByText("第 2 段")).toBeInTheDocument();
    expect(screen.getByRole("slider")).toHaveValue(paragraphIndex === 0 ? "4500" : "6500");
    fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
    await act(async () => {});
    expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({ paragraph_index: 1, position_ms: paragraphIndex === 0 ? 500 : 2500 }));
  });

  it.each([
    { intent: "selection", localMs: 0, bufferedMetadata: false },
    { intent: "seek", localMs: 2000, bufferedMetadata: false },
    { intent: "recovery", localMs: 2500, bufferedMetadata: false },
    { intent: "selection", localMs: 0, bufferedMetadata: true },
    { intent: "seek", localMs: 2000, bufferedMetadata: true },
    { intent: "recovery", localMs: 2500, bufferedMetadata: true },
  ])("rebases pending scene $intent onto replacement chapter cues (bufferedMetadata=$bufferedMetadata)", async ({ intent, localMs, bufferedMetadata }) => {
    jest.useFakeTimers();
    const completion = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    const scenes = [
      { ...segments[0], audio_url: "/first.mp3" },
      { ...segments[1], start_ms: 0, end_ms: 5000, audio_url: "/second.mp3" },
    ];
    voiceApi.getProgress.mockResolvedValueOnce({ paragraph_index: intent === "recovery" ? 1 : 0, position_ms: 0 } as never);
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed", segments: scenes } as never);
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "processing", segments: scenes } as never);
    voiceApi.getJob.mockReturnValueOnce(completion.promise);
    renderExperience();
    const original = await waitFor(() => {
      expect(document.querySelector("audio")).toHaveAttribute("src", intent === "recovery" ? "/second.mp3" : "/first.mp3");
      return document.querySelector("audio")!;
    });
    Object.defineProperty(original, "duration", { configurable: true, value: intent === "recovery" ? 5 : 4 });
    fireEvent.loadedMetadata(original);
    original.currentTime = intent === "recovery" ? 2.5 : 1;
    fireEvent.playing(original);
    fireEvent.click(screen.getByRole("button", { name: "重试高质量语音" }));
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalled());

    if (intent === "selection") {
      fireEvent.click(screen.getByRole("button", { name: "第二段故事。" }));
    } else if (intent === "seek") {
      fireEvent.change(screen.getByRole("slider"), { target: { value: "6000" } });
    } else {
      fireEvent.stalled(original);
      await act(async () => { await jest.advanceTimersByTimeAsync(8000); });
      expect(load).toHaveBeenCalledTimes(1);
      original.currentTime = 0;
    }
    expect(document.querySelector("audio")).toHaveAttribute("src", "/second.mp3");
    if (bufferedMetadata) {
      jest.spyOn(HTMLMediaElement.prototype, "readyState", "get").mockReturnValue(HTMLMediaElement.HAVE_METADATA);
      jest.spyOn(HTMLMediaElement.prototype, "duration", "get").mockReturnValue(9);
    }
    await act(async () => completion.resolve({ job_id: 19, status: "ready", audio_url: "/chapter.mp3", segments: segments.map(segment => ({ ...segment, audio_url: "/chapter.mp3", asset_id: 3 })) } as never));
    const chapter = document.querySelector("audio")!;
    expect(chapter).toHaveAttribute("src", "/chapter.mp3");
    if (!bufferedMetadata) {
      Object.defineProperty(chapter, "duration", { configurable: true, value: 9 });
      fireEvent.loadedMetadata(chapter);
    }
    expect(chapter.currentTime).toBe((4000 + localMs) / 1000);
    expect(screen.getByText("第 2 段")).toBeInTheDocument();
    expect(screen.getByRole("slider")).toHaveValue(String(4000 + localMs));
    fireEvent.playing(chapter);
    fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
    await act(async () => {});
    expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({ game_id: 42, day_index: 7, text_hash: "chapter-text-hash", paragraph_index: 1, position_ms: localMs }));
  });

  it("coalesces progress while a write is in flight and does not interrupt playback on failure", async () => {
    jest.spyOn(console, "warn").mockImplementation();
    const write = deferred<Awaited<ReturnType<typeof api.voice_reading.updateProgress>>>();
    voiceApi.updateProgress.mockReturnValueOnce(write.promise);
    renderExperience();
    const audio = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    fireEvent.playing(audio);
    audio.currentTime = 1;
    fireEvent.timeUpdate(audio);
    fireEvent.change(screen.getByRole("slider"), { target: { value: "2000" } });
    fireEvent.change(screen.getByRole("slider"), { target: { value: "3000" } });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    await act(async () => { write.reject(new Error("store busy")); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
    expect(voiceApi.updateProgress.mock.calls[1][0]).toMatchObject({ position_ms: 3000 });
    expect(document.querySelector("audio")).toBe(audio);
    expect(screen.queryByText("这一章暂时无法朗读")).not.toBeInTheDocument();
  });

  it.each(["paused", "completed"])("recovers the final %s progress snapshot after Retry-After without another media event", async (ending) => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    voiceApi.updateProgress.mockRejectedValueOnce(Object.assign(new Error("busy"), { status: 503, code: "progress_store_busy", retryAfterMs: 12_000 }));
    renderExperience();
    const audio = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    fireEvent.playing(audio);
    audio.currentTime = 2;
    if (ending === "paused") fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
    else fireEvent.ended(audio);
    await act(async () => { await jest.advanceTimersByTimeAsync(11_999); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    await act(async () => { await jest.advanceTimersByTimeAsync(1); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
    expect(voiceApi.updateProgress.mock.calls[1][0]).toEqual({
      game_id: 42, day_index: 7, story_date: "2026-08-15", text_hash: "chapter-text-hash", voice_id: "female-shaonv", speed: 1,
      paragraph_index: ending === "paused" ? 0 : 1,
      position_ms: ending === "paused" ? 2000 : 5000,
      completed: ending === "completed",
    });
    expect(document.querySelector("audio")).toBe(audio);
    expect(play).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("浏览器语音")).not.toBeInTheDocument();
    await act(async () => { await jest.advanceTimersByTimeAsync(60_000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
  });

  it("does not let a late timeupdate overwrite a completed chapter", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    fireEvent.playing(audio);
    fireEvent.ended(audio);
    await act(async () => { await jest.advanceTimersByTimeAsync(5500); });
    audio.currentTime = 8.94;
    fireEvent.timeUpdate(audio);
    await act(async () => { await jest.advanceTimersByTimeAsync(100); });
    expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({
      paragraph_index: 1, position_ms: 5000, completed: true,
    }));
  });

  it.each([502, 504, 401, "network", "timeout"])("retries a completed position only on transient failures (%s)", async status => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    voiceApi.updateProgress.mockRejectedValueOnce(status === "network" ? new TypeError("offline")
      : status === "timeout" ? new DOMException("timeout", "AbortError") : Object.assign(new Error("gateway"), { status }));
    const view = renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    fireEvent.playing(audio);
    fireEvent.ended(audio);
    view.unmount();
    await act(async () => { await jest.advanceTimersByTimeAsync(10000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(status === 401 ? 1 : 2);
    expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({
      paragraph_index: 1, position_ms: 5000, completed: true,
    }));
  });

  it.each(["pending", "in flight"])("gives completion its own bounded retries if a checkpoint is %s", async phase => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    const checkpoint = deferred<Awaited<ReturnType<typeof voiceApi.updateProgress>>>();
    const gateway = Object.assign(new Error("gateway"), { status: 502 });
    voiceApi.updateProgress.mockRejectedValue(gateway)
      .mockRejectedValueOnce(gateway).mockRejectedValueOnce(gateway).mockReturnValueOnce(checkpoint.promise);
    const view = renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    fireEvent.playing(audio);
    audio.currentTime = 1;
    fireEvent.timeUpdate(audio);
    await act(async () => { await jest.advanceTimersByTimeAsync(3000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(3);
    if (phase === "pending") await act(async () => checkpoint.reject(gateway));
    fireEvent.ended(audio);
    view.unmount();
    if (phase === "in flight") await act(async () => checkpoint.reject(gateway));
    await act(async () => { await jest.advanceTimersByTimeAsync(3999); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(3);
    await act(async () => { await jest.advanceTimersByTimeAsync(60_000); });
    const completions = voiceApi.updateProgress.mock.calls.filter(([body]) => body.completed);
    expect(completions).toHaveLength(4);
    expect(completions.every(([body]) => body.position_ms === 5000)).toBe(true);
  });

  it("retries only the newest queued progress while keeping one write in flight", async () => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    const firstWrite = deferred<Awaited<ReturnType<typeof api.voice_reading.updateProgress>>>();
    const retryWrite = deferred<Awaited<ReturnType<typeof api.voice_reading.updateProgress>>>();
    voiceApi.updateProgress.mockReturnValueOnce(firstWrite.promise).mockReturnValueOnce(retryWrite.promise);
    renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.change(screen.getByRole("slider"), { target: { value: "1000" } });
    fireEvent.change(screen.getByRole("slider"), { target: { value: "2000" } });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    await act(async () => firstWrite.reject(Object.assign(new Error("busy"), { status: 503, code: "progress_store_busy", retryAfterMs: 2000 })));
    await act(async () => { await jest.advanceTimersByTimeAsync(1000); });
    fireEvent.change(screen.getByRole("slider"), { target: { value: "3000" } });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    await act(async () => { await jest.advanceTimersByTimeAsync(1000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
    expect(voiceApi.updateProgress.mock.calls[1][0]).toMatchObject({ position_ms: 3000 });
    fireEvent.change(screen.getByRole("slider"), { target: { value: "4000" } });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
    await act(async () => retryWrite.resolve({} as never));
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(3);
    expect(voiceApi.updateProgress.mock.calls[2][0]).toMatchObject({ paragraph_index: 1, position_ms: 0 });
  });

  it("bounds repeated busy progress retries and accepts a later fresh snapshot", async () => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    voiceApi.updateProgress.mockRejectedValue(Object.assign(new Error("busy"), { status: 503, code: "progress_store_busy" }));
    renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.change(screen.getByRole("slider"), { target: { value: "1000" } });
    await act(async () => { await jest.advanceTimersByTimeAsync(60_000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(4);
    await act(async () => { await jest.advanceTimersByTimeAsync(60_000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(4);
    voiceApi.updateProgress.mockResolvedValue({} as never);
    fireEvent.change(screen.getByRole("slider"), { target: { value: "3000" } });
    await act(async () => {});
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(5);
    expect(voiceApi.updateProgress.mock.calls[4][0]).toMatchObject({ position_ms: 3000 });
  });

  it.each(["unmount", "story change"])("cancels delayed progress retries on %s", async (change) => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    voiceApi.updateProgress.mockRejectedValueOnce(Object.assign(new Error("busy"), { status: 503, code: "progress_store_busy", retryAfterMs: 2000 }));
    const view = renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.change(screen.getByRole("slider"), { target: { value: "1000" } });
    await act(async () => { await jest.advanceTimersByTimeAsync(1000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    if (change === "unmount") view.unmount();
    else view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }} storyText="新的一天。" options={[]} onSelectChoice={jest.fn()} />);
    await act(async () => { await jest.advanceTimersByTimeAsync(60_000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    if (change === "story change") {
      fireEvent.change(screen.getByRole("slider"), { target: { value: "2000" } });
      await act(async () => {});
      expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
      expect(voiceApi.updateProgress.mock.calls[1][0]).toMatchObject({ day_index: 8, position_ms: 2000 });
    }
  });

  it("discards old queued progress after identity changes while an old write is unresolved", async () => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    const oldWrite = deferred<Awaited<ReturnType<typeof api.voice_reading.updateProgress>>>();
    voiceApi.updateProgress.mockReturnValueOnce(oldWrite.promise);
    const view = renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.change(screen.getByRole("slider"), { target: { value: "1000" } });
    fireEvent.change(screen.getByRole("slider"), { target: { value: "3000" } });
    view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }} storyText="新的一天。" options={[]} onSelectChoice={jest.fn()} />);
    await act(async () => {});
    await act(async () => oldWrite.reject(Object.assign(new Error("busy"), { status: 503, code: "progress_store_busy", retryAfterMs: 2000 })));
    await act(async () => { await jest.advanceTimersByTimeAsync(60_000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    fireEvent.change(screen.getByRole("slider"), { target: { value: "2000" } });
    await act(async () => {});
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
    expect(voiceApi.updateProgress.mock.calls[1][0]).toMatchObject({ day_index: 8, position_ms: 2000 });
  });

  it.each(["loading", "seek reset"])("keeps the pending cue when choosing during a reconnect (%s)", async phase => {
    jest.useFakeTimers();
    const view = renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    fireEvent.loadedMetadata(audio);
    fireEvent.playing(audio);
    audio.currentTime = 5.25;
    fireEvent.timeUpdate(audio);
    fireEvent.waiting(audio);
    await act(async () => { await jest.advanceTimersByTimeAsync(8000); });
    expect(load).toHaveBeenCalledTimes(1);
    audio.currentTime = 0;
    if (phase === "seek reset") {
      fireEvent.loadedMetadata(audio);
      expect(audio.currentTime).toBe(5.25);
      audio.currentTime = 0;
    }
    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    view.unmount();
    await act(async () => {});
    expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({
      paragraph_index: 1, position_ms: 1250, completed: false,
    }));
  });

  it("finishes a bounded final-choice progress retry after immediate unmount", async () => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    const finalWrite = deferred<Awaited<ReturnType<typeof api.voice_reading.updateProgress>>>();
    voiceApi.updateProgress.mockReturnValueOnce(finalWrite.promise);
    const view = renderExperience();
    const audio = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    audio.currentTime = 2;
    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    view.unmount();
    await act(async () => finalWrite.reject(Object.assign(new Error("busy"), { status: 503, code: "progress_store_busy", retryAfterMs: 2000 })));
    await act(async () => { await jest.advanceTimersByTimeAsync(1999); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    await act(async () => { await jest.advanceTimersByTimeAsync(1); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
    expect(voiceApi.updateProgress.mock.calls[1][0]).toMatchObject({ day_index: 7, text_hash: "chapter-text-hash", position_ms: 2000 });
    await act(async () => { await jest.advanceTimersByTimeAsync(60_000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
  });

  it("lets a remounted listener supersede an older retained choice snapshot for the same story", async () => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    voiceApi.updateProgress.mockRejectedValueOnce(Object.assign(new Error("busy"), { status: 503, code: "progress_store_busy", retryAfterMs: 2000 }));
    const view = renderExperience();
    const audio = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    audio.currentTime = 1;
    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    view.unmount();
    await act(async () => { await jest.advanceTimersByTimeAsync(1000); });
    renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.change(screen.getByRole("slider"), { target: { value: "3000" } });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(1);
    await act(async () => { await jest.advanceTimersByTimeAsync(2000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
    expect(voiceApi.updateProgress.mock.calls[1][0]).toMatchObject({ day_index: 7, position_ms: 3000 });
    await act(async () => { await jest.advanceTimersByTimeAsync(60_000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
  });

  it("keeps a retained choice snapshot independent from another story session", async () => {
    jest.useFakeTimers();
    jest.spyOn(console, "warn").mockImplementation();
    voiceApi.updateProgress.mockRejectedValueOnce(Object.assign(new Error("busy"), { status: 503, code: "progress_store_busy", retryAfterMs: 2000 }));
    const oldView = renderExperience();
    const oldAudio = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    oldAudio.currentTime = 1;
    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    oldView.unmount();
    await act(async () => { await jest.advanceTimersByTimeAsync(1000); });
    const nextView = render(<StoryListeningExperience context={{ ...context, day_index: 8 }} storyText="新的一天。" options={[]} onSelectChoice={jest.fn()} />);
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.change(screen.getByRole("slider"), { target: { value: "3000" } });
    await act(async () => {});
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2);
    expect(voiceApi.updateProgress.mock.calls[1][0]).toMatchObject({ day_index: 8, position_ms: 3000 });
    nextView.unmount();
    await act(async () => { await jest.advanceTimersByTimeAsync(2000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(3);
    expect(voiceApi.updateProgress.mock.calls[2][0]).toMatchObject({ day_index: 7, position_ms: 1000 });
    await act(async () => { await jest.advanceTimersByTimeAsync(60_000); });
    expect(voiceApi.updateProgress).toHaveBeenCalledTimes(3);
  });

  it("lets the listener start from a selected paragraph", async () => {
    renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    const secondParagraph = await screen.findByRole("button", {
      name: "第二段故事。",
    });

    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "readyState", { configurable: true, value: HTMLMediaElement.HAVE_METADATA });
    play.mockClear();
    fireEvent.click(secondParagraph);
    expect(audio.currentTime).toBe(4);
    expect(play).toHaveBeenCalledTimes(1);

    expect(secondParagraph).toHaveAttribute("aria-current", "true");
    await waitFor(() => expect(play).toHaveBeenCalled());
  });

  it("keeps a tap made while saved progress is in flight even with autoplay disabled", async () => {
    const progress = deferred<Awaited<ReturnType<typeof voiceApi.getProgress>>>();
    voiceApi.getProgress.mockReturnValueOnce(progress.promise);
    const settings = await voiceApi.getSettings();
    voiceApi.getSettings.mockResolvedValueOnce({ ...settings, auto_read_enabled: false });
    renderExperience();
    await waitFor(() => expect(voiceApi.getProgress).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: "第二段故事。" }));
    await act(async () => progress.resolve({ paragraph_index: 0, position_ms: 1250 } as never));
    const audio = await waitFor(() => {
      expect(document.querySelector("audio")).not.toBeNull();
      return document.querySelector("audio")!;
    });
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(4);
    expect(play).toHaveBeenCalled();
  });

  it("keeps a tap on a queued paragraph while the first autoplay request is still pending", async () => {
    const firstPlay = deferred<void>();
    const next = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
    const first = { ...segments[0], audio_url: "/first.mp3" };
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "processing",
      segments: [first, { ...segments[1], status: "queued", audio_url: null }] } as never);
    voiceApi.getJob.mockReturnValueOnce(next.promise);
    play.mockReturnValueOnce(firstPlay.promise);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    play.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "第二段故事。" }));
    const allowed = new Set(play.mock.instances);
    play.mockClear();
    await act(async () => firstPlay.reject(new DOMException("Tap required", "NotAllowedError")));
    await act(async () => next.resolve({ job_id: 19, status: "ready",
      segments: [first, { ...segments[1], audio_url: "/second.mp3" }] } as never));
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    expect(play.mock.instances[0]).toHaveAttribute("src", "/second.mp3");
    expect(allowed.has(play.mock.instances[0])).toBe(true);
  });

  it("cancels an old queue advance when a reader taps the first paragraph again", async () => {
    const next = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    const first = { ...segments[0], audio_url: "/first.mp3" };
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "processing",
      segments: [first, { ...segments[1], status: "queued", audio_url: null }] } as never);
    voiceApi.getJob.mockReturnValueOnce(next.promise);
    renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "readyState", { configurable: true, value: HTMLMediaElement.HAVE_METADATA });
    fireEvent.ended(audio);
    play.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "第一段故事。" }));
    expect(play).toHaveBeenCalledTimes(1);
    await act(async () => next.resolve({ job_id: 19, status: "ready",
      segments: [first, { ...segments[1], audio_url: "/second.mp3" }] } as never));
    expect(document.querySelector("audio")).toBe(audio);
    expect(screen.getByText("第 1 段")).toBeVisible();
  });

  it("does not mistake a restored clock for audible playback while play is pending", async () => {
    jest.useFakeTimers();
    voiceApi.getProgress.mockResolvedValueOnce({ paragraph_index: 1, position_ms: 500 } as never);
    play.mockImplementationOnce(() => new Promise(() => {}));
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(4.5);
    fireEvent.timeUpdate(audio);
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(load).toHaveBeenCalledTimes(1);
    audio.currentTime = 0;
    fireEvent.timeUpdate(audio);
    expect(screen.getByText("第 2 段")).toBeVisible();
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(4.5);
  });

  it("recovers when the source already failed before the player effect ran", async () => {
    jest.useFakeTimers();
    const proto = HTMLAudioElement.prototype;
    const old = Object.getOwnPropertyDescriptor(proto, "error");
    Object.defineProperty(proto, "error", { configurable: true, value: { code: 2 } });
    try {
      renderExperience();
      await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
      expect(play).not.toHaveBeenCalled();
    } finally {
      if (old) Object.defineProperty(proto, "error", old);
      else Reflect.deleteProperty(proto, "error");
    }
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(load).toHaveBeenCalledTimes(1);
    fireEvent.canPlay(document.querySelector("audio")!);
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("actively restarts a failed preload without waiting for canplay and keeps the requested cue", async () => {
    jest.useFakeTimers();
    voiceApi.getProgress.mockResolvedValueOnce({ paragraph_index: 1, position_ms: 500 } as never);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "error", { configurable: true, value: { code: 2 } });
    fireEvent.error(audio);
    // A zero-time reset before metadata must not switch paragraphs or
    // invalidate the recovery deadline for the saved paragraph.
    fireEvent.timeUpdate(audio);
    expect(screen.getByText("第 2 段")).toBeVisible();
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(load).toHaveBeenCalledTimes(1);
    expect(play).toHaveBeenCalledTimes(2);
    expect(load.mock.invocationCallOrder[0]).toBeLessThan(play.mock.invocationCallOrder[1]);
    Object.defineProperty(audio, "error", { configurable: true, value: null });
    Object.defineProperty(audio, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(audio);
    fireEvent.canPlay(audio);
    expect(audio.currentTime).toBe(4.5);
    expect(play).toHaveBeenCalledTimes(2);
    fireEvent.playing(audio);
    expect(screen.getByRole("button", { name: "暂停朗读" })).toBeEnabled();
  });

  it.each(["ready", "delayed", "all identical"])("restarts a repeated scene URL on its own local clock (%s)", async mode => {
    const storyText = "咚。\n\n咚。\n\n" + (mode === "all identical" ? "咚。" : "门开了。");
    const scenes = [0, 1, 2].map(index => ({
      ...segments[0], paragraph_index: index,
      audio_url: index === 2 && mode !== "all identical" ? "/door.mp3" : "/knock.mp3",
    }));
    const job = { job_id: 19, status: "failed", segments: scenes };
    const next = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
    voiceApi.requestReading.mockResolvedValueOnce((mode !== "delayed" ? job : {
      ...job, status: "processing", segments: scenes.map((scene, index) =>
        index ? { ...scene, status: "queued", audio_url: null } : scene),
    }) as never);
    if (mode === "delayed") voiceApi.getJob.mockReturnValueOnce(next.promise);
    renderExperience(jest.fn(), { storyText, context: { ...context, text: storyText } });
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "readyState", { value: HTMLMediaElement.HAVE_ENOUGH_DATA });
    fireEvent.loadedMetadata(audio);
    fireEvent.playing(audio);
    audio.currentTime = 4;
    fireEvent.ended(audio);
    if (mode === "delayed") {
      expect(play).toHaveBeenCalledTimes(1);
      await act(async () => next.resolve(job as never));
    }
    expect(play.mock.instances).toEqual([audio, audio]);
    expect(audio.currentTime).toBe(0);
    expect(screen.getByText("第 2 段")).toBeVisible();
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.playing(audio);
    fireEvent.ended(audio);
    expect(play).toHaveBeenCalledTimes(3);
    expect(screen.getByText("第 3 段")).toBeVisible();
  });

  function markFirstSceneBuffered(audio: HTMLAudioElement) {
    Object.defineProperties(audio, {
      duration: { value: 4 },
      buffered: { value: { length: 1, start: () => 0, end: () => 4 } },
    });
  }

  it.each([
    "playing", "reconnecting", "seek dropped before pause", "seek dropped after pause", "partial support",
  ])("honors headset pause and releases media controls (%s)", async phase => {
    jest.useFakeTimers();
    const session = Object.getOwnPropertyDescriptor(navigator, "mediaSession");
    const handlers = new Map<string, (() => void) | null>();
    Object.defineProperty(navigator, "mediaSession", { configurable: true, value: {
      setActionHandler: (key: string, handler: (() => void) | null) => {
        if (phase === "partial support" && key === "play") throw new TypeError("Unsupported action");
        handlers.set(key, handler);
      },
    } });
    try {
      voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed",
        segments: segments.map((segment, index) => ({ ...segment, audio_url: `/scene-${index}.mp3` })),
      } as never);
      const { unmount } = renderExperience();
      await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
      const audio = document.querySelector("audio")!;
      Object.defineProperty(audio, "readyState", { value: HTMLMediaElement.HAVE_FUTURE_DATA });
      fireEvent.loadedMetadata(audio);
      markFirstSceneBuffered(audio);
      // The mocked play() does not change jsdom's paused flag. This case
      // starts with a running clock, before the headset actually pauses it.
      Object.defineProperty(audio, "paused", { configurable: true, value: false });
      fireEvent.playing(audio);
      const next = document.querySelectorAll("audio")[1];
      fireEvent.playing(next);
      expect(handlers.get("pause")).toEqual(expect.any(Function));
      audio.currentTime = 1.25;
      const pending = deferred<void>();
      const droppedSeek = phase.startsWith("seek dropped");
      const reconnecting = phase === "reconnecting" || droppedSeek;
      if (reconnecting) {
        play.mockImplementationOnce(() => pending.promise);
        await act(async () => { jest.advanceTimersByTime(8000); });
        expect(load).toHaveBeenCalledTimes(1);
        expect(play).toHaveBeenCalledTimes(2);
        audio.currentTime = 0; // load() resets the clock before metadata.
        if (droppedSeek) {
          fireEvent.loadedMetadata(audio);
          expect(audio.currentTime).toBe(1.25);
          if (phase === "seek dropped before pause") audio.currentTime = 0;
        }
      }
      act(() => { handlers.get("pause")?.(); });
      expect(pause.mock.instances.at(-1)).toBe(audio);
      Object.defineProperty(audio, "paused", { value: true });
      if (reconnecting) {
        await act(async () => pending.resolve());
        if (!droppedSeek) fireEvent.loadedMetadata(audio);
        else {
          if (phase === "seek dropped after pause") audio.currentTime = 0;
          fireEvent.timeUpdate(audio);
          fireEvent.seeked(audio);
        }
        fireEvent.canPlay(audio);
        fireEvent.playing(audio);
        fireEvent.ended(audio);
        expect(document.querySelector('audio[data-active="true"]')).toBe(audio);
        expect(audio.currentTime).toBe(1.25);
      }
      expect(screen.getByText("已暂停")).toBeVisible();
      await act(async () => { jest.advanceTimersByTime(10000); });
      expect(play).toHaveBeenCalledTimes(reconnecting ? 2 : 1);
      expect(load).toHaveBeenCalledTimes(reconnecting ? 1 : 0);
      expect(document.querySelectorAll("audio")[1]).toBe(next);
      expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({ position_ms: 1250 }));
      if (phase === "partial support") fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
      else act(() => { handlers.get("play")?.(); });
      expect(play).toHaveBeenCalledTimes(reconnecting ? 3 : 2);
      unmount();
      expect(handlers.get("pause")).toBeNull();
      if (phase !== "partial support") expect(handlers.get("play")).toBeNull();
    } finally {
      if (session) Object.defineProperty(navigator, "mediaSession", session);
      else Reflect.deleteProperty(navigator, "mediaSession");
    }
  });

  it.each([false, true])("yields to a playing story video without reclaiming the audio (muted=%s)", async muted => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "readyState", { value: HTMLMediaElement.HAVE_FUTURE_DATA });
    Object.defineProperty(audio, "paused", { configurable: true, value: false });
    fireEvent.playing(audio);
    audio.currentTime = 0.24;
    const video = render(<video controls muted={muted} />).container.querySelector("video")!;
    Object.defineProperty(video, "paused", { value: false });
    if (!muted) Object.defineProperty(audio, "paused", { value: true });
    fireEvent.playing(video);
    await act(async () => { jest.advanceTimersByTime(muted ? 2_000 : 10_000); });
    expect(play).toHaveBeenCalledTimes(1);
    expect(load).not.toHaveBeenCalled();
    expect(screen.getByText(muted ? "朗读中" : "已暂停")).toBeVisible();
    if (!muted) expect(pause.mock.instances.at(-1)).toBe(audio);
  });

  it("protects an under-buffered scene and keeps the next element through a reconnect", async () => {
    jest.useFakeTimers();
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed",
      segments: segments.map((segment, index) => ({ ...segment, audio_url: `/scene-${index}.mp3` })),
    } as never);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    let end = 0.4;
    Object.defineProperties(audio, {
      readyState: { value: HTMLMediaElement.HAVE_CURRENT_DATA },
      duration: { value: 30 },
      buffered: { value: { length: 2, start: (i: number) => i ? 25 : 0, end: (i: number) => i ? 30 : end } },
    });
    fireEvent.playing(audio);
    expect(document.querySelectorAll("audio")).toHaveLength(1);
    audio.currentTime = 0.3;
    fireEvent.timeUpdate(audio);
    expect(document.querySelectorAll("audio")).toHaveLength(1);
    end = 9;
    fireEvent.progress(audio);
    const next = document.querySelectorAll("audio")[1];
    expect(next).toHaveAttribute("src", "/scene-1.mp3");
    audio.currentTime = end;
    fireEvent.timeUpdate(audio);
    fireEvent.waiting(audio);
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(load).toHaveBeenCalledTimes(1);
    expect(document.querySelectorAll("audio")[1]).toBe(next);
    fireEvent.playing(audio);
    expect(document.querySelectorAll("audio")[1]).toBe(next);
  });

  it("waits for a new buffer when returning to a previously preloaded paragraph", async () => {
    const storyText = "开门。\n\n进屋。\n\n关门。";
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed",
      segments: [0, 1, 2].map(index => ({ ...segments[0], paragraph_index: index, audio_url: `/scene-${index}.mp3` })),
    } as never);
    renderExperience(jest.fn(), { storyText, context: { ...context, text: storyText } });
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const first = document.querySelector("audio")!;
    markFirstSceneBuffered(first);
    fireEvent.playing(first);
    expect(document.querySelectorAll("audio")).toHaveLength(2);
    fireEvent.click(screen.getByRole("button", { name: "关门。" }));
    expect(document.querySelector("audio")).toHaveAttribute("src", "/scene-2.mp3");
    fireEvent.click(screen.getByRole("button", { name: "开门。" }));
    const restarted = document.querySelector("audio")!;
    expect(restarted).not.toBe(first);
    expect(document.querySelectorAll("audio")).toHaveLength(1);
    markFirstSceneBuffered(restarted);
    fireEvent.playing(restarted);
    expect(document.querySelectorAll("audio")).toHaveLength(2);
  });

  it("rechecks remaining buffer when the next URL arrives late", async () => {
    const completion = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
    const first = { ...segments[0], audio_url: "/first.mp3", duration_ms: 30000, end_ms: 30000 };
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "processing",
      segments: [first, { ...segments[1], audio_url: null, status: "queued" }],
    } as never);
    voiceApi.getJob.mockReturnValueOnce(completion.promise);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    let end = 10;
    Object.defineProperties(audio, {
      duration: { value: 30 },
      buffered: { value: { length: 1, start: () => 0, end: () => end } },
    });
    audio.currentTime = 1;
    fireEvent.playing(audio);
    audio.currentTime = 10;
    fireEvent.waiting(audio);
    await act(async () => completion.resolve({ job_id: 19, status: "failed",
      segments: [first, { ...segments[1], audio_url: "/second.mp3" }],
    } as never));
    expect(document.querySelectorAll("audio")).toHaveLength(1);
    end = 20;
    fireEvent.progress(audio);
    expect(document.querySelectorAll("audio")[1]).toHaveAttribute("src", "/second.mp3");
  });

  it("does not skip into the next paragraph when a saved scene was longer than the final cue", async () => {
    voiceApi.getProgress.mockResolvedValueOnce({ paragraph_index: 0, position_ms: 6000, completed: false } as never);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const chapter = document.querySelector("audio")!;
    fireEvent.loadedMetadata(chapter);
    expect(chapter.currentTime).toBe(4);
    expect(screen.getByRole("slider")).toHaveValue("4000");
  });

  it("maps a retained scene to chapter time when pausing, seeking and reopening", async () => {
    const completion = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "processing",
      segments: [{ ...segments[0], audio_url: "/first.mp3", end_ms: 12000, duration_ms: 12000 },
        { ...segments[1], audio_url: null, status: "queued" }],
    } as never);
    voiceApi.getJob.mockReturnValueOnce(completion.promise);
    const view = renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const first = document.querySelector("audio")!;
    Object.defineProperties(first, { duration: { value: 12 }, readyState: { value: HTMLMediaElement.HAVE_METADATA } });
    fireEvent.playing(first);
    await act(async () => completion.resolve({ job_id: 19, status: "ready", audio_url: "/chapter.mp3",
      segments: segments.map(s => ({ ...s, audio_url: "/chapter.mp3" })),
    } as never));
    first.currentTime = 6;
    fireEvent.timeUpdate(first);
    expect(screen.getByRole("slider")).toHaveValue("2000");
    fireEvent.change(screen.getByRole("slider"), { target: { value: "3000" } });
    expect(first.currentTime).toBe(9);
    fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
    await act(async () => {});
    const saved = voiceApi.updateProgress.mock.calls.at(-1)![0];
    expect(saved).toMatchObject({ paragraph_index: 0, position_ms: 3000, completed: false });
    view.unmount();
    voiceApi.getProgress.mockResolvedValueOnce(saved as never);
    renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).toHaveAttribute("src", segments[0].audio_url));
    const chapter = document.querySelector("audio")!;
    fireEvent.loadedMetadata(chapter);
    expect(chapter.currentTime).toBe(3);
    expect(screen.getByText("第 1 段")).toBeVisible();
  });

  it("prepares the next chapter cue before the current scene ends without advancing the UI", async () => {
    const completion = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "processing",
      segments: [{ ...segments[0], audio_url: "/first.mp3", duration_ms: 5000, end_ms: 5000 }, { ...segments[1], audio_url: null, status: "queued" }],
    } as never);
    voiceApi.getJob.mockReturnValueOnce(completion.promise);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const first = document.querySelector("audio")!;
    markFirstSceneBuffered(first);
    fireEvent.playing(first);
    await act(async () => completion.resolve({ job_id: 19, status: "ready", audio_url: "/chapter.mp3",
      segments: segments.map(s => ({ ...s, audio_url: "/chapter.mp3" })),
    } as never));
    const chapter = document.querySelectorAll("audio")[1];
    expect(chapter).toHaveAttribute("src", "/chapter.mp3");
    Object.defineProperties(chapter, {
      duration: { value: 9 }, readyState: { value: HTMLMediaElement.HAVE_ENOUGH_DATA },
    });
    fireEvent.loadedMetadata(chapter);
    expect(chapter.currentTime).toBe(4);
    expect(first.currentTime).toBe(0);
    expect(play.mock.instances).toEqual([first]);
    expect(screen.getByText("第 1 段")).toBeVisible();
    expect(voiceApi.updateProgress).not.toHaveBeenCalled();
    const setTime = jest.spyOn(chapter, "currentTime", "set");
    fireEvent.ended(first);
    expect(document.querySelector("audio")).toBe(chapter);
    expect(play.mock.instances).toEqual([first, chapter]);
    expect(chapter.currentTime).toBe(4);
    expect(setTime).not.toHaveBeenCalled();
    // The earlier local scene may have a longer duration than the final cue.
    fireEvent.playing(chapter);
    chapter.currentTime = 4.25;
    fireEvent.timeUpdate(chapter);
    expect(document.querySelector("audio")).toBe(chapter);
    expect(screen.getByRole("slider")).toHaveValue("4250");
    fireEvent.change(screen.getByRole("slider"), { target: { value: "4660" } });
    expect(chapter.currentTime).toBe(4.66);
  });

  it.each(["continuous", "seek"])("only rearms a second automatic recovery for sustained playback (%s)", async mode => {
    jest.useFakeTimers();
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "ready", segments: [
      { ...segments[0], end_ms: 50000 }, { ...segments[1], start_ms: 50000, end_ms: 60000 },
    ] } as never);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperties(audio, { paused: { value: false }, duration: { value: 60 } });
    fireEvent.loadedMetadata(audio);
    fireEvent.playing(audio);
    audio.currentTime = 1;
    fireEvent.timeUpdate(audio);
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(load).toHaveBeenCalledTimes(1);
    fireEvent.loadedMetadata(audio);
    fireEvent.playing(audio);
    if (mode === "continuous") {
      for (let i = 0; i < 24; i++) {
        await act(async () => { jest.advanceTimersByTime(250); });
        audio.currentTime += 0.25;
        fireEvent.timeUpdate(audio);
      }
    } else {
      fireEvent.seeking(audio);
      audio.currentTime = 7;
      fireEvent.seeked(audio);
      fireEvent.timeUpdate(audio);
    }
    fireEvent.waiting(audio);
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(load).toHaveBeenCalledTimes(mode === "continuous" ? 2 : 1);
    await act(async () => { jest.advanceTimersByTime(16000); });
    expect(load).toHaveBeenCalledTimes(mode === "continuous" ? 2 : 1);
  });

  it("buffers only the next scene and promotes it without starting it early", async () => {
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed",
      segments: segments.map((segment, index) => ({ ...segment, audio_url: `/scene-${index}.mp3` })),
    } as never);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const first = document.querySelector("audio")!;
    markFirstSceneBuffered(first);
    fireEvent.playing(first);
    const next = document.querySelectorAll("audio")[1];
    expect(next).toHaveAttribute("src", "/scene-1.mp3");
    expect(next).toHaveAttribute("preload", "auto");
    Object.defineProperty(next, "readyState", { value: HTMLMediaElement.HAVE_ENOUGH_DATA });
    fireEvent.loadedMetadata(next);
    fireEvent.canPlay(next);
    fireEvent.timeUpdate(next);
    expect(play.mock.instances).toEqual([first]);
    expect(voiceApi.updateProgress).not.toHaveBeenCalled();
    fireEvent.ended(first);
    expect(document.querySelector('audio[data-active="true"]')).toBe(next);
    expect(play.mock.instances).toEqual([first, next]);
    expect(load).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "暂停朗读" })).toBeNull();
  });

  it.each(["starting", "playing"])("nudges a frozen buffered clock once while %s without reloading", async phase => {
    jest.useFakeTimers();
    play.mockImplementationOnce(() => new Promise(() => {}));
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "readyState", { value: HTMLMediaElement.HAVE_FUTURE_DATA });
    fireEvent.loadedMetadata(audio);
    audio.currentTime = 1.25;
    if (phase === "playing") {
      Object.defineProperty(audio, "paused", { value: false });
      fireEvent.playing(audio);
    }
    fireEvent.timeUpdate(audio);
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect(pause).toHaveBeenCalledTimes(1);
    expect(play).toHaveBeenCalledTimes(2);
    expect(audio.currentTime).toBe(1.25);
    fireEvent.playing(audio);
    await act(async () => { jest.advanceTimersByTime(4000); });
    expect(play).toHaveBeenCalledTimes(2);
    expect(load).not.toHaveBeenCalled();
    await act(async () => { jest.advanceTimersByTime(2000); });
    expect(load).toHaveBeenCalledTimes(1);
  });

  it.each([
    { phase: "interrupted", ready: HTMLMediaElement.HAVE_FUTURE_DATA, retry: true },
    { phase: "interrupted", ready: HTMLMediaElement.HAVE_CURRENT_DATA, retry: true },
    { phase: "interrupted", ready: HTMLMediaElement.HAVE_METADATA, retry: false },
    { phase: "advancing", ready: HTMLMediaElement.HAVE_FUTURE_DATA, retry: false },
    { phase: "user paused", ready: HTMLMediaElement.HAVE_FUTURE_DATA, retry: false },
    { phase: "user paused", ready: HTMLMediaElement.HAVE_CURRENT_DATA, retry: false },
  ])(
    "checks the live player after the last timeupdate ($phase, readiness $ready)", async ({ phase, ready, retry }) => {
      jest.useFakeTimers();
      renderExperience();
      await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
      const audio = document.querySelector("audio")!;
      Object.defineProperty(audio, "readyState", { configurable: true, value: HTMLMediaElement.HAVE_FUTURE_DATA });
      Object.defineProperty(audio, "paused", { configurable: true, value: false });
      fireEvent.loadedMetadata(audio);
      fireEvent.playing(audio);
      audio.currentTime = 0.2;
      fireEvent.timeUpdate(audio);
      // The final fraction of a second need not generate a new timeupdate.
      audio.currentTime = 0.24;
      if (phase === "user paused") fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
      if (phase !== "advancing") {
        Object.defineProperty(audio, "paused", { value: true });
        Object.defineProperty(audio, "readyState", { value: ready });
        fireEvent.pause(audio);
      }
      await act(async () => { jest.advanceTimersByTime(5_000); });
      expect(play.mock.instances).toEqual(retry ? [audio, audio] : [audio]);
      expect(audio.currentTime).toBe(0.24);
      expect(load).not.toHaveBeenCalled();
    },
  );

  it("does not retry an initial play still waiting for future data as an interruption", async () => {
    jest.useFakeTimers();
    play.mockImplementationOnce(() => new Promise(() => {}));
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "readyState", { value: HTMLMediaElement.HAVE_CURRENT_DATA });
    fireEvent.loadedMetadata(audio);
    await act(async () => { jest.advanceTimersByTime(5_000); });
    expect(play.mock.instances).toEqual([audio]);
    expect(load).not.toHaveBeenCalled();
  });

  it("keeps the current narration running when next-chapter autoplay is turned off during buffering", async () => {
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    fireEvent.playing(audio);
    fireEvent.waiting(audio);
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "下一章自动播放" }));
    fireEvent.playing(audio);
    expect(pause).not.toHaveBeenCalled();
  });

  it("retries a failed speculative preload on promotion without delaying the current scene", async () => {
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed",
      segments: segments.map((segment, index) => ({ ...segment, audio_url: `/scene-${index}.mp3` })),
    } as never);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const first = document.querySelector("audio")!;
    markFirstSceneBuffered(first);
    fireEvent.playing(first);
    const next = document.querySelectorAll("audio")[1];
    Object.defineProperty(next, "error", { value: { code: 2 } });
    fireEvent.error(next);
    expect(load).not.toHaveBeenCalled();
    expect(play).toHaveBeenCalledTimes(1);
    fireEvent.ended(first);
    expect(load.mock.instances).toEqual([next]);
    expect(play.mock.instances).toEqual([first, next]);
  });

  it("ignores late playing after an explicit pause even when data is buffered", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "readyState", { value: HTMLMediaElement.HAVE_FUTURE_DATA });
    fireEvent.playing(audio);
    fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
    fireEvent.playing(audio);
    await act(async () => { jest.advanceTimersByTime(10000); });
    expect(screen.getByText("已暂停")).toBeVisible();
    expect(play).toHaveBeenCalledTimes(1);
    expect(load).not.toHaveBeenCalled();
  });

  it("recovers a play request that never starts or emits a media event", async () => {
    jest.useFakeTimers();
    play.mockImplementationOnce(() => new Promise(() => {}));
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalled());
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(play).toHaveBeenCalledTimes(2);
    expect(load).toHaveBeenCalledTimes(1);
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(load).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "网络不稳定，继续朗读" })).toBeVisible();
  });

  it("opens with readable paragraphs and keeps focus on the transcript toggle", async () => {
    renderExperience();
    const toggle = await screen.findByRole("button", { name: "收起故事正文" });
    const text = document.getElementById(toggle.getAttribute("aria-controls")!)!;
    expect(text).toBeVisible();
    toggle.focus();
    fireEvent.click(toggle);
    expect(screen.getByRole("button", { name: "查看故事正文" })).toBe(toggle);
    expect(toggle).toHaveFocus();
    expect(text).not.toBeVisible();
    fireEvent.click(toggle);
    expect(text).toBeVisible();
    expect(toggle).toHaveFocus();
  });

  it("ignores automatic scrolling and cancels a pending reveal when the reader scrolls back", async () => {
    jest.useFakeTimers();
    renderExperience();
    const pane = await screen.findByRole("region", { name: "故事正文" });
    Object.defineProperties(pane, { scrollHeight: { value: 800 }, clientHeight: { value: 300 } });
    fireEvent.scroll(pane, { target: { scrollTop: 500 } });
    await act(async () => { await jest.advanceTimersByTimeAsync(500); });
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.touchStart(pane, { touches: [{ clientY: 250 }] });
    fireEvent.touchMove(pane, { touches: [{ clientY: 150 }] });
    fireEvent.scroll(pane, { target: { scrollTop: 250 } });
    await act(async () => { await jest.advanceTimersByTimeAsync(500); });
    expect(screen.queryByRole("dialog")).toBeNull();

    fireEvent.scroll(pane, { target: { scrollTop: 497 } });
    await act(async () => { await jest.advanceTimersByTimeAsync(500); });
    expect(screen.getByRole("dialog", { name: "你的选择" })).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "关闭选项" }));
    fireEvent.scroll(pane, { target: { scrollTop: 500 } });
    await act(async () => { await jest.advanceTimersByTimeAsync(500); });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("lets readers browse and return without moving playback", async () => {
    renderExperience();
    const first = await screen.findByRole("button", { name: "第一段故事。" });
    fireEvent.wheel(screen.getByRole("region", { name: "故事正文" }), { deltaY: 60 });
    expect(first).toHaveAttribute("aria-current", "true");
    fireEvent.click(screen.getByRole("button", { name: "回到正在朗读" }));
    expect(first).toHaveFocus();
    expect(screen.queryByRole("button", { name: "从第 2 段开始朗读" })).toBeNull();
  });

  it("keeps paragraph position separate from the playback status", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    fireEvent.playing(document.querySelector("audio") as HTMLAudioElement);

    expect(screen.getByText("第 1 段")).toBeInTheDocument();
    expect(screen.getByText("朗读中")).toBeInTheDocument();
    expect(screen.queryByText("正在朗读第 1 段")).not.toBeInTheDocument();
  });

  it("preserves a paragraph selection made before its chapter cues are ready", async () => {
    const readyJob = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    voiceApi.requestReading.mockResolvedValueOnce({
      job_id: 19,
      status: "queued",
      playback_mode: "unavailable",
      provider: "minimax",
      model: "speech-2.8-turbo",
      message: "",
      segments: segments.map((segment) => ({
        ...segment,
        status: "queued",
        audio_url: null,
        start_ms: null,
        end_ms: null,
      })),
    });
    voiceApi.getJob.mockReturnValueOnce(readyJob.promise);
    renderExperience();

    const secondParagraph = await screen.findByRole("button", {
      name: "第二段故事。",
    });
    fireEvent.click(secondParagraph);
    expect(secondParagraph).toHaveAttribute("aria-current", "true");

    readyJob.resolve({
      job_id: 19,
      status: "ready",
      playback_mode: "audio",
      provider: "minimax",
      model: "speech-2.8-turbo",
      message: "",
      segments,
    });
    const audio = await waitFor(() => {
      const element = document.querySelector("audio") as HTMLAudioElement | null;
      expect(element).not.toBeNull();
      return element as HTMLAudioElement;
    });
    Object.defineProperty(audio, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(audio);

    expect(audio.currentTime).toBe(4);
    expect(secondParagraph).toHaveAttribute("aria-current", "true");
  });

  it("stops narration immediately when a daily choice is selected", async () => {
    const { onSelectChoice } = renderExperience();
    await screen.findByRole("button", { name: /推开那扇门/ });
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    fireEvent.canPlay(document.querySelector("audio") as HTMLAudioElement);
    await waitFor(() => expect(play).toHaveBeenCalled());

    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));

    expect(pause).toHaveBeenCalled();
    expect(onSelectChoice).toHaveBeenCalledWith(0);
  });

  it("retries a failed high-quality narration job", async () => {
    voiceApi.requestReading
      .mockResolvedValueOnce({
        job_id: 20,
        status: "failed",
        playback_mode: "unavailable",
        provider: "minimax",
        model: "speech-2.8-turbo",
        error_code: "tts_generation_failed",
        message: "高质量语音生成失败",
        segments: [{ ...segments[0], status: "failed", audio_url: null }],
      })
      .mockResolvedValueOnce({
        job_id: 20,
        status: "ready",
        playback_mode: "audio",
        provider: "minimax",
        model: "speech-2.8-turbo",
        message: "",
        segments,
      });

    renderExperience();

    fireEvent.click(await screen.findByRole("button", { name: "重试高质量语音" }));

    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(2));
    expect(voiceApi.requestReading.mock.calls[1][0]).toEqual(
      expect.objectContaining({ force_retry: true }),
    );
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.canPlay(document.querySelector("audio") as HTMLAudioElement);
    await waitFor(() => expect(play).toHaveBeenCalled());
  });

  it("uses browser Chinese narration only after explicit selection", async () => {
    const onChapterComplete = jest.fn();
    const spoken: Array<{
      text: string;
      lang: string;
      rate: number;
      onstart?: () => void;
      onend?: () => void;
    }> = [];
    const speechSynthesis = {
      cancel: jest.fn(),
      getVoices: jest.fn(() => []),
      speak: jest.fn((utterance: (typeof spoken)[number]) => {
        spoken.push(utterance);
      }),
    };
    const previousSynthesis = (window as Window & { speechSynthesis?: unknown }).speechSynthesis;
    const previousUtterance = (globalThis as { SpeechSynthesisUtterance?: unknown }).SpeechSynthesisUtterance;
    class TestSpeechSynthesisUtterance {
      text: string;
      lang = "";
      rate = 1;
      onstart?: () => void;
      onend?: () => void;

      constructor(text: string) {
        this.text = text;
      }
    }
    Object.defineProperty(window, "speechSynthesis", {
      configurable: true,
      value: speechSynthesis,
    });
    Object.defineProperty(globalThis, "SpeechSynthesisUtterance", {
      configurable: true,
      value: TestSpeechSynthesisUtterance,
    });
    voiceApi.requestReading.mockResolvedValueOnce({
      job_id: 20,
      status: "failed",
      playback_mode: "unavailable",
      provider: "minimax",
      model: "speech-2.8-turbo",
      error_code: "tts_generation_failed",
      message: "High-quality narration could not be generated",
      segments: [{ ...segments[0], status: "failed", audio_url: null }],
    });

    try {
      renderExperience(jest.fn(), { onChapterComplete });

      expect(await screen.findByRole("button", { name: "使用系统朗读" })).toBeInTheDocument();
      expect(speechSynthesis.speak).not.toHaveBeenCalled();
      expect(screen.getByRole("button", { name: "播放朗读" })).toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "使用系统朗读" }));
      const playButton = screen.getByRole("button", { name: "播放朗读" });
      expect(playButton).toBeEnabled();
      fireEvent.click(playButton);

      await waitFor(() => expect(speechSynthesis.speak).toHaveBeenCalledTimes(1));
      expect(spoken[0]).toMatchObject({ text: "第一段故事。", lang: "zh-CN", rate: 1 });
      act(() => spoken[0].onstart?.());
      expect(await screen.findByText("朗读中")).toBeInTheDocument();
      act(() => spoken[0].onend?.());
      expect(await screen.findByText("第 2 段")).toBeInTheDocument();
      expect(speechSynthesis.speak).toHaveBeenCalledTimes(2);
      act(() => spoken[1].onend?.());
      expect(onChapterComplete).toHaveBeenCalledTimes(1);
      expect(screen.getByRole("dialog", { name: "你的选择" })).toBeVisible();
    } finally {
      if (previousSynthesis === undefined) delete (window as Window & { speechSynthesis?: unknown }).speechSynthesis;
      else Object.defineProperty(window, "speechSynthesis", { configurable: true, value: previousSynthesis });
      if (previousUtterance === undefined) delete (globalThis as { SpeechSynthesisUtterance?: unknown }).SpeechSynthesisUtterance;
      else Object.defineProperty(globalThis, "SpeechSynthesisUtterance", { configurable: true, value: previousUtterance });
    }
  });

  function captureBrowserNarration() {
    const spoken: SpeechSynthesisUtterance[] = [];
    const oldSpeech = window.speechSynthesis;
    const oldUtterance = window.SpeechSynthesisUtterance;
    Object.defineProperty(window, "speechSynthesis", { configurable: true, value: { cancel: jest.fn(), getVoices: () => [], speak: (value: SpeechSynthesisUtterance) => spoken.push(value) } });
    Object.defineProperty(window, "SpeechSynthesisUtterance", { configurable: true, value: class { constructor(public text: string) {} } });
    return {
      spoken,
      restore() {
        Object.defineProperty(window, "speechSynthesis", { configurable: true, value: oldSpeech });
        Object.defineProperty(window, "SpeechSynthesisUtterance", { configurable: true, value: oldUtterance });
      },
    };
  }

  it.each([
    { visibleLines: 3, firstMoveAt: 3, step: 1 },
    { visibleLines: 6, firstMoveAt: 5, step: 2 },
    { visibleLines: 9, firstMoveAt: 7, step: 3 },
  ])("follows system speech by $step lines in a $visibleLines-line pane and ignores cancelled speech", async ({
    visibleLines, firstMoveAt, step,
  }) => {
    const { spoken, restore } = captureBrowserNarration();
    voiceApi.requestReading.mockRejectedValueOnce(new Error("unavailable"));
    try {
      const text = "长段落。".repeat(100);
      renderExperience(jest.fn(), { storyText: text });
      fireEvent.click(await screen.findByRole("button", { name: "使用系统朗读" }));
      const pane = screen.getByRole("region", { name: "故事正文" });
      const row = screen.getByRole("button", { name: text });
      // Twenty lines of twenty characters. Supply the layout that jsdom lacks.
      const height = visibleLines * 40;
      row.style.lineHeight = "40px";
      Object.defineProperties(pane, { clientHeight: { value: height }, scrollHeight: { value: 800 } });
      jest.spyOn(pane, "getBoundingClientRect").mockReturnValue(new DOMRect(0, 0, 320, height));
      jest.spyOn(row, "getBoundingClientRect").mockImplementation(() => new DOMRect(0, -pane.scrollTop, 320, 800));
      const range = document.createRange();
      range.getBoundingClientRect = () => new DOMRect(0, Math.floor(range.startOffset / 20) * 40 - pane.scrollTop, 16, 40);
      jest.spyOn(document, "createRange").mockReturnValue(range);
      pane.scrollTo = (({ top }: ScrollToOptions) => { pane.scrollTop = top ?? 0; }) as typeof pane.scrollTo;
      fireEvent.click(row);
      act(() => spoken[0].onstart?.(new Event("start") as SpeechSynthesisEvent));
      const readLine = (line: number) => act(() => {
        spoken[0].onboundary?.({ charIndex: (line - 1) * 20 } as SpeechSynthesisEvent);
      });
      readLine(firstMoveAt - 1);
      expect(pane.scrollTop).toBe(0);
      readLine(firstMoveAt);
      expect(pane.scrollTop).toBe(step * 40);
      readLine(firstMoveAt + step - 1);
      expect(pane.scrollTop).toBe(step * 40);
      readLine(firstMoveAt + step);
      expect(pane.scrollTop).toBe(2 * step * 40);
      readLine(20);
      expect(pane.scrollTop).toBe(800 - height);
      fireEvent.click(row);
      expect(pane.scrollTop).toBe(0);
      act(() => spoken[0].onboundary?.({ charIndex: 399 } as SpeechSynthesisEvent));
      expect(pane.scrollTop).toBe(0);
    } finally {
      restore();
    }
  });

  it.each(["pause", "seek after completion"])("keeps the selected system narration paragraph on %s", async action => {
    const { spoken, restore } = captureBrowserNarration();
    voiceApi.requestReading.mockRejectedValueOnce(new Error("unavailable"));
    try {
      renderExperience();
      fireEvent.click(await screen.findByRole("button", { name: "使用系统朗读" }));
      fireEvent.click(screen.getByRole("button", { name: "第二段故事。" }));
      act(() => spoken[0].onstart?.(new Event("start") as SpeechSynthesisEvent));
      if (action === "pause") {
        fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
        await waitFor(() => expect(voiceApi.updateProgress).toHaveBeenCalledTimes(2));
        expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(
          expect.objectContaining({ paragraph_index: 1, position_ms: 0, completed: false }),
        );
      } else {
        act(() => spoken[0].onend?.(new Event("end") as SpeechSynthesisEvent));
        fireEvent.click(screen.getByRole("button", { name: "关闭选项" }));
        fireEvent.change(screen.getByLabelText("朗读进度"), { target: { value: "1500" } });
      }
      fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
      expect(spoken[1].text).toBe("第二段故事。");
    } finally {
      restore();
    }
  });

  it("restores the original voice only at a browser paragraph boundary after explicit recovery", async () => {
    const response = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    voiceApi.getJob.mockReturnValue(response.promise);
    const { spoken, restore } = captureBrowserNarration();
    try {
      renderExperience();
      fireEvent.click(await screen.findByRole("button", { name: "使用系统朗读" }));
      fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
      act(() => spoken[0].onstart?.(new Event("start") as SpeechSynthesisEvent));
      await act(async () => response.resolve({ job_id: 19, status: "ready", segments } as never));
      expect(document.querySelector("audio")).toBeNull();
      fireEvent.click(await screen.findByRole("button", { name: "恢复原音色" }));
      expect(document.querySelector("audio")).toBeNull();
      act(() => spoken[0].onend?.(new Event("end") as SpeechSynthesisEvent));
      const audio = document.querySelector("audio")!;
      expect(audio).toHaveAttribute("src", "/api/voice-reading/audio/chapter.mp3");
      Object.defineProperty(audio, "duration", { configurable: true, value: 9 });
      fireEvent.loadedMetadata(audio);
      expect(audio.currentTime).toBe(4);
      expect(spoken).toHaveLength(1);
      expect(voiceApi.updateSettings).not.toHaveBeenCalled();
      expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
    } finally {
      restore();
    }
  });

  it("waits for the immediate missing segment without replaying or skipping it", async () => {
    const next = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    voiceApi.requestReading.mockResolvedValue({ job_id: 19, status: "processing", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], status: "queued", audio_url: null }] } as never);
    voiceApi.getJob.mockReturnValue(next.promise);
    renderExperience();
    const first = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    fireEvent.ended(first);
    expect(screen.getByText("准备中")).toBeInTheDocument();
    expect(screen.queryByRole("dialog")).toBeNull();
    await act(async () => next.resolve({ job_id: 19, status: "ready", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], audio_url: "/second.mp3" }] } as never));
    const second = document.querySelector("audio")!;
    expect(second).toHaveAttribute("src", "/second.mp3");
    Object.defineProperty(second, "duration", { configurable: true, value: 5 });
    fireEvent.loadedMetadata(second);
    second.currentTime = 1;
    fireEvent.timeUpdate(second);
    expect(screen.getByText("第 2 段")).toBeInTheDocument();
    fireEvent.ended(second);
    expect(screen.getByRole("dialog", { name: "你的选择" })).toBeVisible();
    expect(screen.getByText("已就绪")).toBeInTheDocument();
    await waitFor(() => expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(expect.objectContaining({ paragraph_index: 1, completed: true })));
  });

  it("starts a fresh session when the same day's prose is regrouped, even with the same checksum", async () => {
    const original = "第一段故事。\n\n第二段故事。 第三句。";
    const view = renderExperience(undefined, { context: { ...context, text: original }, storyText: original });
    await waitFor(() => expect(view.container.querySelector("audio")).not.toBeNull());
    const mounted: HTMLAudioElement[] = [];
    const observer = new MutationObserver((records) => {
      for (const record of records) {
        record.addedNodes.forEach(node => {
          if (node instanceof HTMLAudioElement) mounted.push(node);
        });
      }
    });
    observer.observe(view.container, { childList: true, subtree: true });
    try {
      const edited = "第一段故事。 第二段故事。\n\n第三句。";
      view.rerender(<StoryListeningExperience context={{ ...context, text: edited }}
        storyText={edited} options={[]} onSelectChoice={view.onSelectChoice} />);
      await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(view.container.querySelector("audio")).not.toBeNull());
      expect(voiceApi.getProgress).toHaveBeenCalledTimes(2);
      expect(mounted).toHaveLength(1);
      expect(mounted[0]).toBe(view.container.querySelector("audio"));
    } finally {
      observer.disconnect();
    }
  });

  it("does not request a new story with the previous story hash", async () => {
    const { storyVoiceTextToHash } = await import("@/lib/storyVoiceTextHash");
    const newHash = deferred<string>();
    const view = renderExperience();
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(1));
    (storyVoiceTextToHash as jest.Mock).mockReturnValueOnce(newHash.promise);
    view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }} storyText="新的一天。" options={[]} onSelectChoice={jest.fn()} />);
    await act(async () => { await Promise.resolve(); });
    expect(voiceApi.requestReading).toHaveBeenCalledTimes(1);
    await act(async () => newHash.resolve("new-story-hash"));
    expect(voiceApi.requestReading).toHaveBeenLastCalledWith(expect.objectContaining({ context: expect.objectContaining({ text: "新的一天。", text_hash: "new-story-hash" }) }), expect.any(AbortSignal));
  });

  it("seeks using local media time in the second segment", async () => {
    voiceApi.requestReading.mockResolvedValue({ job_id: 19, status: "ready", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], start_ms: 0, end_ms: 5000, audio_url: "/second.mp3" }] } as never);
    renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    const first = document.querySelector("audio")!;
    Object.defineProperty(first, "readyState", { configurable: true, value: HTMLMediaElement.HAVE_ENOUGH_DATA });
    first.currentTime = 1;
    fireEvent.change(screen.getByRole("slider"), { target: { value: "6000" } });
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "duration", { configurable: true, value: 5 });
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(2);
    expect(first.currentTime).toBe(1);
    expect(screen.getByText("第 2 段")).toBeInTheDocument();
  });

  it.each([false, true])("does not add a second wait after a pending first-audio response (hidden=%s)", async hidden => {
    jest.useFakeTimers();
    const pending = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
    voiceApi.getJob.mockReturnValueOnce(pending.promise);
    jest.spyOn(document, "hidden", "get").mockReturnValue(hidden);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledTimes(1));
    await act(async () => { jest.advanceTimersByTime(1_050); });
    await act(async () => pending.resolve({ job_id: 19, status: "queued", segments: [] } as never));
    await act(async () => { await jest.advanceTimersByTimeAsync(10); });
    expect(voiceApi.getJob).toHaveBeenCalledTimes(2);
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("keeps hidden passive readers on the slow poll schedule", async () => {
    jest.useFakeTimers();
    jest.spyOn(document, "hidden", "get").mockReturnValue(true);
    voiceApi.getSettings.mockResolvedValueOnce({ auto_read_enabled: false } as never);
    voiceApi.getJob.mockResolvedValueOnce({ job_id: 19, status: "queued", segments: [] } as never);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledTimes(1));
    await act(async () => { await jest.advanceTimersByTimeAsync(14_000); });
    expect(voiceApi.getJob).toHaveBeenCalledTimes(1);
    await act(async () => { await jest.advanceTimersByTimeAsync(1_000); });
    expect(voiceApi.getJob).toHaveBeenCalledTimes(2);
    expect(play).not.toHaveBeenCalled();
  });

  it("respects server poll backoff while retaining the current audio", async () => {
    jest.useFakeTimers();
    voiceApi.requestReading.mockResolvedValue({ job_id: 19, status: "processing", segments: [{ ...segments[0], audio_url: "/first.mp3" }] } as never);
    voiceApi.getJob.mockRejectedValueOnce(Object.assign(new Error("busy"), { status: 503, retryAfterMs: 12_000 }));
    renderExperience();
    await act(async () => { await Promise.resolve(); });
    await act(async () => { await jest.advanceTimersByTimeAsync(11_000); });
    expect(voiceApi.getJob).toHaveBeenCalledTimes(1);
    expect(document.querySelector("audio")).toHaveAttribute("src", "/first.mp3");
    await act(async () => { await jest.advanceTimersByTimeAsync(1_000); });
    expect(voiceApi.getJob).toHaveBeenCalledTimes(2);
  });

  it("waits offline and refreshes the job immediately when online", async () => {
    jest.useFakeTimers();
    Object.defineProperty(navigator, "onLine", { configurable: true, value: false });
    try {
      renderExperience();
      await act(async () => { await Promise.resolve(); });
      await act(async () => { await jest.advanceTimersByTimeAsync(30_000); });
      expect(voiceApi.getJob).not.toHaveBeenCalled();
      Object.defineProperty(navigator, "onLine", { configurable: true, value: true });
      await act(async () => { window.dispatchEvent(new Event("online")); });
      expect(document.querySelector("audio")).toHaveAttribute("src", "/api/voice-reading/audio/chapter.mp3");
    } finally {
      Object.defineProperty(navigator, "onLine", { configurable: true, value: true });
    }
  });

  it("retries missing generation without clearing audio already playing", async () => {
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed", message: "后续段落失败", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], status: "failed", audio_url: null }] } as never);
    const retry = deferred<Awaited<ReturnType<typeof api.voice_reading.requestReading>>>();
    voiceApi.requestReading.mockReturnValueOnce(retry.promise);
    renderExperience();
    const audio = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    fireEvent.playing(audio);
    audio.currentTime = 2;
    fireEvent.click(screen.getByRole("button", { name: "重试高质量语音" }));
    await act(async () => { await Promise.resolve(); });
    expect(document.querySelector("audio")).toBe(audio);
    expect(audio.currentTime).toBe(2);
    expect(screen.getByRole("button", { name: "暂停朗读" })).toBeEnabled();
  });

  it("continues into the assembled chapter at the next cue after a retained segment ends", async () => {
    const completion = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    voiceApi.requestReading.mockResolvedValue({ job_id: 19, status: "processing", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], audio_url: null, status: "queued" }] } as never);
    voiceApi.getJob.mockReturnValue(completion.promise);
    renderExperience();
    const first = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    await act(async () => completion.resolve({ job_id: 19, status: "ready", audio_url: "/chapter.mp3", segments: segments.map(s => ({ ...s, audio_url: "/chapter.mp3" })) } as never));
    fireEvent.ended(first);
    const chapter = document.querySelector("audio")!;
    expect(chapter).toHaveAttribute("src", "/chapter.mp3");
    Object.defineProperty(chapter, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(chapter);
    expect(chapter.currentTime).toBe(4);
    chapter.currentTime = 6;
    fireEvent.timeUpdate(chapter);
    expect(screen.getByRole("slider")).toHaveValue("6000");
    fireEvent.ended(chapter);
    expect(screen.getByText("已就绪")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "关闭选项" }));
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    expect(document.querySelector("audio")).toHaveAttribute("src", "/first.mp3");
  });

  it("replays from the first source after the final independent scene ends", async () => {
    voiceApi.requestReading.mockResolvedValue({ job_id: 19, status: "failed", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], start_ms: 0, end_ms: 5000, audio_url: "/second.mp3" }] } as never);
    renderExperience();
    const first = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    fireEvent.ended(first);
    fireEvent.ended(document.querySelector("audio")!);
    fireEvent.click(screen.getByRole("button", { name: "关闭选项" }));
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    expect(document.querySelector("audio")).toHaveAttribute("src", "/first.mp3");
    expect(screen.getByText("第 1 段")).toBeInTheDocument();
  });

  it("stops old audio and rejects its events while a new story hash is pending", async () => {
    const { storyVoiceTextToHash } = await import("@/lib/storyVoiceTextHash");
    const hash = deferred<string>();
    const view = renderExperience();
    const oldAudio = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    fireEvent.playing(oldAudio);
    pause.mockClear();
    voiceApi.updateProgress.mockClear();
    (storyVoiceTextToHash as jest.Mock).mockReturnValueOnce(hash.promise);
    view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }} storyText="新一天。" options={[]} onSelectChoice={jest.fn()} />);
    expect(pause).toHaveBeenCalled();
    oldAudio.currentTime = 3;
    fireEvent.timeUpdate(oldAudio);
    expect(voiceApi.updateProgress).not.toHaveBeenCalled();
    expect(document.querySelector("audio")).toBeNull();
  });

  it("keeps a selected chapter cue pending until its new source loads", async () => {
    const completion = deferred<Awaited<ReturnType<typeof api.voice_reading.getJob>>>();
    voiceApi.requestReading.mockResolvedValue({ job_id: 19, status: "processing", segments: [{ ...segments[0], audio_url: "/first.mp3" }, { ...segments[1], audio_url: null, status: "queued" }] } as never);
    voiceApi.getJob.mockReturnValue(completion.promise);
    renderExperience();
    const first = await waitFor(() => { expect(document.querySelector("audio")).not.toBeNull(); return document.querySelector("audio")!; });
    Object.defineProperty(first, "readyState", { configurable: true, value: HTMLMediaElement.HAVE_ENOUGH_DATA });
    first.currentTime = 1;
    await act(async () => completion.resolve({ job_id: 19, status: "ready", audio_url: "/chapter.mp3", segments: segments.map(s => ({ ...s, audio_url: "/chapter.mp3" })) } as never));
    fireEvent.click(screen.getByRole("button", { name: "第二段故事。" }));
    const chapter = document.querySelector("audio")!;
    expect(chapter).toHaveAttribute("src", "/chapter.mp3");
    Object.defineProperty(chapter, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(chapter);
    expect(chapter.currentTime).toBe(4);
    expect(first.currentTime).toBe(1);
  });

  async function restoreWhileAutoplayIsBlocked() {
    voiceApi.getProgress.mockResolvedValueOnce({ paragraph_index: 1, position_ms: 500 } as never);
    play.mockRejectedValueOnce(new DOMException("Tap required", "NotAllowedError"));
    renderExperience();
    await screen.findByText("语音已就绪，点播放继续朗读");
    const audio = document.querySelector("audio")!;
    Object.defineProperties(audio, {
      duration: { configurable: true, value: 9 },
      readyState: { configurable: true, value: HTMLMediaElement.HAVE_METADATA },
      seeking: { configurable: true, value: true },
    });
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(4.5);
    // WebKit can report the requested time while seeking, then settle at zero.
    fireEvent.timeUpdate(audio);
    Object.defineProperties(audio, {
      readyState: { configurable: true, value: HTMLMediaElement.HAVE_ENOUGH_DATA },
      seeking: { configurable: true, value: false },
    });
    return audio;
  }

  it.each(["seeked", "canplay"])("recovers a dropped metadata seek on %s without starting playback", async event => {
    const audio = await restoreWhileAutoplayIsBlocked();
    audio.currentTime = 0;
    fireEvent.timeUpdate(audio);
    expect(screen.getByLabelText("朗读进度")).toHaveValue("4500");
    fireEvent(audio, new Event(event));
    expect(audio.currentTime).toBe(4.5);
    fireEvent.seeked(audio);
    fireEvent.canPlay(audio);
    expect(play).toHaveBeenCalledTimes(1);
    expect(voiceApi.updateProgress).not.toHaveBeenCalledWith(expect.objectContaining({ paragraph_index: 0 }));
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    expect(play).toHaveBeenCalledTimes(2);
    expect(audio.currentTime).toBe(4.5);
  });

  it("keeps the resume target if canplay precedes a dropped seek while autoplay is blocked", async () => {
    const audio = await restoreWhileAutoplayIsBlocked();
    fireEvent.canPlay(audio);
    audio.currentTime = 0;
    fireEvent.timeUpdate(audio);
    fireEvent.seeked(audio);
    expect(audio.currentTime).toBe(4.5);
    expect(screen.getByLabelText("朗读进度")).toHaveValue("4500");
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("does not loop or replace saved progress if the second metadata seek also fails", async () => {
    const audio = await restoreWhileAutoplayIsBlocked();
    audio.currentTime = 0;
    fireEvent.seeked(audio);
    expect(audio.currentTime).toBe(4.5);
    audio.currentTime = 0;
    fireEvent.timeUpdate(audio);
    fireEvent.seeked(audio);
    fireEvent.canPlay(audio);
    expect(audio.currentTime).toBe(0);
    expect(play).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("朗读进度")).toHaveValue("4500");
    expect(voiceApi.updateProgress).not.toHaveBeenCalledWith(expect.objectContaining({ paragraph_index: 0 }));
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    expect(audio.currentTime).toBe(4.5);
    expect(play).toHaveBeenCalledTimes(2);
  });

  it.each(["slider", "paragraph"])("gives an explicit return to the start via %s precedence over a metadata seek", async action => {
    const audio = await restoreWhileAutoplayIsBlocked();
    if (action === "slider") {
      fireEvent.change(screen.getByLabelText("朗读进度"), { target: { value: "0" } });
    } else {
      fireEvent.click(screen.getByRole("button", { name: "第一段故事。" }));
    }
    fireEvent.timeUpdate(audio);
    fireEvent.seeked(audio);
    fireEvent.canPlay(audio);
    expect(audio.currentTime).toBe(0);
    expect(screen.getByLabelText("朗读进度")).toHaveValue("0");
    await waitFor(() => expect(voiceApi.updateProgress).toHaveBeenLastCalledWith(
      expect.objectContaining({ paragraph_index: 0, position_ms: 0 }),
    ));
  });

  it("repairs a zero timeupdate even when WebKit first reports the requested seeked time", async () => {
    const audio = await restoreWhileAutoplayIsBlocked();
    audio.currentTime = 0;
    fireEvent.seeking(audio);
    audio.currentTime = 4.5;
    fireEvent.timeUpdate(audio);
    fireEvent.seeked(audio);
    audio.currentTime = 0;
    fireEvent.timeUpdate(audio);
    expect(audio.currentTime).toBe(4.5);
    expect(screen.getByLabelText("朗读进度")).toHaveValue("4500");
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("lets the media clock move after a confirmed seek", async () => {
    const audio = await restoreWhileAutoplayIsBlocked();
    fireEvent.seeked(audio);
    audio.currentTime = 0;
    fireEvent.timeUpdate(audio);
    fireEvent.seeked(audio);
    fireEvent.canPlay(audio);
    expect(audio.currentTime).toBe(0);
    expect(screen.getByLabelText("朗读进度")).toHaveValue("0");
  });

  it("restores the saved paragraph and in-paragraph position", async () => {
    voiceApi.getProgress.mockResolvedValue({
      game_id: context.game_id,
      day_index: context.day_index,
      story_date: context.story_date,
      text_hash: "chapter-text-hash",
      voice_id: "warm_female",
      speed: 1,
      paragraph_index: 1,
      position_ms: 2_000,
      completed: false,
      updated_at: "2026-08-15T12:00:00",
    });

    renderExperience();

    const secondParagraph = await screen.findByRole("button", {
      name: "第二段故事。",
    });

    await waitFor(() => expect(secondParagraph).toHaveAttribute("aria-current", "true"));
    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(6);
    expect(screen.getByLabelText("朗读进度")).toHaveValue("6000");
    fireEvent.canPlay(audio);
    await waitFor(() => expect(play).toHaveBeenCalled());
  });

  it("requests playback before canplay and restarts a completed story at the beginning", async () => {
    voiceApi.getProgress.mockResolvedValue({
      game_id: context.game_id,
      day_index: context.day_index,
      story_date: context.story_date,
      text_hash: "chapter-text-hash",
      voice_id: "warm_female",
      speed: 1,
      paragraph_index: 1,
      position_ms: 5_000,
      completed: true,
      updated_at: "2026-08-15T12:00:00",
    });
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(audio);
    fireEvent.canPlay(audio);
    expect(audio.currentTime).toBe(0);
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("respects a disabled next-chapter auto-read setting", async () => {
    voiceApi.getSettings.mockResolvedValue({
      ...(await voiceApi.getSettings()),
      auto_read_enabled: false,
    });

    renderExperience();

    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    expect(play).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    const autoRead = screen.getByRole("checkbox", { name: "下一章自动播放" });
    const autoReadRow = autoRead.closest("label");
    expect(autoRead).not.toBeChecked();
    expect(autoReadRow).not.toBeNull();
    expect(autoReadRow).toHaveTextContent("已关闭");
    expect(autoReadRow).toHaveAttribute("data-state", "off");
  });

  it.each([true, false])("honors the new autoplay setting (%s) when the next chapter loads before saving finishes", async enabled => {
    const settings = { ...await voiceApi.getSettings(), auto_read_enabled: !enabled };
    voiceApi.getSettings.mockResolvedValue(settings);
    const saving = deferred<typeof settings>();
    voiceApi.updateSettings.mockReturnValueOnce(saving.promise);
    const view = renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "下一章自动播放" }));
    fireEvent.click(screen.getByRole("button", { name: "关闭朗读设置" }));
    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    play.mockClear();
    const nextJob = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
    voiceApi.getJob.mockReturnValueOnce(nextJob.promise);
    view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }}
      storyText={"清晨。\n\n他下了楼。"} options={[]} onSelectChoice={jest.fn()} />);
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledTimes(2));
    expect(voiceApi.requestReading).toHaveBeenLastCalledWith(expect.objectContaining({
      auto_play: enabled,
    }), expect.any(AbortSignal));
    expect(play).not.toHaveBeenCalled();
    await act(async () => nextJob.resolve({ job_id: 19, status: "ready", segments } as never));
    await screen.findByText("已就绪");
    if (enabled) await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    else expect(play).not.toHaveBeenCalled();
    await act(async () => saving.resolve({ ...settings, auto_read_enabled: enabled }));
    expect(play).toHaveBeenCalledTimes(enabled ? 1 : 0);
  });

  it("ignores a stale settings response during a save but accepts later changes from another device", async () => {
    const off = { ...await voiceApi.getSettings(), auto_read_enabled: false };
    const saving = deferred<typeof off>();
    const stale = deferred<typeof off>();
    voiceApi.getSettings.mockResolvedValue(off);
    voiceApi.updateSettings.mockReturnValueOnce(saving.promise);
    const view = renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "下一章自动播放" }));
    expect(play.mock.instances.every(player => !player.hasAttribute("src"))).toBe(true);
    play.mockClear();
    const chapter = (day_index: number) => (
      <StoryListeningExperience context={{ ...context, day_index }} storyText={context.text}
        options={[]} onSelectChoice={jest.fn()} />
    );
    voiceApi.getSettings.mockReturnValueOnce(stale.promise);
    view.rerender(chapter(8));
    await act(async () => saving.resolve({ ...off, auto_read_enabled: true }));
    await act(async () => stale.resolve(off));
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    view.rerender(chapter(9));
    await screen.findByText("已就绪");
    expect(voiceApi.requestReading).toHaveBeenLastCalledWith(
      expect.objectContaining({ auto_play: false }), expect.any(AbortSignal),
    );
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("applies rapid autoplay changes in order and shows when the last one is local only", async () => {
    const first = deferred<Awaited<ReturnType<typeof voiceApi.updateSettings>>>();
    voiceApi.updateSettings.mockReturnValueOnce(first.promise);
    const view = renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    const toggle = screen.getByRole("checkbox", { name: "下一章自动播放" });
    fireEvent.click(toggle);
    fireEvent.click(toggle);
    expect(toggle).toBeChecked();
    expect(voiceApi.updateSettings).toHaveBeenCalledTimes(1);
    voiceApi.updateSettings.mockRejectedValueOnce(new Error("offline"));
    await act(async () => first.resolve({ ...await voiceApi.getSettings(), auto_read_enabled: false }));
    expect(voiceApi.updateSettings).toHaveBeenLastCalledWith({ auto_read_enabled: true });
    expect(await screen.findByRole("alert")).toHaveTextContent("自动播放设置未能保存");
    view.rerender(<StoryListeningExperience context={{ ...context, game_id: 100 }}
      storyText={context.text} options={[]} onSelectChoice={jest.fn()} />);
    await screen.findByText("已就绪");
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("reports a failed autoplay save outside the closed sheet even across chapters", async () => {
    const saving = deferred<Awaited<ReturnType<typeof voiceApi.updateSettings>>>();
    voiceApi.updateSettings.mockReturnValueOnce(saving.promise);
    const view = renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "下一章自动播放" }));
    fireEvent.click(screen.getByRole("button", { name: "关闭朗读设置" }));
    await act(async () => saving.reject(new Error("offline")));
    expect(screen.getByRole("alert")).toHaveTextContent("自动播放设置未能保存");
    play.mockClear();
    view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }}
      storyText={"清晨。\n\n他下了楼。"} options={[]} onSelectChoice={jest.fn()} />);
    await screen.findByText("已就绪");
    expect(screen.getByRole("alert")).toHaveTextContent("自动播放设置未能保存");
    expect(play).not.toHaveBeenCalled();
  });

  it("does not carry an unplayed player into autoplay after two silent chapters", async () => {
    const settings = await voiceApi.getSettings();
    voiceApi.getSettings.mockResolvedValue({ ...settings, auto_read_enabled: false });
    const chapter = (day_index: number) => (
      <StoryListeningExperience context={{ ...context, day_index }} storyText={context.text}
        options={[{ text: "进屋" }]} onSelectChoice={jest.fn()} />
    );
    const view = render(chapter(7));
    await screen.findByText("已就绪");
    fireEvent.click(screen.getByRole("button", { name: /进屋/ }));
    view.rerender(chapter(8));
    await screen.findByText("已就绪");
    expect(play).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("checkbox", { name: "下一章自动播放" }));
    fireEvent.click(screen.getByRole("button", { name: "关闭朗读设置" }));
    fireEvent.click(screen.getByRole("button", { name: /进屋/ }));
    const allowed = new Set(play.mock.instances);
    expect(play.mock.instances.every(player => !player.hasAttribute("src"))).toBe(true);
    play.mockClear();
    voiceApi.getSettings.mockResolvedValue({ ...settings, auto_read_enabled: true });
    view.rerender(chapter(9));
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    expect(allowed.has(document.querySelector("audio"))).toBe(true);
    expect(play.mock.instances[0]).toBe(document.querySelector("audio"));
  });

  it.each([true, false])("carries manual playback into a multi-file chapter (enable before play: %s)", async enableFirst => {
    const defaults = await voiceApi.getSettings();
    voiceApi.getSettings.mockResolvedValueOnce({ ...defaults, auto_read_enabled: false });
    const view = renderExperience();
    await waitFor(() => expect(document.querySelector("audio")).not.toBeNull());
    const enable = () => {
      fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
      fireEvent.click(screen.getByRole("checkbox", { name: "下一章自动播放" }));
      fireEvent.click(screen.getByRole("button", { name: "关闭朗读设置" }));
    };
    if (enableFirst) enable();
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    const today = document.querySelector("audio")!;
    fireEvent.playing(today);
    if (!enableFirst) enable();
    fireEvent.ended(today);
    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    const allowed = new Set(play.mock.instances);
    play.mockClear();
    voiceApi.getJob.mockResolvedValueOnce({ job_id: 20, status: "ready",
      segments: [0, 1].map(i => ({ ...segments[0], paragraph_index: i, audio_url: `/next-${i}.mp3` })),
    } as never);
    view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }}
      storyText={"清晨。\n\n他下了楼。"} options={[]} onSelectChoice={jest.fn()} />);
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const first = document.querySelector("audio")!;
    expect(first).toHaveAttribute("src", "/next-0.mp3");
    markFirstSceneBuffered(first);
    fireEvent.playing(first);
    const next = document.querySelector("audio:not([data-active])");
    expect(next).toHaveAttribute("src", "/next-1.mp3");
    expect(allowed.has(next)).toBe(true);
    fireEvent.ended(first);
    await waitFor(() => expect(play).toHaveBeenCalledTimes(2));
    expect(play.mock.instances.every(player => allowed.has(player))).toBe(true);
  });

  it.each(["current_story", "history_round"] as const)(
    "continues on the player the reader started after a delayed %s chapter change", async source_type => {
      const nextJob = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
      const chapter = (day_index: number, text: string) => (
        <StoryListeningExperience
          context={{ ...context, source_type, day_index, text, attempt_id: `chapter-${day_index}` }}
          storyText={text} options={[]} onSelectChoice={jest.fn()} />
      );
      play.mockRejectedValueOnce(new DOMException("Tap required", "NotAllowedError"));
      const view = render(chapter(7, context.text));
      await screen.findByText("语音已就绪，点播放继续朗读");
      const allowed = document.querySelector("audio")!;
      fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
      fireEvent.playing(allowed);
      fireEvent.ended(allowed);
      voiceApi.getJob.mockReturnValueOnce(nextJob.promise);
      view.rerender(chapter(8, "清晨。\n\n他下了楼。"));
      await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledTimes(2));
      expect(document.querySelector("audio")).toBeNull();
      play.mockImplementationOnce(function (this: HTMLAudioElement) {
        if (this !== allowed) return Promise.reject(new DOMException("Tap required", "NotAllowedError"));
        this.dispatchEvent(new Event("playing"));
        return Promise.resolve();
      });
      await act(async () => nextJob.resolve({
        job_id: 20, status: "ready", segments: segments.map(s => ({ ...s, audio_url: "/tomorrow.mp3" })),
      } as never));
      expect(screen.getByRole("button", { name: "暂停朗读" })).toBeEnabled();
      expect(allowed).toHaveAttribute("src", "/tomorrow.mp3");
      expect(play).toHaveBeenCalledTimes(3);
      expect(screen.getByRole("slider")).toHaveValue("0");
    },
  );

  it("prebuffers and plays distinct paragraph files on the players activated by the same tap", async () => {
    const storyText = "开门。\n\n进屋。\n\n关门。";
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "failed",
      segments: [0, 1, 2].map(i => ({ ...segments[0], paragraph_index: i, audio_url: `/scene-${i}.mp3` })),
    } as never);
    play.mockRejectedValueOnce(new DOMException("Tap required", "NotAllowedError"));
    renderExperience(jest.fn(), { storyText, context: { ...context, text: storyText } });
    await screen.findByText("语音已就绪，点播放继续朗读");
    const first = document.querySelector("audio")!;
    play.mockClear();
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    const allowed = new Set(play.mock.instances);
    play.mockClear();
    markFirstSceneBuffered(first);
    fireEvent.playing(first);
    const buffered = document.querySelectorAll("audio")[1];
    expect(buffered).toHaveAttribute("src", "/scene-1.mp3");
    expect(allowed.has(buffered)).toBe(true);
    expect(play).not.toHaveBeenCalled();
    fireEvent.ended(first);
    markFirstSceneBuffered(buffered);
    fireEvent.playing(buffered);
    expect(first).toHaveAttribute("src", "/scene-2.mp3");
    fireEvent.ended(buffered);
    expect(play.mock.instances).toEqual([buffered, first]);
  });

  it.each([true, false])("tries the last working player once when a preloaded player is denied (still allowed: %s)", async allowed => {
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "ready",
      segments: [0, 1].map(i => ({ ...segments[0], paragraph_index: i, audio_url: `/scene-${i}.mp3` })),
    } as never);
    const denied = new DOMException("Tap required", "NotAllowedError");
    play.mockRejectedValueOnce(denied);
    renderExperience();
    await screen.findByText("语音已就绪，点播放继续朗读");
    const first = document.querySelector("audio")!;
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    markFirstSceneBuffered(first);
    fireEvent.playing(first);
    const next = document.querySelector("audio:not([data-active])")!;
    play.mockClear();
    play.mockRejectedValueOnce(denied);
    if (!allowed) play.mockRejectedValueOnce(denied);
    await act(async () => { fireEvent.ended(first); });
    expect(play.mock.instances).toEqual([next, first]);
    expect(document.querySelector("audio[data-active]")).toBe(first);
    expect(first).toHaveAttribute("src", "/scene-1.mp3");
    if (allowed) {
      fireEvent.playing(first);
      expect(screen.getByRole("button", { name: "暂停朗读" })).toBeEnabled();
      expect(screen.queryByText("语音已就绪，点播放继续朗读")).toBeNull();
    } else {
      fireEvent.canPlay(first);
      expect(play).toHaveBeenCalledTimes(2);
      expect(screen.getByText("语音已就绪，点播放继续朗读")).toBeVisible();
    }
  });

  it.each([false, true])("preserves a nonzero seek across a late permission denial (paused: %s)", async paused => {
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "ready",
      segments: [0, 1].map(i => ({ ...segments[0], paragraph_index: i, audio_url: `/scene-${i}.mp3` })),
    } as never);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const first = document.querySelector("audio")!;
    markFirstSceneBuffered(first);
    fireEvent.playing(first);
    const next = document.querySelector<HTMLAudioElement>("audio:not([data-active])")!;
    const late = deferred<void>();
    play.mockClear();
    play.mockReturnValueOnce(late.promise);
    fireEvent.change(screen.getByRole("slider"), { target: { value: "4712" } });
    fireEvent.loadedMetadata(next);
    expect(next.currentTime).toBeCloseTo(0.712);
    if (paused) fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
    await act(async () => late.reject(new DOMException("Tap required", "NotAllowedError")));
    if (paused) {
      expect(play.mock.instances).toEqual([next]);
      expect(screen.getByRole("button", { name: "播放朗读" })).toBeEnabled();
    } else {
      expect(play.mock.instances).toEqual([next, first]);
      fireEvent.loadedMetadata(first);
      expect(first.currentTime).toBeCloseTo(0.712);
    }
    expect(screen.getByRole("slider")).toHaveValue("4712");
  });

  it.each(["no promise", "play throws", "load throws"])(
    "submits a story choice exactly once when audio preparation fails (%s)", async mode => {
      voiceApi.getSettings.mockReturnValueOnce(new Promise(() => {}));
      const choose = jest.fn();
      renderExperience(choose);
      if (mode === "no promise") play.mockReturnValueOnce(undefined);
      if (mode === "play throws") play.mockImplementationOnce(() => { throw new Error("Unsupported"); });
      if (mode === "load throws") load.mockImplementationOnce(() => { throw new Error("Unsupported"); });
      fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
      expect(choose).toHaveBeenCalledTimes(1);
      expect(choose).toHaveBeenCalledWith(0);
    },
  );

  it("keeps manual playback available after a synchronous policy refusal", async () => {
    play.mockImplementationOnce(() => { throw new DOMException("Tap required", "NotAllowedError"); });
    renderExperience();
    await screen.findByText("语音已就绪，点播放继续朗读");
    play.mockReturnValueOnce(undefined);
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    fireEvent.playing(document.querySelector("audio")!);
    expect(screen.getByText("朗读中")).toBeVisible();
  });

  it("never plays a story if an early choice is followed by disabled settings", async () => {
    const off = { ...await voiceApi.getSettings(), auto_read_enabled: false };
    const loading = deferred<typeof off>();
    voiceApi.getSettings.mockReturnValueOnce(loading.promise).mockResolvedValue(off);
    const view = renderExperience();
    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    expect(play.mock.instances.every(player => !player.hasAttribute("src"))).toBe(true);
    play.mockClear();
    view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }}
      storyText={"清晨。\n\n他下了楼。"} options={[]} onSelectChoice={jest.fn()} />);
    await act(async () => loading.resolve(off));
    await screen.findByText("已就绪");
    expect(play).not.toHaveBeenCalled();
  });

  it.each(["choice", "next history chapter", "choice before settings arrive"])(
    "starts delayed narration after skipping the previous audio via %s", async action => {
      let inClick = false;
      const allowed = new Set<HTMLAudioElement>();
      play.mockImplementation(function (this: HTMLAudioElement) {
        if (inClick) allowed.add(this);
        if (!allowed.has(this)) return Promise.reject(new DOMException("Tap required", "NotAllowedError"));
        if (this.hasAttribute("src")) this.dispatchEvent(new Event("playing"));
        return Promise.resolve();
      });
      try {
        const navigate = jest.fn();
        const history = action === "next history chapter";
        const loading = action === "choice before settings arrive";
        const settings = deferred<Awaited<ReturnType<typeof voiceApi.getSettings>>>();
        if (loading) voiceApi.getSettings.mockReturnValueOnce(settings.promise);
        const view = renderExperience(navigate, !history ? {} : {
          historyNavigation: { currentIndex: 0, total: 2, onPrevious: jest.fn(), onNext: navigate, onBackToCurrent: jest.fn() },
          options: [],
        });
        if (!loading) await screen.findByText("语音已就绪，点播放继续朗读");
        const previous = document.querySelector("audio");
        inClick = true;
        fireEvent.click(screen.getByRole("button", { name: history ? "下一章" : /推开那扇门/ }));
        inClick = false;
        expect(navigate).toHaveBeenCalledTimes(1);
        if (previous) expect(allowed.has(previous)).toBe(false);
        view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }}
          storyText={"清晨。\n\n他下了楼。"} options={[]} onSelectChoice={jest.fn()} />);
        if (loading) await act(async () => settings.resolve(await voiceApi.getSettings()));
        await screen.findByRole("button", { name: "暂停朗读" });
        expect(screen.queryByText("语音已就绪，点播放继续朗读")).toBeNull();
      } finally {
        play.mockResolvedValue(undefined);
      }
    },
  );

  it.each(["resolve", "reject"])("does not let a previous chapter's late %s pause the new one", async result => {
    const start = deferred<void>();
    play.mockReturnValueOnce(start.promise);
    const view = renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const first = document.querySelector("audio")!;
    fireEvent.playing(first);
    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    view.rerender(<StoryListeningExperience context={{ ...context, day_index: 8 }}
      storyText={"清晨。\n\n他下了楼。"} options={[]} onSelectChoice={jest.fn()} />);
    await waitFor(() => expect(play).toHaveBeenCalledTimes(2));
    const next = document.querySelector("audio")!;
    expect(next).toBe(first);
    fireEvent.playing(next);
    pause.mockClear();
    await act(async () => {
      if (result === "resolve") start.resolve();
      else start.reject(new DOMException("Late", "NotAllowedError"));
    });
    expect(pause).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "暂停朗读" })).toBeEnabled();
  });

  it("shows a one-tap action when the browser blocks automatic playback", async () => {
    play.mockRejectedValueOnce(new DOMException("User gesture required", "NotAllowedError"));
    renderExperience();

    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    fireEvent.canPlay(document.querySelector("audio") as HTMLAudioElement);

    expect(await screen.findByText("语音已就绪，点播放继续朗读")).toBeInTheDocument();
    fireEvent.canPlay(document.querySelector("audio") as HTMLAudioElement);
    expect(play).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));

    await waitFor(() => expect(play).toHaveBeenCalledTimes(2));
  });

  it.each([true, false])("recovers only the preload when autoplay is blocked (error first: %s)", async errorFirst => {
    jest.useFakeTimers();
    const attempt = deferred<void>();
    play.mockImplementationOnce(() => attempt.promise);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    const fail = () => {
      Object.defineProperty(audio, "error", { configurable: true, value: { code: 4 } });
      fireEvent.error(audio);
    };
    if (errorFirst) fail();
    await act(async () => { attempt.reject(new DOMException("Tap required", "NotAllowedError")); });
    if (!errorFirst) fail();
    expect(screen.getByText("语音加载失败，点播放重试")).toBeVisible();
    await act(async () => { jest.advanceTimersByTime(8000); });
    expect(load).toHaveBeenCalledTimes(1);
    Object.defineProperty(audio, "error", { configurable: true, value: null });
    fireEvent.canPlay(audio);
    await act(async () => { jest.advanceTimersByTime(16000); });
    expect(play).toHaveBeenCalledTimes(1);
    expect(load).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "第二段故事。" }));
    expect(play).toHaveBeenCalledTimes(2);
    Object.defineProperty(audio, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(4);
  });

  it.each(["manual", "automatic"])("preserves restored progress during %s reload of a blocked preload", async mode => {
    jest.useFakeTimers();
    voiceApi.getProgress.mockResolvedValueOnce({ paragraph_index: 1, position_ms: 500 } as never);
    play.mockRejectedValueOnce(new DOMException("Tap required", "NotAllowedError"));
    renderExperience();
    await screen.findByText("语音已就绪，点播放继续朗读");
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "duration", { configurable: true, value: 9 });
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(4.5);
    Object.defineProperty(audio, "error", { configurable: true, value: { code: 2 } });
    fireEvent.error(audio);
    if (mode === "manual") {
      fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
      expect(play).toHaveBeenCalledTimes(2);
    } else {
      await act(async () => { jest.advanceTimersByTime(8000); });
      expect(play).toHaveBeenCalledTimes(1);
    }
    expect(load).toHaveBeenCalledTimes(1);
    Object.defineProperty(audio, "error", { configurable: true, value: null });
    audio.currentTime = 0;
    fireEvent.timeUpdate(audio);
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(4.5);
    expect(screen.getByText("第 2 段")).toBeVisible();
    expect(voiceApi.updateProgress).not.toHaveBeenCalled();
  });

  it("persists voice and speed changes before rebuilding the chapter audio", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("button", { name: "查看全部中文音色" }));
    fireEvent.click(within(screen.getByRole("dialog", { name: "全部中文音色" })).getByRole("button", { name: "选择青涩青年音色" }));
    fireEvent.change(within(screen.getByRole("dialog", { name: "朗读设置" })).getByRole("combobox", { name: "语速" }), { target: { value: "1.25" } });

    expect(voiceApi.updateSettings).toHaveBeenCalledWith({ selected_voice_color: "male-qn-qingse" });
    expect(voiceApi.updateSettings).toHaveBeenCalledWith({ selected_speed: 1.25 });
    await waitFor(() => expect(voiceApi.requestReading).toHaveBeenLastCalledWith(expect.objectContaining({ voice_id: "male-qn-qingse", speed: 1.25 }), expect.any(AbortSignal)));
  });

  it("shows a clean Chinese voice picker with searchable Mandarin and Cantonese catalog", async () => {
    renderExperience();

    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    expect(await screen.findByText("少女音色")).toBeVisible();
    expect(screen.queryByText("warm_female")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "查看全部中文音色" }));
    expect(screen.getByRole("dialog", { name: "全部中文音色" })).toBeInTheDocument();

    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "温润" } });
    expect(screen.getByRole("button", { name: "选择温润男声" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "试听温润男声" })).toBeInTheDocument();
    expect(within(screen.getByRole("dialog", { name: "全部中文音色" })).queryByRole("button", { name: "选择青涩青年音色" })).not.toBeInTheDocument();

    fireEvent.change(screen.getByRole("searchbox"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("tab", { name: "粤语" }));
    expect(screen.getByRole("button", { name: "选择温柔女声" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "试听温柔女声" })).toBeInTheDocument();
    expect(within(screen.getByRole("dialog", { name: "全部中文音色" })).queryByRole("button", { name: "选择青涩青年音色" })).not.toBeInTheDocument();
  });

  it("waits for metadata before applying a cross-paragraph seek and refines chapter duration from the media", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const firstAudio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(firstAudio, "currentTime", { configurable: true, writable: true, value: 0 });

    fireEvent.change(screen.getByLabelText("朗读进度"), { target: { value: "5000" } });

    expect(firstAudio.currentTime).toBe(0);
    const audio = document.querySelector("audio") as HTMLAudioElement;
    expect(audio).toBe(firstAudio);
    Object.defineProperty(audio, "duration", { configurable: true, value: 10 });

    fireEvent.loadedMetadata(audio);

    expect(audio.currentTime).toBe(5);
    expect(screen.getByLabelText("朗读进度")).toHaveAttribute("max", "10000");
  });

  it("applies a same-paragraph seek immediately and resumes when metadata is already available", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "readyState", {
      configurable: true,
      value: HTMLMediaElement.HAVE_METADATA,
    });
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 0.5,
    });
    fireEvent.canPlay(audio);
    fireEvent.playing(audio);
    play.mockClear();

    fireEvent.change(screen.getByLabelText("朗读进度"), { target: { value: "1000" } });

    expect(audio.currentTime).toBe(1);
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("hands playback to another reader and suppresses the old stall recovery", async () => {
    jest.useFakeTimers();
    const first = renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const old = first.container.querySelector("audio")!;
    fireEvent.playing(old);
    fireEvent.stalled(old);
    const second = renderExperience(undefined, { context: { ...context, game_id: 99 } });
    await waitFor(() => expect(play).toHaveBeenCalledTimes(2));
    const current = second.container.querySelector("audio")!;
    fireEvent.playing(current);
    expect(old.muted).toBe(true);
    expect(current.muted).toBe(false);
    expect(within(first.container).getByText("已暂停")).toBeVisible();
    fireEvent.playing(old);
    fireEvent.canPlay(old);
    act(() => { window.dispatchEvent(new Event("pagehide")); });
    expect(current.muted).toBe(true);
    await act(async () => { jest.advanceTimersByTime(16_000); });
    expect(load).not.toHaveBeenCalled();
    expect(play).toHaveBeenCalledTimes(2);
  });

  it("keeps system speech as the sole player after retrying an unconfirmed read", async () => {
    jest.useFakeTimers();
    const { spoken, restore } = captureBrowserNarration();
    const late = deferred<Awaited<ReturnType<typeof voiceApi.requestReading>>>();
    voiceApi.requestReading.mockReturnValueOnce(late.promise);
    try {
      renderExperience();
      await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(1));
      await act(async () => { jest.advanceTimersByTime(2_000); });
      fireEvent.click(screen.getByRole("button", { name: "使用系统朗读" }));
      fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
      act(() => spoken[0].onstart?.(new Event("start") as SpeechSynthesisEvent));
      await act(async () => late.reject(new DOMException("timeout", "AbortError")));
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "重试高质量语音" })); });
      expect(voiceApi.requestReading).toHaveBeenLastCalledWith(expect.objectContaining({
        include_progress: true, force_retry: false,
      }), expect.any(AbortSignal));
      expect(play).not.toHaveBeenCalled();
      expect(spoken).toHaveLength(1);
      fireEvent.click(screen.getByRole("button", { name: "恢复原音色" }));
      expect(play).not.toHaveBeenCalled();
      act(() => spoken[0].onend?.(new Event("end") as SpeechSynthesisEvent));
      expect(play).toHaveBeenCalledTimes(1);
      expect(screen.getByText("第 2 段")).toBeVisible();
    } finally { restore(); }
  });

  it("offers system speech during a slow read and never starts a second voice on its late response", async () => {
    jest.useFakeTimers();
    const { spoken, restore } = captureBrowserNarration();
    const late = deferred<Awaited<ReturnType<typeof voiceApi.requestReading>>>();
    voiceApi.requestReading.mockReturnValueOnce(late.promise);
    try {
      renderExperience();
      await waitFor(() => expect(voiceApi.requestReading).toHaveBeenCalledTimes(1));
      await act(async () => { jest.advanceTimersByTime(2_000); });
      fireEvent.click(screen.getByRole("button", { name: "使用系统朗读" }));
      fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
      act(() => spoken[0].onstart?.(new Event("start") as SpeechSynthesisEvent));
      await act(async () => late.resolve({ job_id: 19, status: "ready", segments, progress: {
        paragraph_index: 1, position_ms: 500,
      } } as never));
      expect(play).not.toHaveBeenCalled();
      expect(spoken).toHaveLength(1);
      expect(screen.getByText("第 1 段")).toBeVisible();
      expect(screen.getByRole("button", { name: "恢复原音色" })).toBeVisible();
    } finally { restore(); }
  });

  it("distinguishes autoplay rejection from manual playing and actual clock progress", async () => {
    play.mockRejectedValueOnce(new DOMException("Tap required", "NotAllowedError"));
    renderExperience();
    await screen.findByText("语音已就绪，点播放继续朗读");
    const codes = () => jest.mocked(reportDiagnostic).mock.calls.map(([code]) => code);
    expect(codes()).toEqual(["voice_autoplay_attempt", "voice_autoplay_blocked"]);
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "paused", { value: false });
    fireEvent.playing(audio);
    fireEvent.playing(audio);
    fireEvent.seeking(audio);
    audio.currentTime = 1;
    fireEvent.seeked(audio);
    fireEvent.timeUpdate(audio);
    expect(codes().slice(2)).toEqual(["voice_manual_attempt", "voice_manual_playing"]);
    audio.currentTime = 1.2;
    fireEvent.timeUpdate(audio);
    audio.currentTime = 1.4;
    fireEvent.timeUpdate(audio);
    expect(codes().slice(4)).toEqual(["voice_manual_progress"]);
    expect(reportDiagnostic).toHaveBeenLastCalledWith("voice_manual_progress", expect.objectContaining({
      durationMs: expect.any(Number), gameId: 42, jobId: 19, outcome: "success",
    }));
    expect(JSON.stringify(jest.mocked(reportDiagnostic).mock.calls)).not.toMatch(/第一段故事|\.mp3/);
  });

  it("checks the device clock before a watchdog reload when background timeupdates stopped", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    Object.defineProperty(audio, "paused", { value: false });
    fireEvent.playing(audio);
    audio.currentTime = 1;
    fireEvent.timeUpdate(audio);
    fireEvent.stalled(audio);
    // Safari's media process continued while the page was suspended.
    await act(async () => { jest.advanceTimersByTime(2_000); });
    audio.currentTime = 8.5;
    await act(async () => { jest.advanceTimersByTime(6_000); });
    expect(load).not.toHaveBeenCalled();
    expect(play).toHaveBeenCalledTimes(1);
    expect(screen.getByText("朗读中")).toBeVisible();
    await act(async () => { jest.advanceTimersByTime(8_000); });
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("does not start a queued scene after a different reader takes over during a gap", async () => {
    const pending = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
    const scenes = segments.map((segment, index) => ({ ...segment, audio_url: `/scene-${index}.mp3` }));
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "processing", progress: null,
      segments: [scenes[0], { ...scenes[1], audio_url: null, status: "queued" }],
    } as never);
    voiceApi.getJob.mockReturnValueOnce(pending.promise);
    const first = renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const old = first.container.querySelector("audio")!;
    fireEvent.playing(old);
    fireEvent.ended(old);
    const second = renderExperience(undefined, { context: { ...context, game_id: 99 } });
    await waitFor(() => expect(play).toHaveBeenCalledTimes(2));
    const current = second.container.querySelector("audio")!;
    fireEvent.playing(current);
    await act(async () => pending.resolve({ job_id: 19, status: "ready", segments: scenes } as never));
    const next = first.container.querySelector("audio")!;
    fireEvent.canPlay(next);
    expect(play).toHaveBeenCalledTimes(2);
    expect(next.muted).toBe(true);
    expect(current.muted).toBe(false);
    expect(within(first.container).getByText("已暂停")).toBeVisible();
  });

  it("resumes from the checkpoint before requesting sound, even if load resets the clock", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    fireEvent.loadedMetadata(audio);
    fireEvent.playing(audio);
    audio.currentTime = 2.75;
    fireEvent.timeUpdate(audio);
    const starts: number[] = [];
    load.mockImplementationOnce(() => { audio.currentTime = 0; });
    play.mockImplementationOnce(() => { starts.push(audio.currentTime); return Promise.resolve(); });
    fireEvent.stalled(audio);
    await act(async () => { jest.advanceTimersByTime(8_000); });
    expect(starts).toEqual([2.75]);
    audio.currentTime = 0;
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(2.75);
    fireEvent.canPlay(audio);
    expect(play).toHaveBeenCalledTimes(2);
  });

  it("invalidates late rejections after a stalled reconnect and routes both buttons through one retry", async () => {
    jest.useFakeTimers();
    const pending = deferred<void>();
    play.mockResolvedValueOnce(undefined).mockReturnValueOnce(pending.promise);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    fireEvent.playing(audio);
    fireEvent.stalled(audio);
    await act(async () => { jest.advanceTimersByTime(16_000); });
    await act(async () => pending.reject(new DOMException("aborted", "AbortError")));
    expect(audio.muted).toBe(true);
    expect(screen.queryByText("朗读未能开始，请点播放重试")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    expect(screen.queryByRole("button", { name: "网络不稳定，继续朗读" })).toBeNull();
    expect(play).toHaveBeenCalledTimes(3);
    expect(audio.muted).toBe(false);
    fireEvent.canPlay(audio);
    fireEvent.playing(audio);
    expect(play).toHaveBeenCalledTimes(3);
  });

  it("stops the outgoing decoder and coalesces a tap during automatic reconnection", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio")!;
    fireEvent.playing(audio);
    audio.currentTime = 1.75;
    fireEvent.timeUpdate(audio);
    fireEvent.stalled(audio);
    pause.mockClear();
    await act(async () => { jest.advanceTimersByTime(8_000); });
    expect(pause.mock.instances).toContain(audio);
    expect(pause.mock.invocationCallOrder[0]).toBeLessThan(load.mock.invocationCallOrder[0]);
    expect(load).toHaveBeenCalledTimes(1);
    expect(play).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole("button", { name: "网络不稳定，继续朗读" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
    fireEvent.playing(audio);
    fireEvent.canPlay(audio);
    await act(async () => { jest.advanceTimersByTime(16_000); });
    expect(screen.getByText("已暂停")).toBeVisible();
    expect(play).toHaveBeenCalledTimes(2);
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("keeps an inactive mobile buffer silent even if its native player resumes by itself", async () => {
    voiceApi.requestReading.mockResolvedValueOnce({ job_id: 19, status: "ready", progress: null,
      segments: segments.map((segment, index) => ({ ...segment, audio_url: `/scene-${index}.mp3` })),
    } as never);
    renderExperience();
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const first = document.querySelector("audio")!;
    markFirstSceneBuffered(first);
    fireEvent.playing(first);
    const next = document.querySelectorAll("audio")[1];
    expect(first.muted).toBe(false);
    expect(next.muted).toBe(true);
    fireEvent.playing(next);
    expect(pause.mock.instances).toContain(next);
    expect(screen.getByText("第 1 段")).toBeVisible();
    fireEvent.ended(first);
    expect(first.muted).toBe(true);
    expect(next.muted).toBe(false);
    expect(play.mock.instances).toEqual([first, next]);
  });

  it("stops a pending browser utterance when switching back before speech starts", async () => {
    const { spoken, restore } = captureBrowserNarration();
    const done = deferred<Awaited<ReturnType<typeof voiceApi.getJob>>>();
    voiceApi.getJob.mockReturnValueOnce(done.promise);
    try {
      renderExperience();
      fireEvent.click(await screen.findByRole("button", { name: "使用系统朗读" }));
      fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
      expect(spoken).toHaveLength(1);
      await act(async () => done.resolve({ job_id: 19, status: "ready", segments } as never));
      (window.speechSynthesis.cancel as jest.Mock).mockClear();
      fireEvent.click(screen.getByRole("button", { name: "恢复原音色" }));
      expect(window.speechSynthesis.cancel).toHaveBeenCalledTimes(1);
      await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
      act(() => { spoken[0].onend?.(new Event("end") as SpeechSynthesisEvent); });
      expect(spoken).toHaveLength(1);
      expect(screen.getByText("第 1 段")).toBeVisible();
    } finally { restore(); }
  });

  it.each([false, true])("recovers a stall and resumes manually (already buffered: %s)", async (buffered) => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "duration", { configurable: true, value: 10 });
    fireEvent.loadedMetadata(audio);
    Object.defineProperty(audio, "currentTime", { configurable: true, writable: true, value: 1.75 });

    fireEvent.stalled(audio);
    await act(async () => {
      jest.advanceTimersByTime(7_999);
    });
    expect(load).not.toHaveBeenCalled();

    await act(async () => {
      jest.advanceTimersByTime(1);
    });
    expect(load).toHaveBeenCalledTimes(1);
    expect(reportDiagnostic).toHaveBeenCalledWith("voice_media_automatic_recovery", expect.objectContaining({ gameId: 42, jobId: 19, phase: "playback" }));
    expect(play).toHaveBeenCalledTimes(2);
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(1.75);
    fireEvent.canPlay(audio);
    await waitFor(() => expect(play).toHaveBeenCalledTimes(2));

    fireEvent.stalled(audio);
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });

    expect(await screen.findByRole("button", { name: "网络不稳定，继续朗读" })).toBeInTheDocument();
    if (buffered) {
      Object.defineProperty(audio, "readyState", { configurable: true, value: HTMLMediaElement.HAVE_FUTURE_DATA });
    }
    fireEvent.click(screen.getByRole("button", { name: "网络不稳定，继续朗读" }));
    expect(load).toHaveBeenCalledTimes(buffered ? 1 : 2);
    expect(play).toHaveBeenCalledTimes(3);
    if (!buffered) {
      fireEvent.loadedMetadata(audio);
      fireEvent.canPlay(audio);
    }
    expect(audio.currentTime).toBe(1.75);
    expect(play).toHaveBeenCalledTimes(3);
    jest.useRealTimers();
  });

  it("recovers when playback silently stops advancing without media stall events", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "duration", { configurable: true, value: 10 });
    fireEvent.loadedMetadata(audio);
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 1.75,
    });
    fireEvent.playing(audio);
    fireEvent.timeUpdate(audio);

    await act(async () => {
      jest.advanceTimersByTime(7_999);
    });
    expect(load).not.toHaveBeenCalled();

    await act(async () => {
      jest.advanceTimersByTime(1);
    });

    expect(load).toHaveBeenCalledTimes(1);
    expect(screen.getByText("网络不稳定，正在重新连接朗读")).toBeVisible();
    expect(screen.queryByRole("button", { name: "网络不稳定，继续朗读" })).toBeNull();
    audio.currentTime = 0;
    fireEvent.loadedMetadata(audio);
    expect(audio.currentTime).toBe(1.75);
  });

  it("keeps extending the silent-stall deadline while playback advances", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 1,
    });
    fireEvent.playing(audio);
    fireEvent.timeUpdate(audio);
    await act(async () => {
      jest.advanceTimersByTime(7_000);
    });

    audio.currentTime = 2;
    fireEvent.timeUpdate(audio);
    await act(async () => {
      jest.advanceTimersByTime(7_000);
    });

    expect(load).not.toHaveBeenCalled();
  });

  it("stops automatic reload loops after a second silent stall and lets the listener retry", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "duration", { configurable: true, value: 10 });
    fireEvent.loadedMetadata(audio);
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 1.75,
    });
    fireEvent.playing(audio);
    fireEvent.timeUpdate(audio);
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });
    expect(load).toHaveBeenCalledTimes(1);

    audio.currentTime = 0;
    fireEvent.loadedMetadata(audio);
    fireEvent.canPlay(audio);
    fireEvent.playing(audio);
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });

    expect(load).toHaveBeenCalledTimes(1);
    const retry = screen.getByRole("button", { name: "网络不稳定，继续朗读" });
    fireEvent.click(retry);
    expect(load).toHaveBeenCalledTimes(2);
    expect(play).toHaveBeenCalledTimes(3);
  });

  it("cancels the silent-stall deadline when the listener pauses", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const audio = document.querySelector("audio") as HTMLAudioElement;
    fireEvent.playing(audio);
    fireEvent.click(screen.getByRole("button", { name: "暂停朗读" }));
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });

    expect(load).not.toHaveBeenCalled();
  });

  it("does not let a silent-stall deadline reload a newer paragraph", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const firstAudio = document.querySelector("audio") as HTMLAudioElement;
    fireEvent.playing(firstAudio);
    await act(async () => { jest.advanceTimersByTime(4000); });
    fireEvent.click(screen.getByRole("button", { name: "第二段故事。" }));
    await waitFor(() => expect(screen.getByText("第 2 段", { exact: true })).toBeInTheDocument());
    const chapterAudio = document.querySelector('audio[data-active="true"]');
    expect(chapterAudio).toBe(firstAudio);
    expect(chapterAudio).toHaveAttribute("src", "/api/voice-reading/audio/chapter.mp3");
    await act(async () => {
      jest.advanceTimersByTime(4_000);
    });

    expect(load).not.toHaveBeenCalled();
    fireEvent.loadedMetadata(firstAudio);
    expect(firstAudio.currentTime).toBe(4);
    fireEvent.playing(firstAudio);
    await act(async () => { jest.advanceTimersByTime(4000); });
    expect(load).not.toHaveBeenCalled();
  });

  it("cancels the silent-stall deadline when the voice changes", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const audio = document.querySelector("audio") as HTMLAudioElement;
    fireEvent.playing(audio);
    fireEvent.click(screen.getByRole("button", { name: "朗读设置" }));
    fireEvent.click(screen.getByRole("button", { name: "查看全部中文音色" }));
    fireEvent.click(within(screen.getByRole("dialog", { name: "全部中文音色" })).getByRole("button", { name: "选择青涩青年音色" }));
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });

    expect(load).not.toHaveBeenCalled();
  });

  it("cancels the silent-stall deadline when the speed changes", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const audio = document.querySelector("audio") as HTMLAudioElement;
    fireEvent.playing(audio);
    fireEvent.change(screen.getByLabelText("语速"), { target: { value: "1.25" } });
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });

    expect(load).not.toHaveBeenCalled();
  });

  it("preserves a confirmed resume position across consecutive failures before metadata", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "duration", { configurable: true, value: 10 });
    fireEvent.loadedMetadata(audio);
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 1.75,
    });

    fireEvent.stalled(audio);
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });
    expect(load).toHaveBeenCalledTimes(1);

    audio.currentTime = 0;
    fireEvent.error(audio);
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });
    fireEvent.click(screen.getByRole("button", { name: "网络不稳定，继续朗读" }));
    expect(load).toHaveBeenCalledTimes(2);

    fireEvent.loadedMetadata(audio);

    expect(audio.currentTime).toBe(1.75);
    jest.useRealTimers();
  });

  it("does not postpone the eight-second watchdog when waiting, error, and stalled repeat", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;

    fireEvent.waiting(audio);
    await act(async () => {
      jest.advanceTimersByTime(4_000);
    });
    fireEvent.error(audio);
    fireEvent.stalled(audio);
    await act(async () => {
      jest.advanceTimersByTime(3_999);
    });
    expect(load).not.toHaveBeenCalled();

    await act(async () => {
      jest.advanceTimersByTime(1);
    });
    expect(load).toHaveBeenCalledTimes(1);
  });

  it("starts only one play request when canplay fires repeatedly", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;

    fireEvent.canPlay(audio);
    fireEvent.playing(audio);
    fireEvent.canPlay(audio);

    expect(play).toHaveBeenCalledTimes(1);
  });

  it("keeps a canplay arriving at commit in the same playback generation", async () => {
    // The parent profiler sees the committed audio after layout but before passive effects.
    let source: HTMLAudioElement | null = null;
    const notifyWhenMounted = () => {
      if (source) return;
      source = document.querySelector("audio");
      source?.dispatchEvent(new Event("canplay"));
    };
    await act(async () => {
      render(
        <Profiler id="listener" onRender={notifyWhenMounted}>
          <StoryListeningExperience
            context={context}
            storyText={context.text}
            options={[]}
            onSelectChoice={() => {}}
          />
        </Profiler>,
      );
    });

    expect(source).not.toBeNull();
    expect(play).toHaveBeenCalledTimes(1);
    expect(pause.mock.instances).not.toContain(source);
  });

  it("does not replay after a fulfilled request when the current media is already unpaused", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;

    fireEvent.canPlay(audio);
    await act(async () => {});
    Object.defineProperty(audio, "paused", { configurable: true, value: false });
    fireEvent.canPlay(audio);

    expect(play).toHaveBeenCalledTimes(1);
  });

  it("keeps a delayed autoplay promise from pausing a paragraph seek on the same chapter", async () => {
    const delayedPlay = deferred<void>();
    play.mockImplementationOnce(() => delayedPlay.promise).mockResolvedValueOnce(undefined);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "readyState", {
      configurable: true,
      value: HTMLMediaElement.HAVE_METADATA,
    });
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 0,
    });

    fireEvent.canPlay(audio);
    expect(play).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "第二段故事。" }));
    expect(audio.currentTime).toBe(4);
    expect(play).toHaveBeenCalledTimes(2);

    pause.mockClear();
    await act(async () => {
      delayedPlay.resolve();
    });

    expect(pause).not.toHaveBeenCalled();
  });

  it("pauses delayed playback after a daily choice or unmount", async () => {
    const choicePlay = deferred<void>();
    play.mockImplementationOnce(() => choicePlay.promise);
    const { onSelectChoice, unmount } = renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;
    fireEvent.canPlay(audio);
    expect(play).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: /推开那扇门/ }));
    expect(onSelectChoice).toHaveBeenCalledWith(0);
    pause.mockClear();
    fireEvent.canPlay(audio);
    await act(async () => {
      choicePlay.resolve();
    });
    // The chapter was skipped before a playing event. Preparing empty
    // players for the next chapter must not restart this pending source.
    expect(play.mock.instances.filter(player => player.hasAttribute("src"))).toEqual([audio]);
    expect(pause).toHaveBeenCalledTimes(1);

    const unmountPlay = deferred<void>();
    play.mockImplementationOnce(() => unmountPlay.promise);
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    expect(play.mock.instances.filter(player => player.hasAttribute("src"))).toEqual([audio, audio]);
    unmount();
    pause.mockClear();
    await act(async () => {
      unmountPlay.resolve();
    });
    expect(pause).toHaveBeenCalledTimes(1);
  });

  it("does not let an old same-element recovery play promise pause a newer manual recovery", async () => {
    jest.useFakeTimers();
    const oldPlay = deferred<void>();
    const manualPlay = deferred<void>();
    play.mockResolvedValueOnce(undefined)
      .mockImplementationOnce(() => oldPlay.promise)
      .mockImplementationOnce(() => manualPlay.promise);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;

    fireEvent.canPlay(audio);
    fireEvent.stalled(audio);
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });
    fireEvent.stalled(audio);
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });
    fireEvent.click(screen.getByRole("button", { name: "网络不稳定，继续朗读" }));
    expect(play).toHaveBeenCalledTimes(3);

    pause.mockClear();
    await act(async () => {
      oldPlay.resolve();
    });
    expect(pause).not.toHaveBeenCalled();

    await act(async () => {
      manualPlay.resolve();
      fireEvent.playing(audio);
    });
    expect(screen.getByRole("button", { name: "暂停朗读" })).toBeInTheDocument();
  });

  it("restarts the complete chapter when replay is selected after ended", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    await waitFor(() => expect(play).toHaveBeenCalledTimes(1));
    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "currentTime", { configurable: true, writable: true, value: 9 });

    fireEvent.ended(audio);
    fireEvent.click(screen.getByRole("button", { name: "关闭选项" }));
    fireEvent.ended(audio);
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));

    expect(audio.currentTime).toBe(0);
    expect(play).toHaveBeenCalledTimes(2);
  });

  it("uses a user click to supersede pending autoplay without letting its old promise pause playback", async () => {
    const autoPlay = deferred<void>();
    const clickedPlay = deferred<void>();
    play.mockImplementationOnce(() => autoPlay.promise).mockImplementationOnce(() => clickedPlay.promise);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;

    fireEvent.canPlay(audio);
    expect(play).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    expect(play).toHaveBeenCalledTimes(2);
    expect(pause.mock.instances).toContain(audio);
    expect(pause.mock.invocationCallOrder.at(-1)).toBeLessThan(play.mock.invocationCallOrder[1]);

    pause.mockClear();
    await act(async () => {
      autoPlay.resolve();
    });
    expect(pause).not.toHaveBeenCalled();

    await act(async () => {
      clickedPlay.resolve();
      fireEvent.playing(audio);
    });
    expect(screen.getByRole("button", { name: "暂停朗读" })).toBeInTheDocument();
  });

  it("keeps a same-element seek from letting an old play promise pause the new request", async () => {
    const oldPlay = deferred<void>();
    const seekPlay = deferred<void>();
    play.mockImplementationOnce(() => oldPlay.promise).mockImplementationOnce(() => seekPlay.promise);
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "readyState", {
      configurable: true,
      value: HTMLMediaElement.HAVE_METADATA,
    });
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 0,
    });

    fireEvent.canPlay(audio);
    fireEvent.change(screen.getByLabelText("朗读进度"), { target: { value: "1000" } });
    expect(audio.currentTime).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "播放朗读" }));
    expect(play).toHaveBeenCalledTimes(2);

    pause.mockClear();
    await act(async () => {
      oldPlay.resolve();
    });
    expect(pause).not.toHaveBeenCalled();
    await act(async () => {
      seekPlay.resolve();
      fireEvent.playing(audio);
    });
    expect(screen.getByRole("button", { name: "暂停朗读" })).toBeInTheDocument();
  });

  it("does not reload when a short waiting period returns to playing", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;

    fireEvent.waiting(audio);
    await act(async () => {
      jest.advanceTimersByTime(2_000);
    });
    fireEvent.playing(audio);
    await act(async () => {
      jest.advanceTimersByTime(6_000);
    });

    expect(load).not.toHaveBeenCalled();
    jest.useRealTimers();
  });

  it("persists paragraph-local progress when the chapter clock crosses a cue", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 4.5,
    });

    fireEvent.timeUpdate(audio);

    expect(await screen.findByText("第 2 段")).toBeInTheDocument();
    expect(voiceApi.updateProgress).toHaveBeenCalledWith(
      expect.objectContaining({ paragraph_index: 1, position_ms: 500 }),
    );
  });

  it("keeps the first paragraph active during leading silence before its cue", async () => {
    voiceApi.getJob.mockResolvedValue({
      job_id: 19,
      status: "ready",
      playback_mode: "audio",
      provider: "minimax",
      model: "speech-2.8-turbo",
      message: "",
      segments: [
        { ...segments[0], start_ms: 250 },
        { ...segments[1], start_ms: 4_250 },
      ],
    });
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const firstParagraph = await screen.findByRole("button", {
      name: "第一段故事。",
    });
    const secondParagraph = await screen.findByRole("button", {
      name: "第二段故事。",
    });
    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 0.1,
    });

    fireEvent.timeUpdate(audio);

    expect(firstParagraph).toHaveAttribute("aria-current", "true");
    expect(secondParagraph).not.toHaveAttribute("aria-current", "true");
  });

  it("keeps one chapter audio playing while the active paragraph cue changes", async () => {
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));

    const [chapterAudio] = Array.from(document.querySelectorAll("audio"));
    expect(document.querySelectorAll("audio")).toHaveLength(1);
    expect(chapterAudio).toHaveAttribute("src", "/api/voice-reading/audio/chapter.mp3");
    Object.defineProperty(chapterAudio, "currentTime", {
      configurable: true,
      writable: true,
      value: 4.05,
    });
    play.mockClear();
    pause.mockClear();
    load.mockClear();

    fireEvent.timeUpdate(chapterAudio);

    await waitFor(() => expect(screen.getByText("第 2 段")).toBeInTheDocument());
    expect(document.querySelector("audio")).toBe(chapterAudio);
    expect(play).not.toHaveBeenCalled();
    expect(pause).not.toHaveBeenCalled();
    expect(load).not.toHaveBeenCalled();
  });

  it("keeps the silent-stall watchdog armed after crossing into the next paragraph cue", async () => {
    jest.useFakeTimers();
    renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;
    Object.defineProperty(audio, "currentTime", {
      configurable: true,
      writable: true,
      value: 1,
    });
    fireEvent.playing(audio);
    fireEvent.timeUpdate(audio);

    audio.currentTime = 4.1;
    fireEvent.timeUpdate(audio);
    expect(await screen.findByText("第 2 段")).toBeInTheDocument();

    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });

    expect(load).toHaveBeenCalledTimes(1);
  });

  it("cancels a pending recovery when the listener selects a daily choice", async () => {
    jest.useFakeTimers();
    const { onSelectChoice } = renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;

    fireEvent.playing(audio);
    fireEvent.click(await screen.findByRole("button", { name: /推开那扇门/ }));
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });

    expect(onSelectChoice).toHaveBeenCalledWith(0);
    expect(load).not.toHaveBeenCalled();
    jest.useRealTimers();
  });

  it("cancels a pending recovery when the listening experience unmounts", async () => {
    jest.useFakeTimers();
    const { unmount } = renderExperience();
    await waitFor(() => expect(voiceApi.getJob).toHaveBeenCalledWith(19, expect.any(AbortSignal)));
    const audio = document.querySelector("audio") as HTMLAudioElement;

    fireEvent.playing(audio);
    unmount();
    await act(async () => {
      jest.advanceTimersByTime(8_000);
    });

    expect(load).not.toHaveBeenCalled();
    jest.useRealTimers();
  });
});
