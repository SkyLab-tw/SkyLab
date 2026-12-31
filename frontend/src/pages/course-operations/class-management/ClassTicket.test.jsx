// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, describe, expect, test } from "vitest";
import ClassTicket from "./ClassTicket";

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
});

function mountTicket(progress) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(
      <ClassTicket
        id="class-1"
        status="provisioning"
        statusLabel="正在建立"
        title="網路實務"
        fields={[]}
        progress={progress}
        onOpen={() => {}}
      />,
    );
  });
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return container;
}

/** 票根條碼裡已完成的條數（條碼容器是 aria-hidden 的那一塊） */
function doneBars(container) {
  const barcode = container.querySelector('[aria-hidden="true"]');
  return [...barcode.children].filter((bar) => String(bar.className).includes("barDone")).length;
}

describe("ClassTicket 票根條碼", () => {
  test("只建好 1 台時至少亮一條，不會看起來還沒開始", () => {
    const container = mountTicket({ label: "機器建立", done: 1, total: 100 });

    expect(doneBars(container)).toBeGreaterThanOrEqual(1);
  });

  test("只剩 1 台沒建好時不會全滿，不會看起來已經建完", () => {
    const container = mountTicket({ label: "機器建立", done: 99, total: 100 });

    expect(doneBars(container)).toBeLessThan(24);
  });

  test("全部建好時條碼全滿", () => {
    const container = mountTicket({ label: "機器建立", done: 100, total: 100 });

    expect(doneBars(container)).toBe(24);
  });

  test("一台都還沒建好時條碼一條都不亮", () => {
    const container = mountTicket({ label: "機器建立", done: 0, total: 100 });

    expect(doneBars(container)).toBe(0);
  });
});
