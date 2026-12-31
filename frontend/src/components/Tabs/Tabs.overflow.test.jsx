// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import Tabs from "./Tabs";

vi.mock("../MIcon", () => ({ default: ({ name }) => <i data-icon={name} /> }));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => (key === "Tabs.more" ? "更多" : key) }) }));

/* happy-dom 不排版：每個分頁寬 100、「更多」寬 80，整組需要的寬度照實際排出來的分頁算；
   可用寬度可調，ResizeObserver 換成手動觸發，模擬視窗變寬、變窄 */
const TAB_WIDTH = 100;
const MORE_WIDTH = 80;
const OPTIONS = [
  { value: "overview", label: "班級總覽", icon: "dashboard" },
  { value: "students", label: "加入學生", icon: "groups", badge: 32 },
  { value: "machines", label: "上課環境", icon: "account_tree" },
  { value: "weekly", label: "每週內容", icon: "calendar_view_week" },
  { value: "progress", label: "課堂監看", icon: "cast_for_education" },
  { value: "ai", label: "AI 導師檢查", icon: "auto_awesome" },
];

let host;
let root;
let available;
let resizeObservers;
let changes;
let deferredApply;
let deferredNext;
const originalResizeObserver = globalThis.ResizeObserver;
const originalRect = HTMLElement.prototype.getBoundingClientRect;

const isRoot = (el) => el.firstElementChild?.getAttribute?.("role") === "tablist";
const rect = (width) => ({ width, height: 44, top: 0, left: 0, right: width, bottom: 44, x: 0, y: 0 });

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  available = 450;
  resizeObservers = [];
  changes = [];
  deferredApply = null;
  deferredNext = null;
  globalThis.ResizeObserver = class MockResizeObserver {
    constructor(callback) {
      this.callback = callback;
      this.targets = [];
      this.disconnected = false;
      resizeObservers.push(this);
    }

    observe(target) { this.targets.push(target); }
    disconnect() { this.disconnected = true; }
  };
  HTMLElement.prototype.getBoundingClientRect = function getRect() {
    if (this.getAttribute("role") === "tab") return rect(TAB_WIDTH);
    if (this.getAttribute("aria-haspopup") === "listbox" || this.getAttribute("aria-hidden") === "true") return rect(MORE_WIDTH);
    return originalRect.call(this);
  };
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", {
    configurable: true,
    get() {
      if (!isRoot(this)) return 0;
      const tabCount = this.firstElementChild.querySelectorAll('[role="tab"]').length;
      const hasMore = Boolean(this.querySelector('[aria-haspopup="listbox"]'));
      return tabCount * TAB_WIDTH + (hasMore ? MORE_WIDTH : 0);
    },
  });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return isRoot(this) ? available : 0; },
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  delete HTMLElement.prototype.scrollWidth;
  delete HTMLElement.prototype.clientWidth;
  HTMLElement.prototype.getBoundingClientRect = originalRect;
  globalThis.ResizeObserver = originalResizeObserver;
});

function Harness({ initial, options = OPTIONS }) {
  const [value, setValue] = useState(initial);
  return <Tabs options={options} value={value} onChange={(next) => { changes.push(next); setValue(next); }} ariaLabel="班級" />;
}

/* 模擬 onChange 被拒絕（例如未儲存修改的確認按了取消）：只記下來，不改 value */
function RejectingHarness({ initial }) {
  const [value] = useState(initial);
  return <Tabs options={OPTIONS} value={value} onChange={(next) => { changes.push(next); }} ariaLabel="班級" />;
}

/* 模擬 onChange 延後才套用（例如確認對話框按了確定）：先記下目標，測試再呼叫 deferredApply 套用 */
function DeferredHarness({ initial }) {
  const [value, setValue] = useState(initial);
  deferredApply = setValue;
  return <Tabs options={OPTIONS} value={value} onChange={(next) => { changes.push(next); deferredNext = next; }} ariaLabel="班級" />;
}

