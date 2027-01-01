// @vitest-environment happy-dom
/**
 * 遠端畫面的標題列：動作鈕是規範款；寬度不夠（機器名稱被截）時次要動作收進 ⋮，放得下再展開。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import ConsoleHeader from "./ConsoleHeader";
import menuStyles from "../ActionMenu/ActionMenu.module.scss";

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

/* happy-dom 不排版：用標題的 id 假裝名稱有沒有被截 */
const layout = vi.hoisted(() => ({ cramped: false, observers: [] }));
const TITLE_ID = "console-title";

let host, root, restore;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  layout.cramped = false;
  layout.observers = [];
  const scroll = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollWidth");
  const client = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", {
    configurable: true,
    get() { return this.id === TITLE_ID && layout.cramped ? 240 : 100; },
  });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return 100; },
  });
  restore = () => {
    if (scroll) Object.defineProperty(HTMLElement.prototype, "scrollWidth", scroll);
    else delete HTMLElement.prototype.scrollWidth;
    if (client) Object.defineProperty(HTMLElement.prototype, "clientWidth", client);
    else delete HTMLElement.prototype.clientWidth;
  };
  vi.stubGlobal("ResizeObserver", class {
    constructor(callback) { this.callback = callback; layout.observers.push(this); }
    observe() {}
    disconnect() {}
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  restore();
  vi.unstubAllGlobals();
});

const actions = { clear: vi.fn(), reset: vi.fn(), fullscreen: vi.fn() };

async function render({ actions: customActions, ...rest } = {}) {
  await act(async () => root.render(
    <ConsoleHeader
      icon="terminal"
      kind="終端機"
      title="專題-後端API"
      titleId={TITLE_ID}
      status="connected"
      statusLabel="已連線"
      keepFocus
      {...rest}
      actions={customActions ?? [
        { key: "clear", icon: "delete_sweep", label: "清除畫面", collapsible: true, danger: true, onClick: actions.clear },
        { key: "reset", icon: "restart_alt", label: "重設終端機", collapsible: true, danger: true, onClick: actions.reset },
        { key: "fullscreen", icon: "fullscreen", label: "全螢幕", onClick: actions.fullscreen },
      ]}
    />,
  ));
}

const button = (label) => host.querySelector(`button[aria-label="${label}"]`);
/* ⋮ 一直在 DOM 裡（展開時只藏起來），只認得看得見的那顆 */
const moreButton = () => [...host.querySelectorAll('button[aria-haspopup="menu"]')]
  .find((item) => !item.hidden && item.style.display !== "none") ?? null;

async function resizeTo(width) {
  await act(async () => layout.observers.forEach((observer) => observer.callback([{ contentRect: { width } }])));
}

test("放得下時：動作都是有名字的圖示鈕，沒有 ⋮；標題只寫機器名稱", async () => {
  await render();

  expect(button("清除畫面")).not.toBeNull();
  expect(button("重設終端機")).not.toBeNull();
  expect(button("全螢幕")).not.toBeNull();
  expect(moreButton()).toBeNull();
  /* 類型給報讀（接在名稱前面）與滑過圖示 */
  expect(host.querySelector(`#${TITLE_ID}`).textContent).toBe("終端機：專題-後端API");
  expect(host.querySelector('[title="終端機"]')).not.toBeNull();
});

test("名稱被截時次要動作收進 ⋮，全螢幕留在外面；選了選項照樣執行", async () => {
  layout.cramped = true;
  await render();

  expect(button("清除畫面")).toBeNull();
  expect(button("重設終端機")).toBeNull();
  expect(button("全螢幕")).not.toBeNull();
  expect(moreButton()).not.toBeNull();

  await act(async () => moreButton().click());
  const items = [...document.querySelectorAll('[role="menuitem"]')];
  expect(items.map((item) => item.textContent)).toEqual(["delete_sweep清除畫面", "restart_alt重設終端機"]);

  await act(async () => items[1].click());
  expect(actions.reset).toHaveBeenCalledTimes(1);
});

