import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

/* 編譯後檢查實際套用的規則：AI 助手並排時視窗還是 1440，內容區卻只剩約 567px，
   雙欄、清單列與資訊格若依視窗寬切換，清單欄會落在 320px 下限、名稱只剩約 35px，
   詳情欄約 231px、資訊格每格不到 70px。所以三處都要依實際內容寬（容器查詢）切換，
   寫錯容器名稱或門檻在畫面上不會生效。 */
function compiledCss() {
  return compile(
    fileURLToPath(new URL("./RequestReviewPage.module.scss", import.meta.url)),
  ).css;
}

function containerBlock(css, marker) {
  const start = css.indexOf(marker);
  if (start < 0) return "";
  const next = css.indexOf("@container", start + marker.length);
  return css.slice(start, next < 0 ? undefined : next);
}

describe("RequestReviewPage 內容寬版面", () => {
  test(".content 是具名容器 review-layout，.reviewGrid 兩欄只在容器查詢裡出現", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.content\s*\{[^}]*container:\s*review-layout\s*\/\s*inline-size/);

    const wide = containerBlock(css, "@container review-layout (min-width: 680px)");
    expect(wide).not.toBe("");
    expect(wide).toMatch(/\.reviewGrid\s*\{[^}]*grid-template-columns:\s*minmax\(320px/);
    /* 兩欄宣告只出現在容器查詢之後：若改回依視窗寬（@media）切換，宣告會出現在第一個 @container 之前 */
    expect(css.indexOf("minmax(320px, 0.9fr)")).toBeGreaterThan(css.indexOf("@container review-layout"));
  });

  test(".listPane 是具名容器 review-list，清單欄窄於 480px 時狀態與時段換到下一行", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.listPane\s*\{[^}]*container:\s*review-list\s*\/\s*inline-size/);

    const narrow = containerBlock(css, "@container review-list (max-width: 480px)");
    expect(narrow).not.toBe("");
    expect(narrow).toMatch(/\.rowButton\s*\{[^}]*flex-wrap:\s*wrap/);
    expect(narrow).toMatch(/\.rowSide\s*\{[^}]*flex-basis:\s*100%/);
  });

  test(".detailPane 是具名容器 detail，.infoGrid 兩欄只在容器查詢裡出現", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.detailPane\s*\{[^}]*container:\s*detail\s*\/\s*inline-size/);

    const wide = containerBlock(css, "@container detail (min-width: 400px)");
    expect(wide).not.toBe("");
    expect(wide).toMatch(/\.infoGrid\s*\{[^}]*grid-template-columns:\s*1fr 1fr/);
    /* 兩欄宣告只出現在容器查詢之後：若改回依視窗寬（@media）切換，宣告會出現在第一個 @container 之前 */
    expect(css.indexOf("grid-template-columns: 1fr 1fr")).toBeGreaterThan(
      css.indexOf("@container detail"),
    );
  });

  test(".infoGrid 預設維持單欄", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.infoGrid\s*\{[^}]*grid-template-columns:\s*1fr;/);
  });
});