const render = (initial = "students", options) => act(() => root.render(<Harness initial={initial} options={options} />));
const resize = (width) => act(() => {
  const observer = [...resizeObservers].reverse().find((item) => !item.disconnected && item.targets.some(isRoot));
  observer.callback(observer.targets.map((target) => ({ target, contentRect: { width, height: 44 } })));
});
const tabValues = () => [...host.querySelectorAll('[role="tab"]')].map((tab) => tab.dataset.tabsValue);
const moreButton = () => host.querySelector('[aria-haspopup="listbox"]');
const listbox = () => document.querySelector('[role="listbox"]');
const listboxOptions = () => [...(listbox()?.querySelectorAll('[role="option"]') ?? [])];
const openMore = () => act(() => moreButton().click());

describe("Tabs 放不下時收進「更多」", () => {
  test("放得下就全部排開，沒有「更多」", () => {
    available = 800;
    render();

    expect(tabValues()).toEqual(OPTIONS.map((option) => option.value));
    expect(moreButton()).toBeNull();
  });

  test("放不下：排得下的照排（都帶字），其餘收進「更多」", () => {
    render();

    expect(tabValues()).toEqual(["overview", "students", "machines"]);
    expect(moreButton().textContent).toContain("更多");
    expect(host.querySelector('[role="tablist"]').contains(moreButton())).toBe(false);
  });

  test("選中的分頁一定排在外面：選到收起來的那個，它換到外面最後一格", () => {
    render("ai");

    expect(tabValues()).toEqual(["overview", "students", "ai"]);
    expect(host.querySelector('[aria-selected="true"]').dataset.tabsValue).toBe("ai");
  });

  test("點「更多」列出收起來的分頁，選了就切換", () => {
    render();
    act(() => moreButton().click());

    const listbox = document.querySelector('[role="listbox"]');
    const options = [...listbox.querySelectorAll('[role="option"]')];
    expect(options.map((option) => option.textContent)).toEqual(["每週內容", "課堂監看", "AI 導師檢查"]);

    act(() => options[1].click());
    expect(changes).toEqual(["progress"]);
    expect(tabValues()).toEqual(["overview", "students", "progress"]);
  });

  test("從「更多」選分頁後焦點跟到新選中的分頁，而不是掉到 body", () => {
    render();
    openMore();

    act(() => listboxOptions()[1].click());

    expect(changes).toEqual(["progress"]);
    expect(tabValues()).toEqual(["overview", "students", "progress"]);
    expect(document.activeElement?.dataset.tabsValue).toBe("progress");
  });

  test("從「更多」選分頁被拒絕後，重量不搶走焦點在 input 上的使用者", () => {
    act(() => root.render(<RejectingHarness initial="students" />));
    openMore();

    const options = listboxOptions();
    act(() => options[options.length - 1].click());

    expect(changes).toEqual(["ai"]);
    expect(host.querySelector('[aria-selected="true"]').dataset.tabsValue).toBe("students");

    const input = document.createElement("input");
    host.append(input);
    act(() => input.focus());
    expect(document.activeElement).toBe(input);

    resize(460);
    expect(document.activeElement).toBe(input);
  });

  test("從「更多」選分頁被拒絕後，重量把焦點還給新的「更多」按鈕", () => {
    act(() => root.render(<RejectingHarness initial="students" />));
    openMore();

    const options = listboxOptions();
    act(() => options[options.length - 1].click());

    expect(changes).toEqual(["ai"]);
    expect(host.querySelector('[aria-selected="true"]').dataset.tabsValue).toBe("students");

    moreButton().focus();
    resize(460);
    expect(document.activeElement).toBe(moreButton());
  });

  test("從「更多」選分頁延後才套用 value 時，套用後焦點跟到新選中的分頁", () => {
    act(() => root.render(<DeferredHarness initial="students" />));
    openMore();

    const options = listboxOptions();
    act(() => options[options.length - 1].click());

    expect(changes).toEqual(["ai"]);
    expect(deferredNext).toBe("ai");
    expect(host.querySelector('[aria-selected="true"]').dataset.tabsValue).toBe("students");

    act(() => deferredApply("ai"));

    expect(host.querySelector('[aria-selected="true"]').dataset.tabsValue).toBe("ai");
    expect(document.activeElement?.dataset.tabsValue).toBe("ai");
  });

  test("「更多」開著時徽章變動不清掉清單選項，關掉後才重新量", () => {
    render();
    openMore();
    expect(listboxOptions().map((option) => option.textContent)).toEqual(["每週內容", "課堂監看", "AI 導師檢查"]);
    expect(document.activeElement?.getAttribute("role")).toBe("option");

    const changed = OPTIONS.map((option) => (option.value === "students" ? { ...option, badge: 33 } : option));
    act(() => root.render(<Harness initial="students" options={changed} />));

    expect(listboxOptions().map((option) => option.textContent)).toEqual(["每週內容", "課堂監看", "AI 導師檢查"]);
    expect(document.activeElement?.getAttribute("role")).toBe("option");

    act(() => moreButton().click());
    expect(tabValues()).toEqual(["overview", "students", "machines"]);
  });

  test("「更多」開著時變寬先不重排，關掉後才排回來", () => {
    render();
    openMore();

    available = 800;
    resize(900);

    expect(tabValues()).toEqual(["overview", "students", "machines"]);
    expect(listboxOptions()).toHaveLength(3);

    act(() => moreButton().click());
    expect(tabValues()).toHaveLength(OPTIONS.length);
    expect(moreButton()).toBeNull();
  });

  test("「更多」開著時變窄，關掉後收得更少", () => {
    render();
    openMore();

    available = 250;
    resize(260);

    expect(tabValues()).toEqual(["overview", "students", "machines"]);

    act(() => moreButton().click());
    expect(tabValues()).toEqual(["students"]);
  });

  test("「更多」開著時 options 縮減到全部放得下，之後再變窄仍會收進「更多」", () => {
    render();
    openMore();
    expect(listboxOptions()).toHaveLength(3);

    act(() => root.render(<Harness initial="students" options={OPTIONS.slice(0, 3)} />));
    expect(tabValues()).toEqual(["overview", "students", "machines"]);
    expect(moreButton()).toBeNull();

    available = 250;
    resize(260);
    expect(tabValues()).toEqual(["students"]);
    expect(moreButton()).not.toBeNull();
  });

  test("字型載完的重量在「更多」開著時延後，關掉後才執行", () => {
    const originalFonts = Object.getOwnPropertyDescriptor(document, "fonts");
    const listeners = new Map();
    Object.defineProperty(document, "fonts", {
      configurable: true,
      value: {
        ready: { then() {} },
        addEventListener(type, fn) { listeners.set(type, fn); },
        removeEventListener(type) { listeners.delete(type); },
      },
    });
    try {
      render();
      openMore();

      available = 800;
      act(() => listeners.get("loadingdone")());

      expect(tabValues()).toEqual(["overview", "students", "machines"]);

      act(() => moreButton().click());
      expect(tabValues()).toHaveLength(OPTIONS.length);
    } finally {
      if (originalFonts) Object.defineProperty(document, "fonts", originalFonts);
      else delete document.fonts;
    }
  });

  test("重量把「更多」換掉時，焦點在它身上會回到新按鈕；全部排開時改落到選中的分頁", () => {
    render();
    moreButton().focus();

    resize(460);
    expect(document.activeElement).toBe(moreButton());

    available = 800;
    resize(900);
    expect(document.activeElement?.dataset.tabsValue).toBe("students");
    expect(moreButton()).toBeNull();
  });

  test("外層變寬一路排回來，全部放得下「更多」就消失；變窄再收", () => {
    render();
    expect(moreButton()).not.toBeNull();

    available = 800;
    resize(900);
    expect(tabValues()).toHaveLength(OPTIONS.length);
    expect(moreButton()).toBeNull();

    available = 450;
    resize(470);
    expect(tabValues()).toEqual(["overview", "students", "machines"]);
  });
});
