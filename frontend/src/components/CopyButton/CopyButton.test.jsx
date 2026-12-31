// @vitest-environment happy-dom
/**
 * 複製鈕：按下寫進剪貼簿、名稱換「已複製」約 2 秒後還原；文字可以是函式（按下時才讀）；失敗只跳 toast。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import CopyButton from "./CopyButton";

const mocks = vi.hoisted(() => ({ toast: { error: vi.fn() } }));
vi.mock("../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

let host, root, writeText;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  mocks.toast.error.mockReset();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  delete document.execCommand;
  vi.useRealTimers();
});

const button = () => host.querySelector("button");

test("按下複製文字，名稱換成「已複製」，約 2 秒後還原", async () => {
  await act(async () => root.render(<CopyButton text="hello" label="複製回覆" />));
  expect(button().getAttribute("aria-label")).toBe("複製回覆");

  await act(async () => button().click());
  expect(writeText).toHaveBeenCalledWith("hello");
  expect(button().getAttribute("aria-label")).toBe("CopyButton.copied");
  expect(button().title).toBe("CopyButton.copied");

  await act(async () => vi.advanceTimersByTime(2000));
  expect(button().getAttribute("aria-label")).toBe("複製回覆");
});

test("text 傳函式時按下才取值；複製失敗跳 toast、名稱不變", async () => {
  let current = "第一版";
  await act(async () => root.render(<CopyButton text={() => current} label="複製程式碼" tone="onCode" />));
  current = "按下時的內容";
  await act(async () => button().click());
  expect(writeText).toHaveBeenLastCalledWith("按下時的內容");

  writeText.mockRejectedValueOnce(new Error("denied"));
  await act(async () => vi.advanceTimersByTime(2000));
  await act(async () => button().click());
  expect(mocks.toast.error).toHaveBeenCalledWith("CopyButton.failed");
  expect(button().getAttribute("aria-label")).toBe("複製程式碼");
});

test("writeText 失敗但舊式複製成功時換成「已複製」、不跳 toast", async () => {
  writeText.mockRejectedValue(new Error("denied"));
  document.execCommand = vi.fn(() => true);
  await act(async () => root.render(<CopyButton text="hello" label="複製回覆" />));

  await act(async () => button().click());
  expect(document.execCommand).toHaveBeenCalledWith("copy");
  expect(button().getAttribute("aria-label")).toBe("CopyButton.copied");
  expect(mocks.toast.error).not.toHaveBeenCalled();
});

test("沒有 Clipboard API 時改用舊式複製", async () => {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
  document.execCommand = vi.fn(() => true);
  await act(async () => root.render(<CopyButton text="hello" label="複製回覆" />));

  await act(async () => button().click());
  expect(document.execCommand).toHaveBeenCalledWith("copy");
  expect(button().getAttribute("aria-label")).toBe("CopyButton.copied");
  expect(mocks.toast.error).not.toHaveBeenCalled();
});
