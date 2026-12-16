// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test } from "vitest";
import Stepper from "./Stepper";

/* 步驟列放不下時收成精簡版（只留目前步驟的標籤）。看的是步驟列自己的寬度：
   桌機開著 AI 助手時視窗很寬、內容區卻只剩一半，原本目前步驟會被捲到看不見的地方。
   happy-dom 沒有版面，這裡指定「完整排開最少要多寬」與「實際有多寬」。 */

const STEPS = [
  { key: "schedule", label: "Class & Schedule", done: true },
  { key: "students", label: "Student List", done: true },
  { key: "environment", label: "Teaching Environment", done: true },
  { key: "weekly", label: "Weekly Tasks", done: true },
  { key: "confirm", label: "Confirm" },
];

let host, root, needed, available, measuredCompact, resize;
const realResizeObserver = globalThis.ResizeObserver;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  needed = 800;
  available = 1000;
  measuredCompact = [];
  resize = null;
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", {
    configurable: true,
    get() {
      if (this.tagName !== "OL") return 0;
      /* 量的當下必須是完整標籤、寬度壓到 0 的狀態，量到的才是「最少要多寬」 */
      measuredCompact.push(this.hasAttribute("data-compact") || !/^0(px)?$/.test(this.style.width));
      return needed;
    },
  });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.tagName === "OL" ? available : 0; },
  });
  globalThis.ResizeObserver = class {
    constructor(callback) { resize = callback; }
    observe() {}
    disconnect() {}
  };
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  delete HTMLElement.prototype.scrollWidth;
  delete HTMLElement.prototype.clientWidth;
  globalThis.ResizeObserver = realResizeObserver;
});

const track = () => host.querySelector("ol");
const render = (props) => act(async () => root.render(
  <Stepper steps={STEPS} activeKey="confirm" onSelect={() => {}} ariaLabel="steps" {...props} />,
));

test("放得下：標籤全部照常顯示", async () => {
  await render();
  expect(track().hasAttribute("data-compact")).toBe(false);
  expect(track().style.width).toBe("");
});

test("放不下：收成精簡版；量的時候先恢復完整標籤，量完把寬度還原", async () => {
  available = 560;
  await render();
  expect(track().hasAttribute("data-compact")).toBe(true);
  expect(track().style.width).toBe("");
  expect(measuredCompact.length).toBeGreaterThan(0);
  expect(measuredCompact.every((wrong) => wrong === false)).toBe(true);
});

test("外層變寬變窄時跟著收放（開關 AI 助手）", async () => {
  await render();
  expect(track().hasAttribute("data-compact")).toBe(false);

  available = 560;
  await act(async () => resize());
  expect(track().hasAttribute("data-compact")).toBe(true);

  available = 1000;
  await act(async () => resize());
  expect(track().hasAttribute("data-compact")).toBe(false);
});

test("換成較長的標籤（換語言）後重新判斷", async () => {
  available = 700;
  needed = 600;
  await render();
  expect(track().hasAttribute("data-compact")).toBe(false);

  needed = 800;
  await render({ steps: STEPS.map((step) => ({ ...step, label: `${step.label} (long)` })) });
  expect(track().hasAttribute("data-compact")).toBe(true);
});

test("精簡時只剩圓點的步驟帶 title 說出名稱；目前步驟與恢復完整標籤後不帶", async () => {
  available = 560;
  await render({ activeKey: "students" });
  const titleOf = (label) => track().querySelector(`button[data-step-label="${label}"]`).getAttribute("title");
  expect(titleOf("Class & Schedule")).toBe("Class & Schedule");
  expect(titleOf("Confirm")).toBe("Confirm");
  expect(titleOf("Student List")).toBeNull();

  /* 換到下一步：新的目前步驟拿掉 title，剛離開的那一步補上 */
  await render({ activeKey: "environment" });
  expect(titleOf("Teaching Environment")).toBeNull();
  expect(titleOf("Student List")).toBe("Student List");

  available = 1000;
  await act(async () => resize());
  expect(track().querySelectorAll("button[title]")).toHaveLength(0);
});
