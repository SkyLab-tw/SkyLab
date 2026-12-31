// @vitest-environment happy-dom
/*
 * 工具列搜尋框的 Esc 清除：組字中的 Esc 是取消這次選字（注音、倉頡、日文輸入法），
 * 不能把已經打好的搜尋字一起清掉；只有不在組字期間的 Esc 才清除。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

vi.mock("react-i18next", async (importOriginal) => ({ ...await importOriginal(), useTranslation: () => ({ t: (key) => key }) }));

import ToolbarSearch from "./ToolbarSearch";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

const pressEscape = (input, { isComposing = false, keyCode } = {}) => {
  const event = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true, ...(keyCode === undefined ? {} : { keyCode }) });
  if (isComposing) Object.defineProperty(event, "isComposing", { value: true });
  act(() => { input.dispatchEvent(event); });
  return event;
};

test("Escape clears the search text", () => {
  const onChange = vi.fn();
  act(() => { root.render(<ToolbarSearch value="王小" onChange={onChange} placeholder="搜尋名稱" />); });
  pressEscape(host.querySelector("input"));
  expect(onChange).toHaveBeenCalledWith("");
});

test("Escape during IME composition does not clear the search text", () => {
  const onChange = vi.fn();
  act(() => { root.render(<ToolbarSearch value="王小" onChange={onChange} placeholder="搜尋名稱" />); });
  pressEscape(host.querySelector("input"), { isComposing: true });
  expect(onChange).not.toHaveBeenCalled();
});

test("Escape reported with keyCode 229 during composition does not clear the search text", () => {
  const onChange = vi.fn();
  act(() => { root.render(<ToolbarSearch value="王小" onChange={onChange} placeholder="搜尋名稱" />); });
  pressEscape(host.querySelector("input"), { keyCode: 229 });
  expect(onChange).not.toHaveBeenCalled();
});

test("Escape with an empty search text does nothing", () => {
  const onChange = vi.fn();
  act(() => { root.render(<ToolbarSearch value="" onChange={onChange} placeholder="搜尋名稱" />); });
  pressEscape(host.querySelector("input"));
  expect(onChange).not.toHaveBeenCalled();
});
