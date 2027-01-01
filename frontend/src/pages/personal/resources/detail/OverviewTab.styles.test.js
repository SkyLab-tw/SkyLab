import { readFileSync } from "node:fs";
import { compileString } from "sass";
import { describe, expect, test } from "vitest";

/*
 * OverviewTab.module.scss 不自帶 @use，靠 vite 的 additionalData 注入變數與 mixin；
 * 這裡補上相對路徑的 @use 再編譯，檢查編譯後實際套用的規則。
 */
const sourcePath = new URL("./OverviewTab.module.scss", import.meta.url);

function compiledCss() {
  const source = readFileSync(sourcePath, "utf8");
  return compileString(
    `@use "../../../../assets/styles/variables" as *;\n@use "../../../../assets/styles/mixins" as *;\n${source}`,
    { syntax: "scss", url: sourcePath },
  ).css;
}

describe("OverviewTab 樣式", () => {
  test("身分列放不下時讓右側換行，而不是把名稱擠成 0 寬", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.identity\s*\{[^}]*flex:\s*1 1 240px/);
    expect(css).toMatch(/\.heroSide\s*\{[^}]*max-width:\s*100%/);
    expect(css).not.toMatch(/\.heroSide\s*\{[^}]*flex-shrink:\s*0/);
  });

  test("指標格的欄數看內容欄寬（容器查詢），窄於 840px 維持兩欄", () => {
    const css = compiledCss();

    expect(css).toMatch(/\.kpiGridWrap\s*\{[^}]*container-type:\s*inline-size/);
    expect(css).toMatch(/@container \(min-width: 840px\)\s*\{[^}]*\.kpiGrid\s*\{[^}]*repeat\(4/);
    /* 視窗寬度斷點不再決定四欄：開著 AI 助手時內容欄只有約 552px */
    expect(css).not.toMatch(/@media \(min-width: 992px\)\s*\{[^}]*\.kpiGrid/);
  });
});
