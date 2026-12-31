// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import PlacementGame from "./PlacementGame";
import { createPixelI18n } from "../i18n";

let host;
let root;

function render(onEvent) {
  root = createRoot(host);
  act(() => {
    root.render(
      <I18nextProvider i18n={createPixelI18n("zh-TW")}>
        <PlacementGame onEvent={onEvent} />
      </I18nextProvider>,
    );
  });
}

function pickCourse(name) {
  const chip = [...host.querySelectorAll('button[role="radio"]')].find((b) => b.textContent.includes(name));
  expect(chip).not.toBeUndefined();
  act(() => chip.click());
}

function bestAddLoadButton() {
  // 最佳主機的「模擬變忙」按鈕帶 data-act="moved"，其餘沒有
  const button = host.querySelector('[data-act="moved"]');
  expect(button).not.toBeNull();
  return button;
}

function pressBest(times) {
  for (let i = 0; i < times; i += 1) {
    act(() => bestAddLoadButton().click());
  }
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

test("深度學習實作：對被選中的主機按「模擬變忙」就會改放別台，moved 只發一次", () => {
  const onEvent = vi.fn();
  render(onEvent);

  pickCourse("深度學習實作");
  // 起始只有一台放得下 ml 時，按一次就會讓它變 full、bestNode 變 null；
  // 有兩台帶 GPU 時，按一次最佳主機就會換台並發出 moved，再按一次換回來也不該再發一次
  pressBest(2);

  expect(onEvent).toHaveBeenCalledWith("moved", undefined);
  expect(onEvent.mock.calls.filter(([name]) => name === "moved")).toHaveLength(1);
});

test("換選另一個需求但最佳主機沒變時，之後換台仍會發出 moved", () => {
  const onEvent = vi.fn();
  render(onEvent);

  pickCourse("Python 程式入門");
  // 換成 web：最佳主機仍是 pve-01，但第一台最佳主機要重新記成 web 的 pve-01
  pickCourse("網頁伺服器實作");
  // pve-01 兩次後分數降到 33，改放 pve-02（40 分）
  pressBest(2);

  expect(onEvent).toHaveBeenCalledWith("moved", undefined);
});

test("重複點同一個需求時，之後換台仍會發出 moved", () => {
  const onEvent = vi.fn();
  render(onEvent);

  pickCourse("Python 程式入門");
  pickCourse("Python 程式入門");
  pressBest(2);

  expect(onEvent).toHaveBeenCalledWith("moved", undefined);
});
