import { fireEvent, render, screen } from "@testing-library/react";

import { DailyTransitionLayer } from "@/components/game/DailyTransitionLayer";
import type { DailyGenerationCommandState } from "@/hooks/game/dailyGenerationCommand";


const running: DailyGenerationCommandState = {
  status: "running",
  mode: "generate_missing",
  operationId: "op-1",
  attempt: 2,
  maxAttempts: 3,
  failure: null,
};


describe("DailyTransitionLayer", () => {
  it("renders narrative copy, exact next date, and reduced-motion-safe styling", () => {
    const { container } = render(
      <DailyTransitionLayer
        choiceText="先去修表铺问租金"
        transitionText="这一念被妥善收下，明日的门扉正缓缓开启。"
        nextDate="2026-08-14"
        generation={running}
        onRetry={jest.fn()}
      />,
    );

    expect(screen.getByRole("status")).toHaveTextContent(
      "这一念被妥善收下，明日的门扉正缓缓开启。",
    );
    expect(screen.getByText("选择已保存")).toBeVisible();
    expect(screen.getByText("先去修表铺问租金")).toBeVisible();
    expect(screen.getByText("公元 2026 年 8 月 14 日")).toBeInTheDocument();
    expect(container.firstChild).toHaveClass("motion-reduce:transition-none");
    expect(screen.getByRole("button", { name: "正在生成" })).toBeDisabled();
    expect(screen.getByRole("status")).toHaveAttribute("aria-busy", "true");
    expect(screen.getByText("第 2/3 次")).toBeInTheDocument();
  });

  it("keeps only the public failure fields in collapsed details and clears them while retrying", () => {
    const retry = jest.fn();
    const props = {
      choiceText: "跟店主谈租金",
      transitionText: "天色渐暗。",
      nextDate: "2026-08-15",
      onRetry: retry,
    };
    const { rerender } = render(
      <DailyTransitionLayer {...props} generation={{
        ...running, status: "failed", failure: {
          message: "provider raw error", error: "internal gateway",
          operation_id: "internal-operation-id", code: "REQUIRED_CAST_MISSING",
          summary: "故事缺少本场景必须登场的人物", detail: "店主没有登场。",
          attempts_used: 3, retryable: true,
        },
      }} />,
    );

    expect(screen.getByText("选择已保存")).toBeVisible();
    expect(screen.getByText("跟店主谈租金")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("无需重新选择");
    expect(screen.getByText("店主没有登场。")).not.toBeVisible();
    fireEvent.click(screen.getByText("查看失败详情"));
    expect(screen.getByText("店主没有登场。")).toBeVisible();
    expect(screen.getByText(/REQUIRED_CAST_MISSING/)).toHaveTextContent("已尝试 3 次");
    expect(screen.queryByText(/provider raw|internal/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "再次生成" }));
    expect(retry).toHaveBeenCalledTimes(1);
    rerender(<DailyTransitionLayer {...props} generation={running} />);
    expect(screen.queryByText("查看失败详情")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "正在生成" })).toBeDisabled();
  });

  it.each([undefined, "ECONNRESET"])("never displays a transport exception (%s)", (code) => {
    render(<DailyTransitionLayer transitionText="明日将至。" nextDate="2026-08-15" onRetry={jest.fn()}
      generation={{ ...running, status: "failed", failure: {
        code, message: "provider secret", summary: "provider secret", detail: "provider secret",
      } }} />);
    expect(screen.getByRole("alert")).toHaveTextContent("故事生成未能完成");
    expect(screen.queryByText(/provider secret/)).not.toBeInTheDocument();
    expect(screen.getByText("选择已保存")).toBeVisible();
    fireEvent.click(screen.getByText("查看失败详情"));
    expect(screen.getByText("已尝试 2 次")).toBeVisible();
  });

  it("keeps the prose and offers an explicit retry after generation failure", () => {
    const retry = jest.fn();
    render(
      <DailyTransitionLayer
        transitionText="今日的回声渐远，明日已从静处缓缓靠近。"
        nextDate="2026-08-14"
        generation={{
          status: "failed",
          mode: "generate_missing",
          operationId: "op-failed",
          attempt: 3,
          maxAttempts: 3,
          failure: {
            message: "故事生成未能完成",
            summary: "故事生成未能完成",
            retryable: true,
          },
        }}
        onRetry={retry}
      />,
    );

    expect(screen.getByRole("alert")).toHaveTextContent("故事生成未能完成");
    fireEvent.click(screen.getByRole("button", { name: "再次生成" }));
    expect(retry).toHaveBeenCalledTimes(1);
  });
});
