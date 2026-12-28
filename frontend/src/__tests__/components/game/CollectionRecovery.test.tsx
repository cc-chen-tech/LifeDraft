import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { CollectionPanel } from "@/components/game/CollectionPanel";
import { useCollectionStore as store } from "@/stores/useCollectionStore";
import { errorResponse, jsonResponse } from "@/__tests__/helpers/fetch";

const character = {
  name: "小林", role: "画师", affinity: 50, can_delete: true, age: null, gender: null,
  description: "", occupation: null, personality_traits: [], description_generated: true,
  image_url: "/portrait.jpg", image_generated: true,
};
const other = { ...character, name: "乙", image_url: "/second.jpg" };
const details = { game_id: 32, characters: [character, other], items: [{ name: "铜镜" }], landmarks: [] };

beforeEach(() => {
  store.setState({ ...store.getInitialState(), characters: details.characters }, true);
});

it("a broken portrait can be reloaded without spending another generation or hiding the next person", async () => {
  const user = userEvent.setup();
  render(<CollectionPanel gameId={0} />);
  await user.click(screen.getByRole("button", { name: "查看人物：小林" }));
  const detail = within(screen.getByRole("dialog"));
  fireEvent.error(detail.getByRole("img"));
  await user.click(detail.getByRole("button", { name: "重新加载图片" }));
  expect(detail.getByRole("img")).toHaveAttribute("src", "/portrait.jpg");
  fireEvent.error(detail.getByRole("img"));
  await user.click(detail.getByRole("button", { name: "关闭小林人物详情" }));
  await user.click(screen.getByRole("button", { name: "查看人物：乙" }));
  expect(within(screen.getByRole("dialog")).getByRole("img")).toHaveAttribute("src", other.image_url);
});

it("a thumbnail error applies only to the failed URL", () => {
  render(<CollectionPanel gameId={0} />);
  fireEvent.error(screen.getByRole("img", { name: "小林" }));
  act(() => store.setState({ characters: [{ ...character, image_url: "/replacement.jpg" }] }));
  expect(screen.getByRole("img", { name: "小林" })).toHaveAttribute("src", "/replacement.jpg");
});

it("shows one failed delete notice inside the confirmation", async () => {
  const user = userEvent.setup();
  global.fetch = jest.fn().mockResolvedValueOnce(jsonResponse(details)).mockResolvedValue(errorResponse(403, "不能删除预设人物"));
  render(<CollectionPanel gameId={32} />);
  await user.click(await screen.findByRole("button", { name: "删除人物小林" }));
  await user.click(screen.getByRole("button", { name: "删除" }));
  await waitFor(() => expect(screen.getAllByText("不能删除预设人物")).toHaveLength(1));
  expect(within(screen.getByRole("dialog")).getByRole("alert")).toHaveTextContent("不能删除预设人物");
});

it("preserves redraw instructions and exposes the provider reason in the detail", async () => {
  const user = userEvent.setup();
  global.fetch = jest.fn().mockResolvedValueOnce(jsonResponse(details))
    .mockResolvedValueOnce(jsonResponse({ success: true, data: { job_id: "job-1" } }, 202))
    .mockResolvedValue(jsonResponse({ status: "failed", error_message: "图片未通过审核" }));
  render(<CollectionPanel gameId={32} />);
  await user.click(await screen.findByRole("button", { name: "查看人物：小林" }));
  const detail = within(screen.getByRole("dialog"));
  await user.click(detail.getByRole("button", { name: "修改画像" }));
  await user.type(detail.getByRole("textbox"), "把头发画长一点");
  await user.click(detail.getByRole("button", { name: "提交修改" }));
  expect(await detail.findByRole("alert")).toHaveTextContent("图片未通过审核");
  expect(detail.getByRole("textbox")).toHaveValue("把头发画长一点");
});

it("does not auto-add entries when the initial list cannot be read", async () => {
  global.fetch = jest.fn().mockResolvedValue(errorResponse(400, "读取失败"));
  render(<CollectionPanel gameId={32} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("读取失败");
  expect((global.fetch as jest.Mock).mock.calls.some(([url]) => url.includes("/recognize-entities"))).toBe(false);
});

it("does not attribute an earlier portrait failure to another person", async () => {
  const user = userEvent.setup();
  render(<CollectionPanel gameId={0} />);
  await user.click(screen.getByRole("button", { name: "查看人物：乙" }));
  act(() => store.setState({ error: "图片未通过审核", errorTarget: { type: "character", name: "小林" } }));
  expect(within(screen.getByRole("dialog")).queryByRole("alert")).toBeNull();
  await user.click(screen.getByRole("button", { name: "关闭乙人物详情" }));
  expect(screen.getByRole("alert")).toHaveTextContent("小林：图片未通过审核");
});

it("prevents over-limit redraws and counts Unicode characters as the API does", async () => {
  const user = userEvent.setup();
  render(<CollectionPanel gameId={0} />);
  await user.click(screen.getByRole("button", { name: "查看人物：小林" }));
  await user.click(screen.getByRole("button", { name: "修改画像" }));
  const box = screen.getByRole("textbox");
  fireEvent.change(box, { target: { value: "🖼".repeat(501) } });
  expect(screen.getByRole("button", { name: "提交修改" })).toBeDisabled();
  expect(screen.getByText("已超出 1 字")).toBeVisible();
  fireEvent.change(box, { target: { value: "🖼".repeat(500) } });
  expect(screen.getByRole("button", { name: "提交修改" })).toBeEnabled();
});
