// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { toast } from "sonner";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import AppToaster from "./AppToaster";
import translations from "../locales/zh-TW/common.json";

vi.mock("../contexts/ThemeContext", () => ({ useTheme: () => ({ theme: "light" }) }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({ t: (key) => translations[key] ?? key }),
}));

let host, root;
const wait = (ms) => act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
const toasts = () => [...document.querySelectorAll("[data-sonner-toast]")];
const closeButtonOf = (text) => toasts().find((item) => item.textContent.includes(text))?.querySelector("button[data-close-button]") ?? null;

beforeEach(async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => root.render(<AppToaster />));
});

afterEach(async () => {
  await act(async () => { toast.dismiss(); });
  await wait(300);
  await act(async () => root.unmount());
  host.remove();
});

test("每則通知都有關閉鈕，按了就收掉，不必等 4 秒", async () => {
  await act(async () => { toast.success("已儲存"); });
  await wait(50);
  const close = closeButtonOf("已儲存");
  expect(close).not.toBeNull();
  expect(close.getAttribute("aria-label")).toBe("關閉通知");

  await act(async () => close.click());
  await wait(400);
  expect(toasts().some((item) => item.textContent.includes("已儲存"))).toBe(false);
});

test("自己帶按鈕、要使用者明確選一邊的詢問型通知可以不放關閉鈕", async () => {
  await act(async () => {
    toast("要開啟桌面通知嗎？", { duration: Infinity, closeButton: false, action: { label: "允許", onClick: () => {} } });
  });
  await wait(50);
  expect(toasts().some((item) => item.textContent.includes("要開啟桌面通知嗎？"))).toBe(true);
  expect(closeButtonOf("要開啟桌面通知嗎？")).toBeNull();
});
