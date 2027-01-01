import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";

/* 純樣式修正沒有瀏覽器可跑，改以解析 SCSS 原文驗證斷行規則（修正前都會失敗） */
const scss = readFileSync(new URL("./PixelLanding.module.scss", import.meta.url), "utf8");

function ruleBody(text, pattern) {
  const match = text.match(new RegExp(`${pattern}\\s*\\{([^}]*)\\}`));
  expect(match, `${pattern} 規則應存在`).not.toBeNull();
  return match[1];
}

describe("證件按鈕日文可換行", () => {
  test(".badgeInfo em 不用 keep-all，改可按詞折行並可任意處斷行", () => {
    const emStart = scss.indexOf(".badgeInfo");
    const em = ruleBody(scss.slice(emStart), "em");
    expect(em).not.toContain("word-break: keep-all");
    expect(em).toContain("word-break: auto-phrase");
    expect(em).toContain("overflow-wrap: anywhere");
  });
});

describe("邊界箭頭用 aria-disabled", () => {
  test(".slideArrow 對 aria-disabled 與 disabled 用同一種淡出樣式", () => {
    expect(scss).toMatch(/\.slideArrow \{[\s\S]*?&:disabled,\s*&\[aria-disabled="true"\] \{[^}]*opacity: 0\.35/);
  });

  test(".slideArrow 停用時滑過與按下維持靜止樣式", () => {
    const start = scss.indexOf(".slideArrow");
    const block = scss.slice(start, scss.indexOf(".slidePrev"));
    const disabled = block.slice(block.indexOf('&[aria-disabled="true"]'));
    expect(disabled).toContain("&:hover");
    expect(disabled).toContain("&:active");
    expect(disabled).toContain("background: var(--color-surface)");
    expect(disabled).toContain("transform: none");
    // 滑過／按下的靜止樣式不能重設 box-shadow，否則會蓋掉鍵盤聚焦的焦點框
    const hoverStart = disabled.indexOf("&:hover");
    const hoverBody = disabled.slice(hoverStart, disabled.indexOf("}", hoverStart));
    expect(hoverBody).not.toContain("box-shadow");
    // 按下的 box-shadow 只能套在非鍵盤聚焦時，鍵盤聚焦時另外保留焦點框
    const activeStart = disabled.indexOf("&:active:not(:focus-visible)");
    expect(activeStart).toBeGreaterThan(-1);
    const activeBody = disabled.slice(activeStart, disabled.indexOf("}", activeStart));
    expect(activeBody).toContain("box-shadow");
    const focusStart = disabled.indexOf("&:active:focus-visible");
    expect(focusStart).toBeGreaterThan(-1);
    const focusBody = disabled.slice(focusStart, disabled.indexOf("}", focusStart));
    expect(focusBody).toContain("inset 0 0 0 3px var(--px-focus, #f7c442)");
  });
});
