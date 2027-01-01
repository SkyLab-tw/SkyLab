// @vitest-environment happy-dom
/**
 * 複製工具：Clipboard API 可用時直接寫入，不可用或寫入失敗時走舊式
 * textarea + execCommand 退路；舊式複製要清掉暫時元素並把焦點還給
 * 原本有焦點的元素，兩種方式都失敗才回報失敗。
 */
import { afterEach, expect, test, vi } from "vitest";
import { copyText, legacyCopyText } from "./copyText";

function setClipboard(value) {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value });
}

afterEach(() => {
  delete document.execCommand;
  setClipboard(undefined);
  document.body.innerHTML = "";
});

test("execCommand 拋出例外時回報失敗並移除 textarea", () => {
  document.execCommand = vi.fn(() => { throw new Error("blocked"); });

  expect(legacyCopyText("hello")).toBe(false);
  expect(document.querySelector("textarea")).toBeNull();
});
