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

test("writeText 成功時直接寫入，不走舊式複製", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  setClipboard({ writeText });
  document.execCommand = vi.fn(() => true);

  await expect(copyText("hello")).resolves.toBe(true);
  expect(writeText).toHaveBeenCalledWith("hello");
  expect(document.execCommand).not.toHaveBeenCalled();
});

test("writeText 寫入失敗時改走舊式複製，值寫進 textarea 後再移除", async () => {
  setClipboard({ writeText: vi.fn().mockRejectedValue(new Error("denied")) });
  let valueInTextarea;
  document.execCommand = vi.fn((command) => {
    expect(command).toBe("copy");
    valueInTextarea = document.querySelector("textarea")?.value;
    return true;
  });

  await expect(copyText("退路內容")).resolves.toBe(true);
  expect(valueInTextarea).toBe("退路內容");
  expect(document.querySelector("textarea")).toBeNull();
});

test("沒有 Clipboard API 時改走舊式複製", async () => {
  setClipboard(undefined);
  document.execCommand = vi.fn(() => true);

  await expect(copyText("hello")).resolves.toBe(true);
  expect(document.execCommand).toHaveBeenCalledWith("copy");
});

test("clipboard 有但沒有 writeText 時也改走舊式複製", async () => {
  setClipboard({});
  document.execCommand = vi.fn(() => true);

  await expect(copyText("hello")).resolves.toBe(true);
  expect(document.execCommand).toHaveBeenCalledWith("copy");
});

test("兩種方式都失敗時回報失敗", async () => {
  setClipboard({ writeText: vi.fn().mockRejectedValue(new Error("denied")) });
  document.execCommand = vi.fn(() => false);

  await expect(copyText("hello")).resolves.toBe(false);
});

test("沒有 execCommand 時回報失敗", async () => {
  setClipboard(undefined);
  delete document.execCommand;

  await expect(copyText("hello")).resolves.toBe(false);
  expect(legacyCopyText("hello")).toBe(false);
});

test("execCommand 拋出例外時回報失敗並移除 textarea", () => {
  document.execCommand = vi.fn(() => { throw new Error("blocked"); });

  expect(legacyCopyText("hello")).toBe(false);
  expect(document.querySelector("textarea")).toBeNull();
});

test("舊式複製完成後把焦點還給原本有焦點的元素", () => {
  const button = document.createElement("button");
  document.body.append(button);
  button.focus();
  expect(document.activeElement).toBe(button);
  document.execCommand = vi.fn(() => true);

  expect(legacyCopyText("hello")).toBe(true);
  expect(document.activeElement).toBe(button);
});
