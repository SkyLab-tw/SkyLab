// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import DesktopClientPrompt from "./DesktopClientPrompt";
import translations from "../../../locales/zh-TW/personal.json";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => translations[key] ?? key }) }));

const KEY = "skylab:desktop-client-prompt:u1";
let host, root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
  delete document.documentElement.clientWidth;
});

/* happy-dom 沒有版面：視窗可用寬度與頁首下載鈕的位置由測試指定 */
function layout({ viewport, buttonLeft, buttonWidth }) {
  Object.defineProperty(document.documentElement, "clientWidth", { configurable: true, get: () => viewport });
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    left: buttonLeft, right: buttonLeft + buttonWidth, width: buttonWidth, top: 64, bottom: 100, height: 36,
  });
}
const placement = () => ["--prompt-width", "--prompt-left", "--prompt-arrow"].map((name) => card().style.getPropertyValue(name));

async function render(props = {}) {
  await act(async () => root.render(
    <DesktopClientPrompt enabled userId="u1" downloadUrl="/dl?platform=windows" {...props}>
      <a href="/dl?platform=windows">header button</a>
    </DesktopClientPrompt>,
  ));
}
async function advance(ms) { await act(async () => vi.advanceTimersByTimeAsync(ms)); }
const card = () => host.querySelector('[role="dialog"]');

test("shows a non-modal card next to the button without moving focus or adding an overlay", async () => {
  const input = document.createElement("input");
  document.body.append(input);
  input.focus();
  await render();
  expect(card()).toBeNull();
  await advance(600);
  expect(card()).not.toBeNull();
  expect(card().getAttribute("aria-modal")).toBeNull();
  expect(card().querySelector(`a[href="/dl?platform=windows"]`).textContent).toContain("下載連線 App (Windows)");
  expect(document.activeElement).toBe(input);
  input.remove();
});

test("downloading or choosing never-remind hides it for good", async () => {
  await render();
  await advance(600);
  await act(async () => card().querySelector("a").click());
  expect(card()).toBeNull();
  expect(localStorage.getItem(KEY)).toBe("1");

  await act(async () => root.unmount());
  root = createRoot(host);
  await render();
  await advance(1000);
  expect(card()).toBeNull();
});

test("has no close button; Esc only snoozes for this browser session", async () => {
  await render();
  await advance(600);
  expect(card().querySelectorAll("button")).toHaveLength(1);
  await act(async () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" })));
  expect(card()).toBeNull();
  expect(sessionStorage.getItem(KEY)).toBe("1");
  expect(localStorage.getItem(KEY)).toBeNull();
});

test("stays hidden while disabled (loading or tour running)", async () => {
  await render({ enabled: false });
  await advance(1000);
  expect(card()).toBeNull();
  await render({ enabled: true });
  await advance(600);
  expect(card()).not.toBeNull();
  await render({ enabled: false });
  expect(card()).toBeNull();
});

test("wide viewport: 340px card right-aligned to the button, arrow at the button's centre", async () => {
  layout({ viewport: 1351, buttonLeft: 1100, buttonWidth: 216 });
  await render();
  await advance(600);
  /* 卡片左緣 = 1316 - 340 = 976（相對按鈕左緣 -124）；箭頭 = 按鈕中心 1208 - 976 */
  expect(placement()).toEqual(["340px", "-124px", "232px"]);
});

test("narrow viewport: the card shrinks and shifts to stay inside the viewport with 16px gutters", async () => {
  layout({ viewport: 303, buttonLeft: 24, buttonWidth: 216 });
  await render();
  await advance(600);
  /* 卡片 16..287：寬 303 - 32，左緣在按鈕左緣往左 8px；箭頭仍對準按鈕中心 132 - 16 */
  expect(placement()).toEqual(["271px", "-8px", "116px"]);
});

test("the arrow never lands on the card's rounded corner when the button is far off to one side", async () => {
  layout({ viewport: 303, buttonLeft: 280, buttonWidth: 20 });
  await render();
  await advance(600);
  /* 按鈕中心 290 已超出卡片右緣 287：箭頭停在離右緣 20px 處 */
  expect(placement()).toEqual(["271px", "-264px", "251px"]);
});
