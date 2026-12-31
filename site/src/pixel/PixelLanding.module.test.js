import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";

/* 純樣式修正沒有瀏覽器可跑，改以解析 SCSS 原文驗證斷行規則（修正前都會失敗） */
const scss = readFileSync(new URL("./PixelLanding.module.scss", import.meta.url), "utf8");

function ruleBody(text, pattern) {
  const match = text.match(new RegExp(`${pattern}\\s*\\{([^}]*)\\}`));
  expect(match, `${pattern} 規則應存在`).not.toBeNull();
  return match[1];
}

describe("證件按鈕日文可換行(L-921)", () => {
  test(".badgeInfo em 不用 keep-all，改可按詞折行並可任意處斷行", () => {
    const emStart = scss.indexOf(".badgeInfo");
    const em = ruleBody(scss.slice(emStart), "em");
    expect(em).not.toContain("word-break: keep-all");
    expect(em).toContain("word-break: auto-phrase");
    expect(em).toContain("overflow-wrap: anywhere");
  });
});

describe("邊界箭頭用 aria-disabled(L-922)", () => {
  test(".slideArrow 對 aria-disabled 與 disabled 用同一種淡出樣式", () => {
    expect(scss).toMatch(/\.slideArrow \{[\s\S]*?&:disabled,\s*&\[aria-disabled="true"\] \{[^}]*opacity: 0\.35/);
  });
});