test("變寬放得下時展開回來", async () => {
  layout.cramped = true;
  await render();
  expect(moreButton()).not.toBeNull();

  layout.cramped = false;
  await resizeTo(900);

  expect(moreButton()).toBeNull();
  expect(button("清除畫面")).not.toBeNull();
});

test("按鈕用滑鼠按下時不搶走畫面的焦點", async () => {
  await render();
  const mousedown = new MouseEvent("mousedown", { bubbles: true, cancelable: true });
  button("清除畫面").dispatchEvent(mousedown);

  expect(mousedown.defaultPrevented).toBe(true);
});

test("標了 danger 的動作是紅色款，收進 ⋮ 時選項也是紅色；全螢幕與 ⋮ 不是", async () => {
  await render();
  const dangerClass = button("清除畫面").className.split(" ").find((name) => !button("全螢幕").className.split(" ").includes(name));

  expect(dangerClass).toBeTruthy();
  expect(button("重設終端機").classList.contains(dangerClass)).toBe(true);
  expect(button("全螢幕").classList.contains(dangerClass)).toBe(false);

  layout.cramped = true;
  await resizeTo(300);
  expect(moreButton().classList.contains(dangerClass)).toBe(false);
  await act(async () => moreButton().click());
  const items = [...document.querySelectorAll('[role="menuitem"]')];
  /* 兩項都是紅色：同一款，中間不隔線 */
  expect(new Set(items.map((item) => item.className)).size).toBe(1);
  expect(document.querySelectorAll('[role="menu"] [role="separator"]')).toHaveLength(0);
});

test("收進 ⋮ 時危險項是紅色款、一般項不是", async () => {
  layout.cramped = true;
  await render({
    actions: [
      { key: "paste", icon: "content_paste", label: "貼上文字", collapsible: true, onClick: vi.fn() },
      { key: "clear", icon: "delete_sweep", label: "清除畫面", collapsible: true, danger: true, onClick: actions.clear },
      { key: "reset", icon: "restart_alt", label: "重設終端機", collapsible: true, danger: true, onClick: actions.reset },
      { key: "fullscreen", icon: "fullscreen", label: "全螢幕", onClick: actions.fullscreen },
    ],
  });
  await act(async () => moreButton().click());
  const items = [...document.querySelectorAll('[role="menuitem"]')];
  const byLabel = (label) => items.find((item) => item.textContent.includes(label));
  expect(byLabel("貼上文字").classList.contains(menuStyles.item)).toBe(true);
  expect(byLabel("貼上文字").classList.contains(menuStyles.itemDanger)).toBe(false);
  expect(byLabel("清除畫面").classList.contains(menuStyles.itemDanger)).toBe(true);
  expect(byLabel("重設終端機").classList.contains(menuStyles.itemDanger)).toBe(true);
  /* 危險項排在一般項後面：中間隔一條線 */
  expect(document.querySelectorAll('[role="menu"] [role="separator"]')).toHaveLength(1);
});

test("選單開著時斷線：重連後選單不自己彈出來", async () => {
  layout.cramped = true;
  await render();
  await act(async () => moreButton().click());
  expect(document.querySelectorAll('[role="menuitem"]')).toHaveLength(2);

  /* 斷線：可收進 ⋮ 的動作消失 */
  await render({
    status: "disconnected",
    statusLabel: "已斷線",
    actions: [{ key: "fullscreen", icon: "fullscreen", label: "全螢幕", onClick: actions.fullscreen }],
  });
  /* 等選單離場動畫（130ms）結束、真的卸載 */
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 200)); });
  expect(document.querySelectorAll('[role="menuitem"]')).toHaveLength(0);

  /* 重連：動作回來、仍是收合狀態，但選單不該自己開 */
  await render();
  expect(moreButton()).not.toBeNull();
  expect(moreButton().getAttribute("aria-expanded")).toBe("false");
  expect(document.querySelectorAll('[role="menuitem"]')).toHaveLength(0);
});

