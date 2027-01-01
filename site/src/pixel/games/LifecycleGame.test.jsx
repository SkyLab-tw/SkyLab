// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import LifecycleGame from "./LifecycleGame";
import { createPixelI18n } from "../i18n";

let host;
let root;

function render(props = {}) {
  root = createRoot(host);
  act(() => {
    root.render(
      <I18nextProvider i18n={createPixelI18n("zh-TW")}>
        <LifecycleGame {...props} />
      </I18nextProvider>,
    );
  });
}

function machine() {
  return host.querySelector("[data-phase]");
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
  host.remove();
  vi.useRealTimers();
});

test("快轉到到期日會先進入 recycling 播消散動畫，900ms 後才變成 empty", () => {
  render();
  expect(machine().getAttribute("data-phase")).toBe("empty");

  act(() => host.querySelector('[data-act="created"]').click());
  expect(machine().getAttribute("data-phase")).toBe("building");

  act(() => {
    vi.advanceTimersByTime(1600);
  });
  expect(machine().getAttribute("data-phase")).toBe("running");

  act(() => host.querySelector('[data-act="recycled"]').click());
  expect(machine().getAttribute("data-phase")).toBe("expiring");

  act(() => {
    vi.advanceTimersByTime(1600);
  });
  // 關機後進入回收：機器還在畫面上（data-phase=recycling 會套用 px-dissolve），
  // 按鈕停用，提示文字也換成到期處理中
  expect(machine().getAttribute("data-phase")).toBe("recycling");
  expect(host.textContent).toContain("vm-2481");
  expect(host.querySelector('[data-act="recycled"]').disabled).toBe(true);
  expect(host.textContent).toContain("到期處理中");

  act(() => {
    vi.advanceTimersByTime(900);
  });
  expect(machine().getAttribute("data-phase")).toBe("empty");
  expect(host.textContent).toContain("寬限 7 天後回收 vm-2481");
});

test("連按六次建立快照，編號遞增不重複，只顯示最近四張", () => {
  render();
  act(() => host.querySelector('[data-act="created"]').click());
  act(() => {
    vi.advanceTimersByTime(1600);
  });

  for (let i = 0; i < 6; i += 1) {
    act(() => host.querySelector('[data-act="snapshot"]').click());
  }

  // 只顯示最近四張，snap-01／snap-02 已被擠掉；snap-05 只出現一次標籤加一次紀錄
  expect(host.textContent).not.toContain("snap-01");
  expect(host.textContent).not.toContain("snap-02");
  expect(host.textContent).toContain("snap-06");
  expect(host.textContent.split("snap-05").length - 1).toBe(2);
  expect(host.textContent.split("snap-03").length - 1).toBe(2);
});

test("等待核准時快轉到到期日，核准計時器不會在關機後還觸發", () => {
  render();
  act(() => host.querySelector('[data-act="created"]').click());
  act(() => {
    vi.advanceTimersByTime(1600);
  });

  act(() => host.querySelector('[data-act="resized"]').click());
  act(() => {
    vi.advanceTimersByTime(100);
  });
  act(() => host.querySelector('[data-act="recycled"]').click());
  act(() => {
    vi.advanceTimersByTime(3000);
  });

  expect(machine().getAttribute("data-phase")).toBe("empty");
  expect(host.textContent).toContain("寬限 7 天後回收 vm-2481");
  expect(host.textContent).not.toContain("管理員核准了規格申請");
});

test("preview 與 onWin 已移除：傳入也只從空狀態開始，流程走完不呼叫 onWin", () => {
  const onWin = vi.fn();
  render({ preview: true, onWin });
  expect(machine().getAttribute("data-phase")).toBe("empty");

  act(() => host.querySelector('[data-act="created"]').click());
  act(() => {
    vi.advanceTimersByTime(1600);
  });
  act(() => host.querySelector('[data-act="snapshot"]').click());
  act(() => host.querySelector('[data-act="resized"]').click());
  act(() => {
    vi.advanceTimersByTime(1200);
  });
  act(() => host.querySelector('[data-act="resized"]').click());
  act(() => {
    vi.advanceTimersByTime(1400);
  });
  act(() => host.querySelector('[data-act="recycled"]').click());
  act(() => {
    vi.advanceTimersByTime(2500);
  });

  expect(machine().getAttribute("data-phase")).toBe("empty");
  expect(onWin).not.toHaveBeenCalled();
});
