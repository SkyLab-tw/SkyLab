// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import FirewallGame from "./FirewallGame";
import { createPixelI18n } from "../i18n";

let host;
let root;

function render(props = {}) {
  root = createRoot(host);
  act(() => {
    root.render(
      <I18nextProvider i18n={createPixelI18n("zh-TW")}>
        <FirewallGame {...props} />
      </I18nextProvider>,
    );
  });
}

function fire(el, type, init = {}) {
  const event = new window.MouseEvent(type, { bubbles: true, cancelable: true, ...init });
  el.dispatchEvent(event);
}

function handle(label) {
  return host.querySelector(`[aria-label="${label}"]`);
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

test("preview 與 onWin 已移除：傳入也只從沒有規則開始，操作提示一律顯示", () => {
  const onWin = vi.fn();
  render({ preview: true, onWin });

  expect(host.textContent).toContain("還沒有規則：外面進來的連線全部擋下");
  expect(host.textContent).toContain("從節點右邊的圓點拉一條線到另一台");
  expect(host.textContent).not.toContain("互通 web-01 → db-01:3306");
  expect(onWin).not.toHaveBeenCalled();
});

test("按下圓點只移動 1px 就放開，視為點一下並進入選目的地", () => {
  render();
  const h = handle("從 網際網路 拉線");
  expect(h).not.toBeNull();

  act(() => fire(h, "pointerdown", { clientX: 100, clientY: 100, button: 0 }));
  act(() => fire(h, "pointermove", { clientX: 101, clientY: 100 }));
  act(() => fire(h, "pointerup", { clientX: 101, clientY: 100 }));
  act(() => fire(h, "click", { detail: 1 }));

  expect(h.getAttribute("aria-pressed")).toBe("true");
  expect(host.textContent).toContain("再選目的地：網際網路");
});

test("拖曳後 pointercancel 會清掉拖曳狀態，下一次點圓點不會被吃掉", () => {
  render();
  const h = handle("從 web-01 拉線");

  act(() => fire(h, "pointerdown", { clientX: 100, clientY: 100, button: 0 }));
  act(() => fire(h, "pointermove", { clientX: 120, clientY: 100 }));
  act(() => fire(h, "pointercancel"));
  act(() => fire(h, "click", { detail: 1 }));

  expect(h.getAttribute("aria-pressed")).toBe("true");
});

test("拖曳放開後用鍵盤按圓點（detail 為 0）不會被殘留的拖曳狀態吃掉", () => {
  render();
  const h = handle("從 db-01 拉線");

  act(() => fire(h, "pointerdown", { clientX: 100, clientY: 100, button: 0 }));
  act(() => fire(h, "pointermove", { clientX: 130, clientY: 100 }));
  act(() => fire(h, "pointerup", { clientX: 130, clientY: 100 }));
  act(() => fire(h, "click", { detail: 0 }));

  expect(h.getAttribute("aria-pressed")).toBe("true");
});

function openConnDialog() {
  const webHandle = handle("從 web-01 拉線");
  act(() => webHandle.click());
  const dbNode = host.querySelector('[data-node="db"]');
  act(() => dbNode.click());
  const input = host.querySelector('input[inputmode="numeric"]');
  expect(input).not.toBeNull();
  return input;
}

function setPort(input, value) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
  act(() => {
    setter.call(input, value);
    input.dispatchEvent(new window.Event("input", { bubbles: true }));
  });
}

function submitButton() {
  return host.querySelector('button[type="submit"]');
}

test("連接埠 0 與超過 65535 時按鈕停用，合法連接埠才會建立規則", () => {
  render();
  const input = openConnDialog();

  setPort(input, "0");
  expect(submitButton().disabled).toBe(true);
  act(() => input.closest("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
  expect(host.textContent).toContain("還沒有規則");

  setPort(input, "99999");
  expect(submitButton().disabled).toBe(true);
  act(() => input.closest("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
  expect(host.textContent).toContain("還沒有規則");
  expect(host.textContent).not.toContain("99999");

  setPort(input, "3306");
  expect(submitButton().disabled).toBe(false);
  act(() => input.closest("form").dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true })));
  expect(host.textContent).toContain("互通 web-01 → db-01:3306");
});
