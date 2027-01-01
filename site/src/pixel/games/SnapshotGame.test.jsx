// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test } from "vitest";

import SnapshotGame from "./SnapshotGame";
import { createPixelI18n } from "../i18n";

let host;
let root;

function render() {
  root = createRoot(host);
  act(() => {
    root.render(
      <I18nextProvider i18n={createPixelI18n("zh-TW")}>
        <SnapshotGame />
      </I18nextProvider>,
    );
  });
}

function buttonByAct(actName) {
  const button = host.querySelector(`[data-act="${actName}"]`);
  expect(button).not.toBeNull();
  return button;
}

function termBody() {
  // 終端機第一行 <p> 的父層就是 termBody（樣式類名由 CSS Modules 產生，不靠它找）
  return host.querySelector("p").parentElement;
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
  host.remove();
});

test("終端機內容變動時會捲到底，讓最新的輸出看得到", () => {
  render();
  const body = termBody();
  // happy-dom 的 scrollHeight 預設是 0，模擬內容比可視高度高
  Object.defineProperty(body, "scrollHeight", { value: 999, configurable: true });
  body.scrollTop = 0;

  act(() => buttonByAct("snapshot").click());
  act(() => buttonByAct("broke").click());

  expect(body.scrollTop).toBe(999);

  // 再做一輪還原，最後一行（檔案清單）也要捲到底
  act(() => buttonByAct("restored").click());
  expect(body.scrollTop).toBe(999);
  expect(host.textContent).toContain("lab-03.py  notes.md  report.md");
});
