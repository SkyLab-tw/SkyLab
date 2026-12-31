// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { useOctoMood, useOctoScene } from "./octoMood";
import PageShell from "./PageShell";
import zhTW from "../../locales/zh-TW/login.json";
import en from "../../locales/en/login.json";
import ja from "../../locales/ja/login.json";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../components/OctoPet/OctoPet", () => ({
  default: ({ activity }) => <i data-testid="octo" data-activity={activity} />,
}));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;
let host;
let root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

const bubble = () => host.querySelector('p[aria-hidden="true"]').textContent;
const octo = () => host.querySelector('[data-testid="octo"]').dataset.activity;

function Probe({ scene }) {
  const { setMood } = useOctoMood();
  useOctoScene(scene);
  return (
    <button type="button" data-testid="fail" onClick={() => setMood("error")}>
      body
    </button>
  );
}

test("內容放在卡片裡，章魚照 scene 打招呼", async () => {
  await act(async () => root.render(<PageShell scene="enroll">body</PageShell>));
  expect(host.querySelector("main").textContent).toBe("body");
  expect(bubble()).toBe("PixelLogin.say.enroll");
  expect(octo()).toBe("idle");
});

test("wide 只多加一個版面修飾類", async () => {
  await act(async () => root.render(<PageShell>body</PageShell>));
  const narrow = host.querySelector("main").parentElement.className;
  await act(async () => root.render(<PageShell wide>body</PageShell>));
  const wide = host.querySelector("main").parentElement.className;
  expect(wide.startsWith(narrow)).toBe(true);
  expect(wide.split(" ")).toHaveLength(narrow.split(" ").length + 1);
});

test("裡面的畫面回報心情與換畫面：出錯換台詞，換畫面後心情歸零", async () => {
  await act(async () => root.render(<PageShell><Probe scene="forgot" /></PageShell>));
  expect(bubble()).toBe("PixelLogin.say.forgot");

  await act(async () => host.querySelector('[data-testid="fail"]').click());
  expect(bubble()).toBe("PixelLogin.say.error");
  expect(octo()).toBe("error");

  await act(async () => root.render(<PageShell><Probe scene="reset" /></PageShell>));
  expect(bubble()).toBe("PixelLogin.say.reset");
  expect(octo()).toBe("idle");
});

test("驗證頁的待機台詞不帶進行中的語氣", () => {
  /* 驗證失敗 2800ms 後心情回到待機，泡泡改取 say.verify：
     若寫成「馬上就好」這類進行中語氣，使用者會誤以為系統還在重試（卡片上已經顯示失敗） */
  for (const locale of [zhTW, en, ja]) {
    const line = locale["PixelLogin.say.verify"];
    expect(typeof line).toBe("string");
    expect(line.length).toBeGreaterThan(0);
    expect(line).not.toMatch(/馬上就好|one sec|すぐ/i);
  }
});

test("登入前服務檢查的 AI 提示用介面上的 AI Check 名稱", () => {
  /* 班級工作頁與回收桶裡這個功能都叫 AI Check／AI チェック，
     登入前提示不能寫成 AI grading／AI 採点，否則使用者找不到對應功能 */
  expect(en["LoginPreflight.hints.ai"]).toBe("AI assistant and AI Check");
  expect(ja["LoginPreflight.hints.ai"]).toBe("AI アシスタントと AI チェック");
  expect(en["LoginPreflight.hints.ai"]).not.toContain("grading");
  expect(ja["LoginPreflight.hints.ai"]).not.toContain("採点");
  expect(zhTW["LoginPreflight.hints.ai"]).toContain("AI 導師檢查");
});

test("成功的章魚台詞不只適合登入，寄信與待審核時也不能說已登入", () => {
  /* done 心情不自動退場，忘記密碼、註冊待審核等畫面停留時
     泡泡會一直顯示這句，英文不能寫成只適用登入成功的 You're in! */
  expect(en["PixelLogin.say.done"]).toBe("All done!");
  expect(en["PixelLogin.say.done"]).not.toContain("You're in");
  for (const locale of [zhTW, en, ja]) {
    expect(typeof locale["PixelLogin.say.done"]).toBe("string");
    expect(locale["PixelLogin.say.done"].length).toBeGreaterThan(0);
  }
});

test("戳章魚：借用成功的動作，輪流說三句話", async () => {
  await act(async () => root.render(<PageShell>body</PageShell>));
  const button = host.querySelector('button[aria-label="PixelLogin.octoLabel"]');
  const lines = [];
  for (let i = 0; i < 4; i += 1) {
    await act(async () => button.click());
    lines.push(bubble());
  }
  expect(octo()).toBe("done");
  expect(lines).toEqual(["PixelLogin.poke.0", "PixelLogin.poke.1", "PixelLogin.poke.2", "PixelLogin.poke.0"]);
});
