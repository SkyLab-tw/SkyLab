// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import ReviewGame from "./ReviewGame";
import { createPixelI18n } from "../i18n";

let host;
let root;

function render(props = {}) {
  root = createRoot(host);
  act(() => {
    root.render(
      <I18nextProvider i18n={createPixelI18n("zh-TW")}>
        <ReviewGame {...props} />
      </I18nextProvider>,
    );
  });
}

function buttonByText(text) {
  const button = [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
  expect(button).not.toBeUndefined();
  return button;
}

function approveCount() {
  return [...host.querySelectorAll("button")].filter((b) => b.textContent.includes("核准")).length;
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

test("preview 與 onWin 已移除：傳入也只從初始容量、兩筆待審核、尚無已處理開始", () => {
  const onWin = vi.fn();
  render({ preview: true, onWin });

  expect(host.textContent).toContain("62%");
  expect(approveCount()).toBe(2);
  expect(host.textContent).toContain("核准的申請會排進這裡");
  expect(host.textContent).toContain("已處理 0 件・自動開機 0 台");
  expect(onWin).not.toHaveBeenCalled();
});

test("待審核超過四筆時，最舊的申請不會消失", () => {
  render();
  expect(approveCount()).toBe(2);

  // 25% 放不下 → 改選週四（佇列 3 筆）
  act(() => buttonByText("學生再送一筆申請").click());
  act(() => buttonByText("改選 週四 10:00").click());
  // 6% 放得下（佇列 4 筆）
  act(() => buttonByText("學生再送一筆申請").click());
  expect(approveCount()).toBe(4);

  // 30% 放不下 → 改選週四：佇列變 5 筆，第一筆林同學仍在待審核
  act(() => buttonByText("學生再送一筆申請").click());
  act(() => buttonByText("改選 週四 10:00").click());

  expect(approveCount()).toBe(5);
  expect(host.textContent).toContain("林同學");
});
