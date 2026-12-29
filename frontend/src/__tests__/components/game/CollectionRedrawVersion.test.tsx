import { createServer } from "node:http";
import { startLoopback } from "@/__tests__/helpers/loopback";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { CollectionPanel } from "@/components/game/CollectionPanel";
import { useCollectionStore as store } from "@/stores/useCollectionStore";

const image = {
  name: "小林", image_url: "/images/7", image_generated: true, image_fingerprint: "a".repeat(64),
  description: "", description_generated: true,
};
const character = {
  ...image, role: "画师", affinity: 50, age: null, gender: null, occupation: null, personality_traits: [],
};
const item = {
  ...image, name: "铜镜", importance: "normal" as const, category: "other" as const,
  acquired_week: 1, acquired_context: "", is_key_item: false, metadata: {},
};

afterEach(() => store.setState(store.getInitialState(), true));

it.each([
  ["characters", "查看人物：小林", "修改画像"],
  ["items", "查看物品：铜镜", "修改图片"],
] as const)("keeps the %s redraw draft only while its original image is displayed", async (activeTab, view, edit) => {
  const user = userEvent.setup();
  store.setState({ ...store.getInitialState(), characters: [character], items: [item], activeTab }, true);
  render(<CollectionPanel gameId={0} />);
  await user.click(screen.getByRole("button", { name: view }));
  const detail = within(screen.getByRole("dialog"));
  await user.click(detail.getByRole("button", { name: edit }));
  await user.type(detail.getByRole("textbox"), "调整色调");
  const refresh = (image_fingerprint: string, image_url = image.image_url) => act(() => {
    if (activeTab === "characters") {
      const selectedCharacter = { ...character, image_fingerprint, image_url };
      store.setState({ characters: [selectedCharacter], selectedCharacter });
    } else {
      const selectedItem = { ...item, image_fingerprint, image_url };
      store.setState({ items: [selectedItem], selectedItem });
    }
  });
  refresh(image.image_fingerprint);
  expect(detail.getByRole("textbox")).toHaveValue("调整色调");
  // Refreshing an expiring signed URL does not change the image itself.
  refresh(image.image_fingerprint, image.image_url + "?expires=2");
  expect(detail.getByRole("textbox")).toHaveValue("调整色调");
  refresh(image.image_fingerprint);
  // A different version can reuse both the same numeric ID and the same URL.
  refresh("b".repeat(64));
  expect(detail.queryByRole("textbox")).toBeNull();
  refresh(image.image_fingerprint);
  await user.click(detail.getByRole("button", { name: edit }));
  expect(detail.getByRole("textbox")).toHaveValue("");
});

it("keeps my item feedback when another tab is redrawing the same image", async () => {
  const user = userEvent.setup();
  const job = { name: item.name, entity_type: "item", job_id: "peer", redraw: true };
  let posts = 0;
  let finish!: () => void;
  const painting = new Promise<void>(resolve => { finish = resolve; });
  const stop = await startLoopback(createServer(async (req, res) => {
    req.resume();
    const conflict = req.method === "POST" && req.url?.includes("/collection/");
    res.writeHead(conflict ? 409 : 200, { "Content-Type": "application/json" });
    if (conflict) {
      posts++;
      res.end(JSON.stringify({ detail: "原图片已变更，请刷新后重试。" }));
    } else if (req.url?.endsWith("/image-jobs/peer")) {
      await painting;
      res.end(JSON.stringify({ ...job, status: "failed", error_message: "另一任务未能完成" }));
    } else {
      res.end(JSON.stringify({
        game_id: 18, characters: [character, { ...character, name: "乙" }], items: [item], landmarks: [],
        pending_images: posts ? [{ ...job, status: "running" }] : [],
      }));
    }
  }), { drainOnClose: true });
  store.setState({ ...store.getInitialState(), gameId: 18, activeTab: "items" }, true);
  const panel = render(<CollectionPanel gameId={18} />);
  try {
    await user.click(await screen.findByRole("button", { name: "查看物品：铜镜" }));
    const detail = within(screen.getByRole("dialog"));
    await user.click(detail.getByRole("button", { name: "修改图片" }));
    await user.type(detail.getByRole("textbox"), "保留花纹");
    await user.click(detail.getByRole("button", { name: "提交修改" }));
    await waitFor(() => expect(detail.getByRole("alert")).toHaveTextContent("原图片已变更"));
    finish();
    await waitFor(() => expect(detail.getByRole("alert")).toHaveTextContent("另一任务未能完成"));
    expect(detail.getByRole("textbox")).toHaveValue("保留花纹");
    expect(detail.getByRole("textbox")).toBeEnabled();
    expect(posts).toBe(1);
  } finally {
    finish();
    panel.unmount();
    await stop();
  }
});
