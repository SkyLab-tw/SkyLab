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

function containerBlock(css, marker) {
  const start = css.indexOf(marker);
  if (start < 0) return "";
  const next = css.indexOf("@container", start + marker.length);
  return css.slice(start, next < 0 ? undefined : next);
}

describe("DomainPage 內容寬版面", () => {
  test(".content 是具名容器 domain-workbench，.workbench 雙欄只在容器查詢裡出現", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.content\s*\{[^}]*container:\s*domain-workbench\s*\/\s*inline-size/);

    const wide = containerBlock(css, "@container domain-workbench (min-width: 680px)");
    expect(wide).not.toBe("");
    expect(wide).toMatch(/\.workbench\s*\{[^}]*grid-template-columns:\s*280px minmax\(0, 1fr\)/);
    /* 雙欄宣告只出現在容器查詢之後：若改回依視窗寬（@media）切換，宣告會出現在第一個 @container 之前 */
    expect(css.indexOf("grid-template-columns: 280px")).toBeGreaterThan(
      css.indexOf("@container domain-workbench"),
    );
  });

  test(".list 是具名容器 domain-records，清單窄於 520px 時徽章與操作鈕換到下一行", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.list\s*\{[^}]*container:\s*domain-records\s*\/\s*inline-size/);

    const narrow = containerBlock(css, "@container domain-records (max-width: 519px)");
    expect(narrow).not.toBe("");
    expect(narrow).toMatch(/\.row\s*\{[^}]*flex-wrap:\s*wrap/);
    /* .rowMain 基礎寬佔滿第一行整寬，徽章與操作鈕才會被迫換到第二行、名稱不再被壓成 0 */
    expect(narrow).toMatch(/\.rowMain\s*\{[^}]*flex:\s*1 1 calc\(100% - 56px\)/);
    expect(narrow).toMatch(/\.rowActions\s*\{[^}]*margin-left:\s*auto/);
  });
});
