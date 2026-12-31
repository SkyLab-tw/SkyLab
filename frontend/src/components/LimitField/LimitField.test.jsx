// @vitest-environment happy-dom
/**
 * 上限欄位：數字＋「無限制」勾選（0）；可留空的欄位取消勾選回到空白；單位只在填了數字時出現；說明掛 aria-describedby。
 */
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import LimitField from "./LimitField";

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

let host, root, changes;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  changes = [];
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

function Harness({ initial, field }) {
  const [value, setValue] = useState(initial);
  return (
    <LimitField
      idPrefix="t"
      field={field}
      value={value}
      onChange={(next) => { changes.push(next); setValue(next); }}
    />
  );
}

const OVERRIDE = { key: "rpm", label: "每分鐘點數", min: 1, max: 1000, fallback: "", placeholder: "依角色預設（20）", unit: "點/分", hint: "所有金鑰共用" };
const input = () => host.querySelector("#t-rpm");
const checkbox = () => host.querySelector('input[type="checkbox"]');
const unit = () => host.querySelector('[aria-hidden="true"]');

function typeInto(el, value) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}

async function blur(el) {
  await act(async () => {
    el.dispatchEvent(new FocusEvent("blur", { bubbles: false }));
    el.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
  });
}

test("留空：灰字寫出預設值、不顯示單位；說明用 aria-describedby 指過去，標籤綁在欄位上", async () => {
  await act(async () => root.render(<Harness initial="" field={OVERRIDE} />));

  expect(input().value).toBe("");
  expect(input().placeholder).toBe("依角色預設（20）");
  expect(unit()).toBeNull();
  expect(document.getElementById(input().getAttribute("aria-describedby")).textContent).toBe("所有金鑰共用");
  expect(host.querySelector('label[for="t-rpm"]').textContent).toBe("每分鐘點數");
});

test("填了數字才出現單位，送出數字；清空送空字串", async () => {
  await act(async () => root.render(<Harness initial="" field={OVERRIDE} />));

  await act(async () => typeInto(input(), "60"));
  expect(changes.at(-1)).toBe(60);
  expect(unit().textContent).toBe("點/分");

  await act(async () => typeInto(input(), ""));
  expect(changes.at(-1)).toBe("");
  expect(unit()).toBeNull();
});

test("勾無限制送 0、欄位停用不顯示單位；取消勾選回到 fallback（可留空的欄位是空白）", async () => {
  await act(async () => root.render(<Harness initial={60} field={OVERRIDE} />));

  await act(async () => checkbox().click());
  expect(changes.at(-1)).toBe(0);
  expect(input().disabled).toBe(true);
  expect(input().placeholder).toBe("LimitField.unlimited");
  expect(unit()).toBeNull();

  await act(async () => checkbox().click());
  expect(changes.at(-1)).toBe("");
  expect(input().disabled).toBe(false);
});

test("把 100 刪成 00 再改成 200：中途的 00 不變無限制，欄位不被停用", async () => {
  await act(async () => root.render(<Harness initial={100} field={{ key: "rpm", label: "每分鐘點數", min: 1, max: 1000, fallback: 20 }} />));

  await act(async () => typeInto(input(), "00"));
  expect(changes).not.toContain(0);
  expect(input().value).toBe("00");
  expect(input().disabled).toBe(false);
  expect(checkbox().checked).toBe(false);

  await act(async () => typeInto(input(), "200"));
  expect(changes.at(-1)).toBe(200);
  expect(input().value).toBe("200");
  expect(input().disabled).toBe(false);
  expect(checkbox().checked).toBe(false);
});

test("打 0 離開欄位夾到 min，不送出 0 變無限制", async () => {
  await act(async () => root.render(<Harness initial={60} field={OVERRIDE} />));

  await act(async () => typeInto(input(), "0"));
  expect(changes).not.toContain(0);
  expect(input().value).toBe("0");
  expect(input().disabled).toBe(false);
  expect(checkbox().checked).toBe(false);

  await blur(input());
  expect(changes.at(-1)).toBe(1);
  expect(input().value).toBe("1");
  expect(input().disabled).toBe(false);
  expect(checkbox().checked).toBe(false);
});

test("min 較大的欄位打字途中低於 min 只留在草稿，離開欄位夾到 min", async () => {
  await act(async () => root.render(<Harness initial={16384} field={{ ...OVERRIDE, min: 256, max: 1048576, fallback: 16384 }} />));

  await act(async () => typeInto(input(), "16"));
  expect(changes).toEqual([]);
  expect(input().value).toBe("16");

  await blur(input());
  expect(changes.at(-1)).toBe(256);
  expect(input().value).toBe("256");
});

test("資源政策頁的用法：沒有單位與說明，取消勾選回填預設數字", async () => {
  await act(async () => root.render(<Harness initial={0} field={{ key: "rpm", label: "學生每分鐘點數", min: 1, max: 1000, fallback: 20 }} />));

  expect(input().hasAttribute("aria-describedby")).toBe(false);
  await act(async () => checkbox().click());
  expect(changes.at(-1)).toBe(20);
  expect(input().value).toBe("20");
  expect(unit()).toBeNull();
});
