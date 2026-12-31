// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import FeedbackDialog from "./FeedbackDialog";
import { FeedbackService } from "../../services/feedback";

vi.mock("../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("./feedbackImages", () => ({ prepareFeedbackImage: async (file) => file }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({ t: (key) => key }),
}));

let host;
let root;
let controls;

function Harness() {
  const [open, setOpen] = useState(false);
  controls = { open: () => setOpen(true), close: () => setOpen(false) };
  return <FeedbackDialog open={open} onClose={() => setOpen(false)} />;
}

const dialog = () => document.querySelector('[role="dialog"]');
const textarea = () => dialog()?.querySelector("textarea");

async function flush() {
  await act(async () => {
    for (let i = 0; i < 6; i += 1) await Promise.resolve();
  });
}

async function setOpen(next) {
  await act(async () => (next ? controls.open() : controls.close()));
  /* 關閉有離場動畫：等它播完、對話框真的卸載 */
  if (!next) await act(async () => vi.advanceTimersByTime(1000));
}

beforeEach(async () => {
  vi.useFakeTimers();
  URL.createObjectURL = vi.fn(() => "blob:feedback-draft");
  URL.revokeObjectURL = vi.fn();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => root.render(<Harness />));
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/* 裝置有沒有滑鼠：(hover: hover) and (pointer: fine) 是否成立 */
function stubPointer(fine) {
  vi.spyOn(window, "matchMedia").mockImplementation((query) => ({
    matches: fine && query.includes("pointer: fine"),
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
}

test("關著的時候不佔畫面；有滑鼠的裝置打開後焦點在內容欄", async () => {
  stubPointer(true);
  expect(dialog()).toBeNull();

  await setOpen(true);

  expect(dialog().textContent).toContain("FeedbackDialog.title");
  expect(dialog().textContent).toContain("FeedbackDialog.hint");
  expect(document.activeElement).toBe(textarea());
});

test("觸控裝置打開時不把焦點放進內容欄（不然鍵盤會立刻彈出蓋住送出鈕）", async () => {
  stubPointer(false);

  await setOpen(true);

  expect(textarea()).not.toBeNull();
  expect(document.activeElement).not.toBe(textarea());
});

test("關掉再開，打到一半的內容與附圖都還在", async () => {
  await setOpen(true);
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(textarea(), "我要先去截個圖");
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
  });
  const input = dialog().querySelector('input[type="file"]');
  Object.defineProperty(input, "files", { value: [new File(["png"], "shot.png", { type: "image/png" })], configurable: true });
  await act(async () => input.dispatchEvent(new Event("change", { bubbles: true })));
  await flush();

  await setOpen(false);
  expect(dialog()).toBeNull();
  expect(URL.revokeObjectURL).not.toHaveBeenCalled();

  await setOpen(true);
  expect(textarea().value).toBe("我要先去截個圖");
  expect(dialog().querySelectorAll("ul img")).toHaveLength(1);
});

test("送出途中按 × 不關對話框，等送完才關，且只送一次", async () => {
  let resolveSubmit;
  const submit = vi.spyOn(FeedbackService, "submit").mockImplementation(
    () => new Promise((resolve) => { resolveSubmit = resolve; }),
  );
  await setOpen(true);
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(textarea(), "送出中的回饋內容");
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
  });

  await act(async () => {
    dialog().querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();

  expect(submit).toHaveBeenCalledTimes(1);
  const closeBtn = dialog().querySelector('button[aria-label="Modal.close"]');
  expect(closeBtn.disabled).toBe(true);
  await act(async () => closeBtn.click());
  await act(async () => vi.advanceTimersByTime(1000));
  expect(dialog()).not.toBeNull();
  expect(dialog().querySelector('button[type="submit"]').disabled).toBe(true);

  await act(async () => resolveSubmit({ id: "f1" }));
  await flush();
  await act(async () => vi.advanceTimersByTime(1000));

  expect(submit).toHaveBeenCalledTimes(1);
  expect(dialog()).toBeNull();
});

test("送出成功後自己關閉，下次打開是空的", async () => {
  const submit = vi.spyOn(FeedbackService, "submit").mockResolvedValue({ id: "f1" });
  await setOpen(true);
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(textarea(), "建立機器的按鈕沒反應");
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
  });

  await act(async () => {
    dialog().querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();
  await act(async () => vi.advanceTimersByTime(1000));

  expect(submit).toHaveBeenCalledTimes(1);
  expect(dialog()).toBeNull();

  await setOpen(true);
  expect(textarea().value).toBe("");
});
