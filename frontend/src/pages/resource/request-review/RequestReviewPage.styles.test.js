import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

/* 編譯後檢查實際套用的規則：AI 助手並排時視窗還是 1440，內容區卻只剩約 567px，
   雙欄、清單列與資訊格若依視窗寬切換，清單欄會落在 320px 下限、名稱只剩約 35px，
   詳情欄約 231px、資訊格每格不到 70px。所以三處都要依實際內容寬（容器查詢）切換，
   寫錯容器名稱或門檻在畫面上不會生效。窄版（上下排列）若把高度平分，視窗 780px 時
   詳情捲動區只剩約 100px、審核列有「不能核准」原因時直接被裁掉，所以窄版要整個
   內容區捲動、兩欄各自內部捲動只在寬版容器查詢裡。 */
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

/* 找某個容器查詢區塊裡的那一條規則：編譯結果裡規則緊接在 @container 開頭之後
   （中間只有縮排），避免誤抓前一個容器關閉後出現的同名基礎規則 */
function findContainerRule(css, marker, selector) {
  let start = css.indexOf(marker);
  while (start >= 0) {
    const after = start + marker.length;
    const selStart = css.indexOf(selector, after);
    if (selStart >= 0 && /^\s*\{\s*$/.test(css.slice(after, selStart))) {
      const end = css.indexOf("}", selStart);
      return css.slice(selStart, end);
    }
    start = css.indexOf(marker, after);
  }
  return "";
}

describe("RequestReviewPage 內容寬版面", () => {
  test(".content 是具名容器 review-layout，.reviewGrid 兩欄只在容器查詢裡出現", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.content\s*\{[^}]*container:\s*review-layout\s*\/\s*inline-size/);

    const wide = containerBlock(css, "@container review-layout (min-width: 680px)");
    expect(wide).not.toBe("");
    expect(wide).toMatch(/\.reviewGrid\s*\{[^}]*grid-template-columns:\s*minmax\(320px/);
    expect(wide).toMatch(/\.reviewGrid\s*\{[^}]*grid-template-rows:\s*minmax\(0,\s*1fr\)\s*;/);
    expect(wide).toMatch(/\.reviewGrid\s*\{[^}]*flex:\s*1/);
    expect(wide).toMatch(/\.reviewGrid\s*\{[^}]*min-height:\s*0/);
    /* 兩欄宣告只出現在容器查詢之後：若改回依視窗寬（@media）切換，宣告會出現在第一個 @container 之前 */
    expect(css.indexOf("minmax(320px, 0.9fr)")).toBeGreaterThan(css.indexOf("@container review-layout"));
  });

  test("窄版不平分高度：.content 在 lg 自己捲動，.reviewGrid 預設自然高度", () => {
    const css = compiledCss();

    expect(css).not.toMatch(/minmax\(0,\s*1fr\)\s+minmax\(0,\s*1fr\)/);
    expect(css).toMatch(
      /@media \(min-width: 992px\) \{\s*\.content\s*\{[^}]*overflow-y:\s*auto/,
    );
    expect(css).toMatch(/\.reviewGrid\s*\{[^}]*grid-template-rows:\s*auto[^}]*flex:\s*none/);
  });

  test("兩欄的容器查詢包在 respond-to(lg) 裡：視窗未達 992px 時維持單欄", () => {
    const css = compiledCss();
    const marker = "@container review-layout (min-width: 680px)";

    expect(css.indexOf(marker)).toBeGreaterThanOrEqual(0);
    let start = css.indexOf(marker);
    while (start >= 0) {
      /* 最近一個 @media 必須是 992px，且它到 @container 之間沒有以欄位 0
         開頭的 } 把 @media 關掉（巢狀規則的 } 是縮排的，頂層 @container 前則有） */
      const between = css.slice(css.lastIndexOf("@media", start), start);
      expect(between).toMatch(/^@media \(min-width: 992px\) \{/);
      expect(between).not.toMatch(/\n\}\s*$/);
      start = css.indexOf(marker, start + marker.length);
    }
  });

  test("兩欄時清單與詳情各自內部捲動，窄版清單給上限", () => {
    const css = compiledCss();

    expect(css).toMatch(
      /@media \(min-width: 992px\) \{\s*\.list\s*\{[^}]*max-height:\s*320px[^}]*overflow-y:\s*auto/,
    );
    const wideList = findContainerRule(css, "@container review-layout (min-width: 680px)", ".list {");
    expect(wideList).not.toBe("");
    expect(wideList).toMatch(/flex:\s*1/);
    expect(wideList).toMatch(/min-height:\s*0/);
    expect(wideList).toMatch(/max-height:\s*none/);

    const wideDetail = findContainerRule(css, "@container review-layout (min-width: 680px)", ".detailScroll");
    expect(wideDetail).not.toBe("");
    expect(wideDetail).toMatch(/flex:\s*1/);
    expect(wideDetail).toMatch(/min-height:\s*0/);
    expect(wideDetail).toMatch(/overflow-y:\s*auto/);
    /* 預設的 .detailScroll 規則不內部捲動：上下排列時整段由 .content 捲動 */
    const baseDetail = css.slice(css.indexOf(".detailScroll"), css.indexOf("}", css.indexOf(".detailScroll")));
    expect(baseDetail).not.toMatch(/overflow-y/);
  });

  test(".listPane 是具名容器 review-list，清單欄窄於 380px 時狀態與時段換到下一行且橫排", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.listPane\s*\{[^}]*container:\s*review-list\s*\/\s*inline-size/);
    expect(css).not.toContain("@container review-list (max-width: 480px)");

    const narrow = containerBlock(css, "@container review-list (max-width: 380px)");
    expect(narrow).not.toBe("");
    expect(narrow).toMatch(/\.rowButton\s*\{[^}]*flex-wrap:\s*wrap/);
    expect(narrow).toMatch(/\.rowSide\s*\{[^}]*flex-basis:\s*100%/);
    expect(narrow).toMatch(/\.rowSide\s*\{[^}]*flex-direction:\s*row/);
    expect(narrow).toMatch(/\.rowSide\s*\{[^}]*justify-content:\s*space-between/);
    expect(narrow).toMatch(/\.rowSide\s*\{[^}]*align-items:\s*center/);
    expect(narrow).toMatch(/\.rowSide\s*\{[^}]*flex-wrap:\s*wrap/);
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

  test("申請人信箱另起一行：.rowEmail 與 .rowMeta 同字級、顏色與單行截斷", () => {
    const css = compiledCss();
    const emailBlock = css.slice(css.indexOf(".rowEmail"), css.indexOf("}", css.indexOf(".rowEmail")));

    expect(emailBlock).toMatch(/font-size:\s*\$font-size-12|font-size:\s*12px/);
    expect(emailBlock).toContain("color: var(--color-text-muted)");
    expect(emailBlock).toContain("overflow: hidden");
    expect(emailBlock).toContain("text-overflow: ellipsis");
    expect(emailBlock).toContain("white-space: nowrap");
  });
});
