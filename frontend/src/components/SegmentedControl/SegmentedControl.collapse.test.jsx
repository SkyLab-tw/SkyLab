// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import SegmentedControl from "./SegmentedControl";

vi.mock("../MIcon", () => ({ default: ({ name }) => <i data-icon={name} /> }));

/* happy-dom 不排版：把分段組「全部展開需要的寬度」與「實際可用寬度」接成可調的數字，
   ResizeObserver 換成手動觸發，模擬視窗變寬、變窄 */
const OPTIONS = [
  { value: "all", label: "全部類型" },
  { value: "vm", label: "VM 申請", badge: 3 },
  { value: "spec", label: "規格變更" },
  { value: "restore", label: "還原備份", buttonProps: { disabled: true } },
];
const NATURAL_WIDTH = 650;

let host;
let root;
let available;
let resizeObservers;
let buttonOverflows;
const originalResizeObserver = globalThis.ResizeObserver;

const isExpandedGroup = (el) => el.getAttribute?.("role") === "group" && !/segmentCollapsed/.test(el.className);

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  available = 600;
  buttonOverflows = false;
  resizeObservers = [];
  globalThis.ResizeObserver = class {
    constructor(callback) { this.callback = callback; this.targets = []; resizeObservers.push(this); }
    observe(target) { this.targets.push(target); }
    disconnect() { this.targets = []; }
  };
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", {
    configurable: true,
    get() {
      if (isExpandedGroup(this)) return NATURAL_WIDTH;
      if (this.hasAttribute?.("aria-pressed")) return buttonOverflows ? 200 : 0;
      return 0;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() {
      if (this.getAttribute?.("role") === "group") return available;
      if (this.hasAttribute?.("aria-pressed")) return buttonOverflows ? 100 : 0;
      return 0;
    },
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
  globalThis.ResizeObserver = originalResizeObserver;
});

/** 觸發一次尺寸通知：每個觀察者只收到自己觀察的元素，全部回報同一個寬高 */
const resize = (width, height = 40) => act(() => {
  for (const observer of [...resizeObservers]) {
    if (observer.targets.length) {
      observer.callback(observer.targets.map((target) => ({ target, contentRect: { width, height } })));
    }
  }
});
const trigger = () => host.querySelector('[aria-haspopup="listbox"]');
const segments = () => [...host.querySelectorAll("[aria-pressed]")];

/** 只通知元件自己寬度變化，外層祖先不報：模擬同一列的兄弟元素把切換器擠窄，
    或收成下拉後觸發鈕跟著目前選項的標籤變寬變窄 */
const resizeGroupOnly = (width, height = 40) => act(() => {
  const group = host.querySelector('[role="group"]');
  for (const observer of [...resizeObservers]) {
    if (observer.targets.includes(group)) {
      observer.callback([{ target: group, contentRect: { width, height } }]);
    }
  }
});

function render(onChange = () => {}, value = "all", { fullWidth = false, options = OPTIONS } = {}) {
  act(() => root.render(<SegmentedControl options={options} value={value} onChange={onChange} ariaLabel="類型" fullWidth={fullWidth} />));
}

