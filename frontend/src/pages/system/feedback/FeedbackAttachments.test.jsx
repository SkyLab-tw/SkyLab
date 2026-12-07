// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import FeedbackAttachments from "./FeedbackAttachments";
import { withQueryClient } from "../../../queries/testing";
import { FeedbackService } from "../../../services/feedback";

vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({
    t: (key, options) => (options?.index !== undefined ? `${key}:${options.index}` : key),
  }),
}));

let host;
let root;
let attachment;

const ATTACHMENTS = [
  { id: "a1", content_type: "image/png" },
  { id: "a2", content_type: "image/jpeg" },
];

/* TanStack Query 的通知走 setTimeout(0)：等一個 tick 再看畫面 */
async function settle() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 5));
    for (let i = 0; i < 6; i += 1) await Promise.resolve();
  });
}

async function render(attachments = ATTACHMENTS) {
  await act(async () => {
    root.render(withQueryClient(<FeedbackAttachments feedbackId="f1" attachments={attachments} />));
  });
  await settle();
}

const thumbs = () => [...host.querySelectorAll("button, [role='img']")];

beforeEach(() => {
  attachment = vi.spyOn(FeedbackService, "attachment").mockImplementation(
    async (_feedbackId, attachmentId) => new Blob([attachmentId], { type: "image/png" }),
  );
  let seq = 0;
  URL.createObjectURL = vi.fn(() => `blob:attachment-${(seq += 1)}`);
  URL.revokeObjectURL = vi.fn();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
});

test("沒有附圖的回饋不畫任何東西，也不發請求", async () => {
  await render([]);

  expect(host.innerHTML).toBe("");
  expect(attachment).not.toHaveBeenCalled();
});

test("每張附圖帶登入憑證抓成 Blob，縮圖用 object URL 顯示", async () => {
  await render();

  expect(attachment).toHaveBeenCalledWith("f1", "a1");
  expect(attachment).toHaveBeenCalledWith("f1", "a2");
  const images = [...host.querySelectorAll("img")];
  expect(images.map((img) => img.getAttribute("src"))).toEqual(["blob:attachment-1", "blob:attachment-2"]);
  expect(images.map((img) => img.getAttribute("alt"))).toEqual([
    "FeedbackPage.attachmentAlt:1",
    "FeedbackPage.attachmentAlt:2",
  ]);
});

test("點縮圖在對話框看原圖，可以另開分頁", async () => {
  await render();

  await act(async () => host.querySelectorAll("button")[1].click());

  const dialog = document.querySelector('[role="dialog"]');
  expect(dialog.textContent).toContain("FeedbackPage.attachmentAlt:2");
  expect(dialog.querySelector("img").getAttribute("src")).toBe("blob:attachment-2");
  const link = dialog.querySelector("a");
  expect(link.getAttribute("href")).toBe("blob:attachment-2");
  expect(link.getAttribute("target")).toBe("_blank");
  expect(link.getAttribute("rel")).toContain("noopener");
});

test("載入失敗顯示可重試的破圖，重試成功後換成縮圖", async () => {
  attachment.mockRejectedValueOnce({ status: 404, message: "找不到這張附圖" });
  await render([ATTACHMENTS[0]]);

  expect(host.querySelector("img")).toBeNull();
  const retry = host.querySelector("button");
  expect(retry.getAttribute("title")).toBe("FeedbackPage.attachmentRetry");

  await act(async () => retry.click());
  await settle();

  expect(attachment).toHaveBeenCalledTimes(2);
  expect(host.querySelector("img").getAttribute("src")).toBe("blob:attachment-1");
});

test("卸載時釋放縮圖的 object URL", async () => {
  await render();
  expect(thumbs()).toHaveLength(2);

  await act(async () => root.render(null));

  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:attachment-1");
  expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:attachment-2");
});