test("狀態文字變短放得下時不用拉視窗也會展開回來", async () => {
  layout.cramped = true;
  await render({ statusLabel: "已連線・接管中" });
  expect(moreButton()).not.toBeNull();

  layout.cramped = false;
  await render({ statusLabel: "已連線" });
  expect(moreButton()).toBeNull();
  expect(button("清除畫面")).not.toBeNull();
});

test("動作按鈕文字變短放得下時不用拉視窗也會展開回來", async () => {
  const pasteActions = (label) => [
    { key: "paste", icon: "content_paste", label, showLabel: true, collapsible: true, onClick: vi.fn() },
    { key: "fullscreen", icon: "fullscreen", label: "全螢幕", onClick: actions.fullscreen },
  ];
  layout.cramped = true;
  await render({ actions: pasteActions("輸入中 100%") });
  expect(moreButton()).not.toBeNull();

  layout.cramped = false;
  await render({ actions: pasteActions("貼上文字") });
  expect(moreButton()).toBeNull();
  expect([...host.querySelectorAll("button")].some((item) => item.textContent.includes("貼上文字"))).toBe(true);
});

test("選單開著時變寬、關閉後補量展開回來", async () => {
  layout.cramped = true;
  await render();
  await act(async () => moreButton().click());
  expect(document.querySelectorAll('[role="menuitem"]')).toHaveLength(2);

  layout.cramped = false;
  await resizeTo(900);
  /* 選單開著時不動，仍收合 */
  expect(moreButton()).not.toBeNull();

  await act(async () => moreButton().click());
  expect(moreButton()).toBeNull();
  expect(button("清除畫面")).not.toBeNull();
});

test("選單開著時寬度跳變，關閉後再回到原寬度仍會依截斷收合", async () => {
  layout.cramped = true;
  await render();
  await resizeTo(500);
  expect(moreButton()).not.toBeNull();

  await act(async () => moreButton().click());
  expect(document.querySelectorAll('[role="menuitem"]')).toHaveLength(2);

  layout.cramped = false;
  await resizeTo(900);
  /* 選單開著時不動，仍收合 */
  expect(moreButton()).not.toBeNull();

  await act(async () => moreButton().click());
  expect(moreButton()).toBeNull();
  expect(button("清除畫面")).not.toBeNull();

  /* 回到選單開著前記過的寬度時，名稱被截也要收合，不能因為寬度相同就略過 */
  layout.cramped = true;
  await resizeTo(500);
  expect(moreButton()).not.toBeNull();
  expect(button("清除畫面")).toBeNull();
});

test("按 Esc 關閉 ⋮ 選單時焦點留在同一個 ⋮", async () => {
  layout.cramped = true;
  await render();
  const trigger = moreButton();
  expect(trigger).not.toBeNull();

  await act(async () => trigger.click());
  const item = document.querySelector('[role="menuitem"]');
  expect(item).not.toBeNull();

  await act(async () => {
    item.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
  });
  /* 等選單離場動畫（130ms）結束、真的卸載 */
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 200)); });

  expect(document.activeElement).toBe(trigger);
  expect(moreButton()).toBe(trigger);
});

test("貼上進度文字變長時 ⋮ 不換節點", async () => {
  const pasteActions = (label) => [
    { key: "paste", icon: "content_paste", label, showLabel: true, collapsible: true, onClick: vi.fn() },
    { key: "fullscreen", icon: "fullscreen", label: "全螢幕", onClick: actions.fullscreen },
  ];
  layout.cramped = true;
  await render({ actions: pasteActions("輸入中 1%") });
  const trigger = moreButton();
  expect(trigger).not.toBeNull();

  await render({ actions: pasteActions("輸入中 2%") });
  expect(moreButton()).toBe(trigger);
});
