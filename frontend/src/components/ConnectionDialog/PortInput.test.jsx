// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import PortInput from "./PortInput";

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

/* 受控外框：模擬父層把 onChange 寫回 value，Enter 套用選項時看得到欄位真的變 */
function Harness({ onChange }) {
  const [value, setValue] = useState("");
  return (
    <PortInput
      id="port"
      value={value}
      onChange={(next) => {
        onChange(next);
        setValue(next);
      }}
    />
  );
}

let root;
let host;

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

const input = () => host.querySelector("[data-port-input]");
const toggle = () => host.querySelector("button[aria-label='ConnectionDialog.commonPorts']");
const menuOpen = () => document.querySelector('[role="listbox"]') !== null;

async function mount(onChange) {
  await act(async () => {
    root.render(<Harness onChange={onChange} />);
  });
}

function setInputValue(el, value) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

async function keyDown(el, key) {
  await act(async () => {
    el.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }));
  });
}

test("選單開著時打字再按 Enter，不會把預設項目蓋掉剛打的 port", async () => {
  const onChange = vi.fn();
  await mount(onChange);

  await act(async () => { toggle().click(); });
  expect(menuOpen()).toBe(true);

  await act(async () => { setInputValue(input(), "9000"); });
  expect(onChange).toHaveBeenCalledWith("9000");
  expect(menuOpen()).toBe(false);

  await keyDown(input(), "Enter");
  expect(onChange).toHaveBeenCalledTimes(1);
  expect(input().value).toBe("9000");
});

test("用 ↓ 開選單後打字再按 Enter，欄位仍保留打好的 port", async () => {
  const onChange = vi.fn();
  await mount(onChange);

  await keyDown(input(), "ArrowDown");
  expect(menuOpen()).toBe(true);

  await act(async () => { setInputValue(input(), "9000"); });
  expect(menuOpen()).toBe(false);

  await keyDown(input(), "Enter");
  expect(onChange).toHaveBeenCalledTimes(1);
  expect(onChange).toHaveBeenCalledWith("9000");
});

test("沒打字時選單開著按 Enter，仍套用高亮的預設項目", async () => {
  const onChange = vi.fn();
  await mount(onChange);

  await act(async () => { toggle().click(); });
  await keyDown(input(), "Enter");

  expect(onChange).toHaveBeenCalledWith("80");
  expect(menuOpen()).toBe(false);
});

test("用 ↑↓ 選過之後按 Enter，套用選中的項目", async () => {
  const onChange = vi.fn();
  await mount(onChange);

  await act(async () => { toggle().click(); });
  await keyDown(input(), "ArrowDown");
  await keyDown(input(), "Enter");

  expect(onChange).toHaveBeenCalledWith("443");
});
