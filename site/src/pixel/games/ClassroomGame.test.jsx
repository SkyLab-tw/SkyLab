// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import ClassroomGame from "./ClassroomGame";
import { createPixelI18n } from "../i18n";

let host;
let root;

function render(props = {}) {
  root = createRoot(host);
  act(() => {
    root.render(
      <I18nextProvider i18n={createPixelI18n("zh-TW")}>
        <ClassroomGame {...props} />
      </I18nextProvider>,
    );
  });
}

function advance(ms) {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
}

function click(actName) {
  act(() => host.querySelector(`[data-act="${actName}"]`).click());
}

function seatButtons(state) {
  return [...host.querySelectorAll(`button[data-state="${state}"]`)];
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

test("preview 與 onWin 已移除：傳入也只從全關機開始，檢查完不呼叫 onWin 且用完整結果文案", () => {
  const onWin = vi.fn();
  render({ preview: true, onWin });

  expect(seatButtons("off")).toHaveLength(40);
  expect(host.textContent).toContain("0 / 40 台在線");

  click("built");
  advance(1200);
  advance(2000);
  click("fixed");
  advance(1800);
  click("checked");
  advance(2000);

  expect(onWin).not.toHaveBeenCalled();
  expect(host.textContent).toContain("36 人通過・4 人沒通過（點紅色座位看哪一項沒過）");
});

test("建置失敗與重建中的座位，提示只顯示座位編號，不顯示假的 CPU 用量", () => {
  render();

  click("built");
  advance(1200);
  advance(2000);

  const stuck = seatButtons("stuck");
  expect(stuck).toHaveLength(3);
  expect(stuck[0].getAttribute("title")).toBe("pc-07");
  expect(stuck[0].getAttribute("title")).not.toContain("CPU");

  const on = seatButtons("on");
  expect(on.length).toBeGreaterThan(0);
  expect(on[0].getAttribute("title")).toContain("CPU");

  click("fixed");
  const restarting = seatButtons("restarting");
  expect(restarting).toHaveLength(3);
  expect(restarting[0].getAttribute("title")).toBe("pc-07");
  expect(restarting[0].getAttribute("title")).not.toContain("CPU");
});
