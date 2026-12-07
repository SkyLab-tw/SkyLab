// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 「先加入名單」：名單上有信箱還沒有帳號（學生還沒註冊）時，老師確認後先加入，機器照常建。
 * 這個元件只負責說明與按鈕；要加入哪幾個、加完怎麼收尾由頁面決定。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import UnregisteredInvite, { UnregisteredBadge } from "./UnregisteredInvite";
import i18n from "../../i18n";

// en／ja 語系檔用到才載入；這裡要檢查三語都有 key，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* i18n.t 找不到 key 時回傳 key 本身，比對 t(key) 抓不到漏翻；先確認三個語系都有 */
const tt = (key, options) => {
  for (const lng of ["zh-TW", "en", "ja"]) {
    expect(i18n.getResource(lng, "teaching", key), `${lng} teaching.json 缺少 ${key}`).toBeTypeOf("string");
  }
  return i18n.t(key, { ns: "teaching", ...options });
};

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
});

function mount(node) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => root.render(node));
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return container;
}

test("沒有還沒註冊的信箱時什麼都不顯示", () => {
  const container = mount(<UnregisteredInvite emails={[]} onInvite={() => {}} />);

  expect(container.innerHTML).toBe("");
});

test("說明有幾個信箱還沒有帳號、加入後會怎樣，按鈕交給頁面處理", () => {
  const onInvite = vi.fn();
  const container = mount(<UnregisteredInvite emails={["a@x.edu", "b@x.edu"]} onInvite={onInvite} />);

  expect(container.textContent).toContain(tt("UnregisteredInvite.title", { count: 2 }));
  expect(container.textContent).toContain(tt("UnregisteredInvite.hint"));
  const button = container.querySelector("button");
  expect(button.textContent).toBe(tt("UnregisteredInvite.action", { count: 2 }));

  act(() => button.click());

  expect(onInvite).toHaveBeenCalledTimes(1);
});

test("存檔中按鈕停用，不會重複送出", () => {
  const container = mount(<UnregisteredInvite emails={["a@x.edu"]} busy onInvite={() => {}} />);

  expect(container.querySelector("button").disabled).toBe(true);
});

test("其他訊息三個語系都有", () => {
  tt("UnregisteredInvite.addedMsg", { count: 2 });
  tt("UnregisteredInvite.invalidEmailMsg", { count: 1, list: "11056001" });
  tt("UnregisteredInvite.failed");
});

test("名單上的「尚未註冊」標記帶說明", () => {
  const container = mount(<UnregisteredBadge />);
  const badge = container.querySelector("em");

  expect(badge.textContent).toBe(tt("UnregisteredInvite.badge"));
  expect(badge.title).toBe(tt("UnregisteredInvite.badgeHint"));
});
