import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

/* 1440 寬開著 AI 助手時內容區只剩約 567px，視窗寬度判斷會把工作台維持雙欄、
   紀錄面板只剩兩百多 px，列的名稱與內容被固定部分壓成 0。所以工作台雙欄與
   列的窄版排法都要依實際容器寬（容器查詢）切換，寫錯容器名稱或門檻在畫面上不會生效。 */
function compiledCss() {
  return compile(
    fileURLToPath(new URL("./DomainPage.module.scss", import.meta.url)),
  ).css;
}

function jsxSource() {
  return readFileSync(
    fileURLToPath(new URL("./DomainPage.jsx", import.meta.url)),
    "utf8",
  );
}

function containerBlock(css, marker) {
  const start = css.indexOf(marker);
  if (start < 0) return "";
  const next = css.indexOf("@container", start + marker.length);
  return css.slice(start, next < 0 ? undefined : next);
}

/* 所有以 marker 開頭的 @container 區塊：雙欄解除上限可能在另一個同名查詢區塊裡，
   只看第一個區塊會漏掉，所以要逐塊檢查 */
function containerBlocks(css, marker) {
  const blocks = [];
  let from = 0;
  for (;;) {
    const start = css.indexOf(marker, from);
    if (start < 0) return blocks;
    const next = css.indexOf("@container", start + marker.length);
    blocks.push(css.slice(start, next < 0 ? undefined : next));
    from = next < 0 ? css.length : next;
  }
}

describe("DomainPage 內容寬版面", () => {
  test("宣告 domain-workbench 的 class 在 JSX 裡是 .workbench 的外層", () => {
    const css = compiledCss();
    const jsx = jsxSource();

    /* 從編譯後 CSS 找出宣告具名容器的 class，不寫死名稱：
       容器掛在沒人用的 class（例如 .content）上時，容器查詢永遠不成立，
       工作台就永遠是單欄，只比對 CSS 字串抓不到這種錯 */
    const declared = [
      ...new Set(
        [...css.matchAll(/\.([\w-]+)\s*\{([^{}]*)\}/g)]
          .filter(([, , body]) => /container:\s*domain-workbench\s*\/\s*inline-size/.test(body))
          .map(([, className]) => className),
      ),
    ];
    expect(declared).toHaveLength(1);
    const containerClass = declared[0];

    expect(jsx).toContain(`styles.${containerClass}`);
    expect(jsx.indexOf(`styles.${containerClass}`)).toBeLessThan(
      jsx.indexOf("styles.workbench"),
    );

    const wide = containerBlock(css, "@container domain-workbench (min-width: 680px)");
    expect(wide).not.toBe("");
    expect(wide).toMatch(/\.workbench\s*\{[^}]*grid-template-columns:\s*280px minmax\(0, 1fr\)/);
    /* 雙欄宣告只出現在容器查詢之後：若改回依視窗寬（@media）切換，宣告會出現在第一個 @container 之前 */
    expect(css.indexOf("grid-template-columns: 280px")).toBeGreaterThan(
      css.indexOf("@container domain-workbench"),
    );
  });

  test("單欄時 .zoneList 有高度上限，雙欄容器查詢裡解除", () => {
    const css = compiledCss();

    /* 單欄（.workbench 依內容高排 zone 欄）時清單最多 50 個 zone，
       沒有上限會把紀錄面板擠出鎖定高度的 .page */
    expect(css).toMatch(/\.zoneList\s*\{[^}]*max-height:\s*180px/);

    const wideBlocks = containerBlocks(css, "@container domain-workbench (min-width: 680px)");
    expect(wideBlocks.length).toBeGreaterThan(0);
    expect(wideBlocks.some((block) => /\.zoneList\s*\{[^}]*max-height:\s*none/.test(block))).toBe(true);
  });

  test(".list 是具名容器 domain-records，清單窄於 640px 時徽章與操作鈕換到下一行", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.list\s*\{[^}]*container:\s*domain-records\s*\/\s*inline-size/);

    const narrow = containerBlock(css, "@container domain-records (max-width: 639px)");
    expect(narrow).not.toBe("");
    expect(narrow).toMatch(/\.row\s*\{[^}]*flex-wrap:\s*wrap/);
    /* .rowMain 基礎寬佔滿第一行整寬，徽章與操作鈕才會被迫換到第二行、名稱不再被壓成 0 */
    expect(narrow).toMatch(/\.rowMain\s*\{[^}]*flex:\s*1 1 calc\(100% - 56px\)/);
    expect(narrow).toMatch(/\.rowActions\s*\{[^}]*margin-left:\s*auto/);
  });
});