describe("SegmentedControl 放不下時收成下拉", () => {
  test("放得下就是分段，不出現下拉鈕", () => {
    available = 800;
    render();

    expect(trigger()).toBeNull();
    expect(segments()).toHaveLength(4);
  });

  test("放不下收成下拉；外層變寬再展開，變窄又收回", () => {
    render();
    expect(trigger()).not.toBeNull();
    expect(trigger().textContent).toContain("全部類型");
    expect(segments()).toHaveLength(0);
    expect(host.querySelector('[role="group"]').getAttribute("aria-label")).toBe("類型");

    available = 700;
    resize(900);
    expect(trigger()).toBeNull();
    expect(segments()).toHaveLength(4);

    available = 600;
    resize(620);
    expect(trigger()).not.toBeNull();
  });

  test("下拉清單：列出全部選項、停用的不能選，選了回傳 value", () => {
    const onChange = vi.fn();
    render(onChange);
    act(() => trigger().click());

    const listbox = document.querySelector('[role="listbox"]');
    expect(listbox.getAttribute("aria-label")).toBe("類型");
    const options = [...listbox.querySelectorAll('[role="option"]')];
    expect(options.map((option) => option.getAttribute("aria-selected"))).toEqual(["true", "false", "false", "false"]);
    expect(options[3].disabled).toBe(true);

    act(() => options[1].click());
    expect(onChange).toHaveBeenCalledWith("vm");
  });

  test("清單開著時只有高度變化不會重量、不會把清單關掉", () => {
    render();
    resize(620, 40);
    act(() => trigger().click());
    expect(document.querySelector('[role="listbox"]')).not.toBeNull();

    resize(620, 900);
    expect(document.querySelector('[role="listbox"]')).not.toBeNull();
    expect(trigger().getAttribute("aria-expanded")).toBe("true");
  });

  test("清單關著時只有高度變化不會重量、不會重建觸發鈕", () => {
    render();
    resize(620, 40);
    const before = trigger();
    expect(before).not.toBeNull();

    resize(620, 900);
    expect(trigger()).toBe(before);
    expect(segments()).toHaveLength(0);
  });

  test("觸發鈕握著焦點時展開又收回被重建，焦點回到新按鈕", () => {
    render();
    resize(620, 40);
    act(() => trigger().focus());
    expect(document.activeElement).toBe(trigger());
    const before = trigger();

    resize(640);
    expect(trigger()).not.toBe(before);
    expect(document.activeElement).toBe(trigger());
  });

  test("fullWidth 時某段內容比按鈕還寬、整組沒溢出也會收成下拉", () => {
    available = 800;
    buttonOverflows = true;
    render(() => {}, "all", { fullWidth: true });

    expect(trigger()).not.toBeNull();
    expect(segments()).toHaveLength(0);
  });

  test("fullWidth 時各段放得下就維持分段", () => {
    available = 800;
    render(() => {}, "all", { fullWidth: true });

    expect(trigger()).toBeNull();
    expect(segments()).toHaveLength(4);
  });

  test("分段狀態只有自己變窄時會收成下拉", () => {
    available = 800;
    render();
    expect(segments()).toHaveLength(4);

    resizeGroupOnly(800);
    expect(segments()).toHaveLength(4);

    available = 600;
    resizeGroupOnly(600);
    expect(trigger()).not.toBeNull();
    expect(segments()).toHaveLength(0);
  });

  test("收合狀態只有自己寬度變化時觸發鈕仍是同一個節點", () => {
    render();
    const group = host.querySelector('[role="group"]');
    expect(resizeObservers.some((observer) => observer.targets.includes(group))).toBe(true);
    const before = trigger();
    expect(before).not.toBeNull();

    resizeGroupOnly(520);
    expect(trigger()).toBe(before);
    expect(segments()).toHaveLength(0);
  });

  test("收合後改傳較短的 options 且放得下時展開回分段", () => {
    render();
    expect(trigger()).not.toBeNull();

    available = 800;
    render(() => {}, "all", {
      options: [
        { value: "all", label: "全部" },
        { value: "vm", label: "VM" },
      ],
    });

    expect(trigger()).toBeNull();
    expect(segments()).toHaveLength(2);
  });

  test("收合清單開著時選項內容變短也不重量、不關清單", () => {
    render();
    act(() => trigger().click());
    expect(document.querySelector('[role="listbox"]')).not.toBeNull();
    const before = trigger();

    available = 800;
    render(() => {}, "all", {
      options: [
        { value: "all", label: "全部" },
        { value: "vm", label: "VM" },
      ],
    });

    expect(trigger()).toBe(before);
    expect(document.querySelector('[role="listbox"]')).not.toBeNull();
    expect(segments()).toHaveLength(0);
  });
});
