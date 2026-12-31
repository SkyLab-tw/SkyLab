import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

/* 編譯後檢查實際套用的規則：窄版查詢裡的 class 必須是 JSX 真正使用的那一個，
   寫錯名稱的規則不會出現在畫面上，原始碼看起來卻像有處理。 */
function compiledCss() {
  return compile(
    fileURLToPath(new URL("./ClassSetupPage.module.scss", import.meta.url)),
  ).css;
}

function containerBlock(css, marker) {
  const start = css.indexOf(marker);
  if (start < 0) return "";
  const next = css.indexOf("@container", start + marker.length);
  return css.slice(start, next < 0 ? undefined : next);
}

describe("ClassSetupPage 窄版樣式", () => {
  test("卡片窄於 560px 時 .templatePause 左右內距縮成 16px，與卡片其他區塊對齊", () => {
    const css = compiledCss();

    const narrow = containerBlock(css, "@container card (max-width: 560px)");
    expect(narrow).not.toBe("");
    expect(narrow).toMatch(/\.templatePause\s*\{[^}]*padding-inline:\s*16px/);
  });

  test("窄版規則不指向 JSX 沒有使用的舊 class 名稱", () => {
    const css = compiledCss();

    expect(css).not.toContain(".templatePauseCard");
    expect(css).not.toContain(".templatePauseActions");
  });
});
