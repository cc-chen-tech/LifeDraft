/**
 * HistorySceneImage Component Tests
 * Tests the historical scene image display with all states
 */
import React from "react";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HistorySceneImage } from "@/components/game/HistorySceneImage";
import { useSceneImageStore } from "@/stores/useSceneImageStore";
import { useImageStore } from "@/stores/useImageStore";
import { jsonResponse } from "@/__tests__/helpers/fetch";
import { useGameStore } from "@/stores/useGameStore";

jest.mock("@/lib/remote-log", () => ({ reportDiagnostic: jest.fn() }));

describe("HistorySceneImage", () => {
  const baseProps = {
    sceneImage: null as {
      image_url: string;
      scene_description: string;
      scene_id: number;
      created_at?: string;
    } | null,
    isLoading: false,
    isGenerating: false,
    isRegenerating: false,
    week: 0,
    round: 0,
    storyText: "Test story text",
    onGenerate: jest.fn().mockResolvedValue(undefined),
    onRegenerate: jest.fn().mockResolvedValue(undefined),
  };

  beforeEach(() => {
    jest.clearAllMocks();
    useSceneImageStore.setState({ historySceneError: null });
    useGameStore.setState({ enableSceneImage: true });
  });

  describe("Disabled state", () => {
    it("returns null when enableSceneImage is false", () => {
      useGameStore.setState({ enableSceneImage: false });

      const { container } = render(<HistorySceneImage {...baseProps} />);
      expect(container.firstChild).toBeNull();
    });
  });

  describe("Generating state", () => {
    it("shows generating UI when isGenerating is true", () => {
      const { container } = render(
        <HistorySceneImage {...baseProps} isGenerating={true} />
      );
      const status = screen.getByRole("status");
      expect(status).toHaveTextContent("正在绘制历史场景插画");
      expect(status).not.toHaveTextContent("AI");
      expect(status.querySelector(".animate-pulse")).toBeNull();
      expect(status.querySelector(".rounded-full")).toBeNull();
      expect(container.querySelector('[data-slot="card"]')).toBeNull();
      expect(container.querySelector('[data-slot="history-scene-state"]')).toHaveClass(
        'border-y',
        'bg-transparent',
        'shadow-none',
      );
    });
  });

  describe("Loading state", () => {
    it("shows loading when isLoading and no sceneImage", () => {
      render(<HistorySceneImage {...baseProps} isLoading={true} />);
      expect(screen.getByText("正在加载场景插画...")).toBeInTheDocument();
    });
  });

  describe("Empty state (no image)", () => {
    it("only blocks the rejected historical story and portrait, even after a current scene failure", async () => {
      const originalFetch = global.fetch;
      const images = useImageStore.getState();
      images.setPlayerImages([{ image_id: 11, image_url: "/portrait.png" }]);
      const store = useSceneImageStore.getState();
      const rejection = (message: string) => jsonResponse({
        detail: { code: "image_content_rejected", retryable: false, message },
      }, 422);
      global.fetch = jest.fn()
        .mockResolvedValueOnce(rejection("当前章节审核失败"))
        .mockResolvedValueOnce(rejection("历史章节审核失败"))
        .mockResolvedValueOnce(rejection("当前章节再次审核失败"));
      try {
        await store.fetchRoundSceneImage(9, 0, 0, "result");
        const view = render(<HistorySceneImage {...baseProps} gameId={9} />);
        expect(screen.getByRole("button", { name: "生成场景插画" })).toBeEnabled();

        await act(async () => {
          await expect(store.generateHistorySceneImage({
            gameId: 9, week: 0, round: 0, storyText: baseProps.storyText,
            characterSettings: {}, playerName: "主角", enableSceneImage: true,
          })).rejects.toMatchObject({ code: "image_content_rejected" });
          await store.fetchRoundSceneImage(9, 0, 0, "result");
        });
        expect(screen.getByText("历史章节审核失败")).toBeVisible();
        expect(screen.queryByRole("button", { name: "生成场景插画" })).toBeNull();

        view.rerender(<HistorySceneImage {...baseProps} gameId={9} storyText="改过的章节" />);
        expect(screen.getByRole("button", { name: "生成场景插画" })).toBeEnabled();
      } finally {
        global.fetch = originalFetch;
        act(() => store.clearImageCache());
      }
    });

    it("shows generate button when no scene image", () => {
      const { container } = render(<HistorySceneImage {...baseProps} />);
      expect(screen.getByText("该轮次暂无场景插画")).toBeInTheDocument();
      expect(container.querySelector('[data-slot="card"]')).toBeNull();
      expect(screen.getByRole('button', { name: '生成场景插画' })).toHaveAttribute(
        'data-size',
        'touch',
      );
    });

    it("calls onGenerate when clicking generate button", async () => {
      const onGenerate = jest.fn().mockResolvedValue(undefined);
      const user = userEvent.setup();
      render(
        <HistorySceneImage {...baseProps} onGenerate={onGenerate} />
      );

      await user.click(screen.getByText("生成场景插画"));
      expect(onGenerate).toHaveBeenCalledWith(0, 0, "Test story text");
    });

    it("shows loading state instead of generate button when loading", () => {
      render(
        <HistorySceneImage
          {...baseProps}
          isLoading={true}
        />
      );
      // When loading with no sceneImage, should show loading text, not generate button
      expect(screen.getByText("正在加载场景插画...")).toBeInTheDocument();
      expect(screen.queryByText("生成场景插画")).not.toBeInTheDocument();
    });
  });

  describe("Image display", () => {
    const sceneImage = {
      image_url: "https://example.com/scene.jpg",
      scene_description: "A beautiful landscape scene",
      scene_id: 1,
      created_at: "2025-01-01T00:00:00Z",
    };

    it("renders a flat historical figure with caption metadata instead of a card", () => {
      const { container } = render(
        <HistorySceneImage
          {...baseProps}
          sceneImage={sceneImage}
          week={4}
          round={2}
        />
      );

      const figure = container.querySelector('figure[data-slot="history-scene-figure"]');
      expect(figure).toBeInTheDocument();
      expect(figure).toHaveClass(
        'rounded-none',
        'border-y',
        'bg-transparent',
        'shadow-none',
      );
      expect(container.querySelector('[data-slot="card"]')).toBeNull();
      expect(figure?.querySelector('figcaption')).toHaveTextContent('历史场景插画');
      expect(figure?.querySelector('figcaption')).toHaveTextContent('第 5 周 · 第 3 轮');

      const roundLabel = screen.getByText('第 5 周 · 第 3 轮');
      expect(roundLabel).not.toHaveClass('rounded', 'bg-black/50', 'text-white');
      expect(figure?.getAttribute('class')).not.toMatch(
        /(?:rounded-(?:lg|xl|2xl)|shadow-(?!none)|bg-card|drop-shadow)/,
      );
    });

    it("keeps the historical image action at a 44px touch target", () => {
      render(<HistorySceneImage {...baseProps} sceneImage={sceneImage} />);

      expect(screen.getByRole('button', { name: '修改图片' })).toHaveAttribute(
        'data-size',
        'touch',
      );
    });

    it("renders the image with src", () => {
      render(<HistorySceneImage {...baseProps} sceneImage={sceneImage} />);

      const img = document.querySelector("img");
      expect(img).toBeInTheDocument();
      expect(img?.getAttribute("src")).toContain("https://example.com/scene.jpg");
    });

    it("renders scene description", () => {
      render(<HistorySceneImage {...baseProps} sceneImage={sceneImage} />);
      const description = screen.getByText("A beautiful landscape scene");
      expect(description).toHaveClass("whitespace-normal", "break-words");
      expect(description).not.toHaveClass("line-clamp-2", "truncate");
    });

    it("shows week and round labels", () => {
      render(
        <HistorySceneImage
          {...baseProps}
          sceneImage={sceneImage}
          week={4}
          round={2}
        />
      );
      expect(screen.getByText("第 5 周 · 第 3 轮")).toBeInTheDocument();
    });

    it("shows image loading spinner initially", () => {
      render(<HistorySceneImage {...baseProps} sceneImage={sceneImage} />);
      // Image not loaded yet, there should be a Loader2 spinner
      expect(screen.getByText("A beautiful landscape scene")).toBeInTheDocument();
    });
  });

  describe("Image error handling", () => {
    const sceneImage = {
      image_url: "https://example.com/broken.jpg",
      scene_description: "Broken image scene",
      scene_id: 2,
    };

    it("retries only the failed image once, then accepts an explicit reload without clearing other scenes", () => {
      const clear = jest.spyOn(useGameStore.getState(), 'clearImageCache');
      try {
        render(<HistorySceneImage {...baseProps} sceneImage={sceneImage} />);
        const first = screen.getByRole("img");
        fireEvent.error(first);
        const automatic = screen.getByRole("img");
        expect(automatic).not.toBe(first);
        expect(screen.queryByText("图片加载失败")).not.toBeInTheDocument();
        fireEvent.error(automatic);
        expect(screen.getByRole("img")).toBe(automatic);
        const reload = screen.getByRole("button", { name: "重新加载" });
        expect(reload).toHaveAttribute("data-size", "touch");
        fireEvent.click(reload);
        const retried = screen.getByRole("img");
        expect(retried).not.toBe(automatic);
        fireEvent.load(retried);
        expect(screen.queryByText("图片加载失败")).not.toBeInTheDocument();
        expect(retried.parentElement).toHaveAttribute("data-reader-image", "ready");
        expect(clear).not.toHaveBeenCalled();
        expect(baseProps.onGenerate).not.toHaveBeenCalled();
      } finally {
        clear.mockRestore();
      }
    });

    it("retries a failed history lookup without proposing another generation until a real 404", async () => {
      const originalFetch = global.fetch;
      const store = useSceneImageStore.getState();
      global.fetch = jest.fn()
        .mockResolvedValueOnce(jsonResponse({ detail: "服务忙" }, 503))
        .mockResolvedValueOnce(jsonResponse({ detail: "Not found" }, 404));
      try {
        await store.fetchHistorySceneImage(9, 0, 0);
        render(<HistorySceneImage {...baseProps} gameId={9} />);
        expect(screen.queryByText("生成场景插画")).toBeNull();
        fireEvent.click(screen.getByRole("button", { name: "重新获取插画" }));
        expect(await screen.findByText("生成场景插画")).toBeVisible();
        expect(global.fetch).toHaveBeenCalledTimes(2);
        expect(baseProps.onGenerate).not.toHaveBeenCalled();
      } finally {
        global.fetch = originalFetch;
      }
    });

    it("shows a failed generation only on its own chapter and lets the user try again", () => {
      useSceneImageStore.setState({ historySceneError: {
        gameId: 8, week: 0, round: 0, kind: "generate", message: "生成超时，请重试",
      } });
      const view = render(<HistorySceneImage {...baseProps} gameId={8} />);
      expect(screen.getByRole("status")).toHaveTextContent("生成超时，请重试");
      expect(screen.getByRole("button", { name: "生成场景插画" })).toBeEnabled();
      view.rerender(<HistorySceneImage {...baseProps} gameId={9} />);
      expect(screen.queryByText("生成超时，请重试")).toBeNull();
    });
  });

  describe("Regenerate UI", () => {
    const sceneImage = {
      image_url: "https://example.com/scene.jpg",
      scene_description: "Scene for regenerate",
      scene_id: 3,
    };

    it("keeps the draft and image after failed redraw until a replacement arrives", async () => {
      const props = { ...baseProps, gameId: 8, sceneImage, dayIndex: 8, week: 3 };
      const view = render(<HistorySceneImage {...props} />);
      expect(screen.getByText("第 9 天")).toBeVisible();
      fireEvent.click(screen.getByRole("button", { name: "修改图片" }));
      const input = screen.getByRole("textbox");
      fireEvent.change(input, { target: { value: "只调整光线" } });
      await act(async () => { fireEvent.click(screen.getByText("确认生成")); });
      view.rerender(<HistorySceneImage {...props} isRegenerating />);
      expect(screen.getByRole("button", { name: "正在重绘" })).toBeDisabled();
      act(() => useSceneImageStore.setState({ historySceneError: {
        gameId: 8, week: 3, round: 0, message: "重绘失败，请稍后重试", kind: "regenerate",
      } }));
      view.rerender(<HistorySceneImage {...props} />);
      expect(screen.getByRole("alert")).toHaveTextContent("重绘失败");
      expect(screen.getByRole("textbox")).toHaveValue("只调整光线");
      expect(screen.getByRole("img")).toHaveAttribute("src", sceneImage.image_url);
      view.rerender(<HistorySceneImage {...props} sceneImage={{...sceneImage, image_url: "/new.jpg"}} />);
      expect(screen.queryByRole("textbox")).toBeNull();
      expect(screen.getByRole("img")).toHaveAttribute("src", "/new.jpg");
    });

    it("does not carry an edit draft into a different chapter", () => {
      const view = render(<HistorySceneImage {...baseProps} sceneImage={sceneImage} />);
      fireEvent.click(screen.getByText("修改图片"));
      fireEvent.change(screen.getByRole("textbox"), { target: { value: "换衣服" } });
      view.rerender(<HistorySceneImage {...baseProps} sceneImage={sceneImage} round={1} />);
      expect(screen.queryByRole("textbox")).toBeNull();
    });

    it("shows modify button when onRegenerate is provided", () => {
      render(
        <HistorySceneImage
          {...baseProps}
          sceneImage={sceneImage}
          onRegenerate={jest.fn().mockResolvedValue(undefined)}
        />
      );
      expect(screen.getByText("修改图片")).toBeInTheDocument();
    });

    it("does not show modify button when onRegenerate is not provided", () => {
      const props = { ...baseProps, sceneImage, onRegenerate: undefined };
      render(<HistorySceneImage {...props} />);
      expect(screen.queryByText("修改图片")).not.toBeInTheDocument();
    });

    it("shows regenerate input when clicking modify button", async () => {
      const user = userEvent.setup();
      render(
        <HistorySceneImage
          {...baseProps}
          sceneImage={sceneImage}
          onRegenerate={jest.fn().mockResolvedValue(undefined)}
        />
      );

      await user.click(screen.getByText("修改图片"));
      const input = screen.getByRole("textbox", { name: "插画修改要求" });
      expect(input).toHaveAttribute("data-control-size", "touch");
      expect(screen.getByRole("button", { name: "确认生成" })).not.toHaveClass("text-xs");
      expect(screen.getByRole("button", { name: "取消" })).not.toHaveClass("text-xs");
      expect(screen.getByText("取消")).toBeInTheDocument();
      expect(screen.getByRole('button', { name: '确认生成' })).toHaveAttribute(
        'data-size',
        'touch',
      );
      expect(screen.getByRole('button', { name: '取消' })).toHaveAttribute(
        'data-size',
        'touch',
      );
    });

    it("hides regenerate input when clicking cancel", async () => {
      const user = userEvent.setup();
      render(
        <HistorySceneImage
          {...baseProps}
          sceneImage={sceneImage}
          onRegenerate={jest.fn().mockResolvedValue(undefined)}
        />
      );

      await user.click(screen.getByText("修改图片"));
      expect(
        screen.getByPlaceholderText("例如：让场景更明亮一些，增加更多人物...")
      ).toBeInTheDocument();

      await user.click(screen.getByText("取消"));
      expect(
        screen.queryByPlaceholderText("例如：让场景更明亮一些，增加更多人物...")
      ).not.toBeInTheDocument();
    });

    it("disables confirm button when prompt is empty", async () => {
      const user = userEvent.setup();
      render(
        <HistorySceneImage
          {...baseProps}
          sceneImage={sceneImage}
          onRegenerate={jest.fn().mockResolvedValue(undefined)}
        />
      );

      await user.click(screen.getByText("修改图片"));
      const confirmButton = screen.getByText("确认生成").closest("button");
      expect(confirmButton).toBeDisabled();
    });
  });

  describe("Edge cases", () => {
    it("renders with week=0 and round=0 (displayed as 1 and 1)", () => {
      const sceneImage = {
        image_url: "https://example.com/scene.jpg",
        scene_description: "First scene",
        scene_id: 1,
      };
      render(
        <HistorySceneImage {...baseProps} sceneImage={sceneImage} week={0} round={0} />
      );
      expect(screen.getByText("第 1 周 · 第 1 轮")).toBeInTheDocument();
    });

    it("renders with large week and round numbers", () => {
      const sceneImage = {
        image_url: "https://example.com/scene.jpg",
        scene_description: "Later scene",
        scene_id: 1,
      };
      render(
        <HistorySceneImage
          {...baseProps}
          sceneImage={sceneImage}
          week={99}
          round={99}
        />
      );
      expect(screen.getByText("第 100 周 · 第 100 轮")).toBeInTheDocument();
    });
  });
});
