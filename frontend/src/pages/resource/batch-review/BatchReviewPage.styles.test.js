import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

/* 編譯後檢查實際套用的規則：AI 助手並排時視窗還是 1440，內容區卻只剩約 552px，
   雙欄與資訊格欄數若依視窗寬切換，詳情欄會被擠到約 220px、資訊格每格不到 70px。
   所以兩處都要依實際內容寬（容器查詢）切換，寫錯容器名稱或門檻在畫面上不會生效。 */
function compiledCss() {
  return compile(
    fileURLToPath(new URL("./BatchReviewPage.module.scss", import.meta.url)),
  ).css;
}

function containerBlock(css, marker) {
  const start = css.indexOf(marker);
  if (start < 0) return "";
  const next = css.indexOf("@container", start + marker.length);
  return css.slice(start, next < 0 ? undefined : next);
}

describe("BatchReviewPage 內容寬版面", () => {
  test(".content 是具名容器 review-layout，.reviewGrid 兩欄只在容器查詢裡出現", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.content\s*\{[^}]*container:\s*review-layout\s*\/\s*inline-size/);

    const wide = containerBlock(css, "@container review-layout (min-width: 680px)");
    expect(wide).not.toBe("");
    expect(wide).toMatch(/\.reviewGrid\s*\{[^}]*grid-template-columns:\s*minmax\(320px/);
    /* 兩欄宣告只出現在容器查詢之後：若改回依視窗寬（@media）切換，宣告會出現在第一個 @container 之前 */
    expect(css.indexOf("minmax(320px, 0.9fr)")).toBeGreaterThan(css.indexOf("@container review-layout"));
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

  test(".detailPane 捲動定位時避開行動版頂欄", () => {
    const css = compiledCss();
    /* .detailPane 出現兩次（與 .listPane 共用的版面規則、自己的規則），
       要檢查的是帶 scroll-margin-top 的那一塊；頂欄高 56px，定位至少要留 64px */
    const blocks = [...css.matchAll(/\.detailPane\s*\{([^}]*)\}/g)].map((m) => m[1]);
    const margin = blocks
      .map((block) => /scroll-margin-top:\s*(\d+)px/.exec(block)?.[1])
      .find(Boolean);

    expect(margin).toBeDefined();
    expect(Number(margin)).toBeGreaterThanOrEqual(64);
  });

  test(".infoGrid 預設維持單欄", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.infoGrid\s*\{[^}]*grid-template-columns:\s*1fr;/);
  });
});
