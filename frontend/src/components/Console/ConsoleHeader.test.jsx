// @vitest-environment happy-dom
/**
 * 遠端畫面的標題列：動作鈕是規範款；寬度不夠（機器名稱被截）時次要動作收進 ⋮，放得下再展開。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import ConsoleHeader from "./ConsoleHeader";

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

async function render() {
  await act(async () => root.render(
    <ConsoleHeader
      icon="terminal"
      kind="終端機"
      title="專題-後端API"
      titleId={TITLE_ID}
      status="connected"
      statusLabel="已連線"
      keepFocus
      actions={[
        { key: "clear", icon: "delete_sweep", label: "清除畫面", collapsible: true, onClick: actions.clear },
        { key: "reset", icon: "restart_alt", label: "重設終端機", collapsible: true, onClick: actions.reset },
        { key: "fullscreen", icon: "fullscreen", label: "全螢幕", onClick: actions.fullscreen },
      ]}
    />,
  ));
}

const button = (label) => host.querySelector(`button[aria-label="${label}"]`);
const moreButton = () => host.querySelector('button[aria-haspopup="menu"]');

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
