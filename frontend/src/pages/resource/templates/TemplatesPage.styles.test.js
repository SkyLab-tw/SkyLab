import { readFileSync } from "node:fs";
import { compileString } from "sass";
import { describe, expect, test } from "vitest";

/*
 * TemplatesPage.module.scss 不自帶 @use，靠 vite 的 additionalData 注入變數與 mixin；
 * 這裡補上相對路徑的 @use 再編譯，檢查編譯後實際套用的規則，而不是只看原始碼字串。
 */
const sourcePath = new URL("./TemplatesPage.module.scss", import.meta.url);

function compiledCss() {
  const source = readFileSync(sourcePath, "utf8");
  return compileString(
    `@use "../../../assets/styles/variables" as *;\n@use "../../../assets/styles/mixins" as *;\n${source}`,
    { syntax: "scss", url: sourcePath },
  ).css;
}

describe("TemplatesPage 樣式", () => {
  test("名稱欄的錯誤原因最多三行：不限行數時 1000 字會把一列撐成數十行", () => {
    const css = compiledCss();
    const rule = css.match(/\.nameError\s*\{[^}]*\}/)?.[0] ?? "";
    expect(rule).toMatch(/display:\s*-webkit-box/);
    expect(rule).toMatch(/-webkit-box-orient:\s*vertical/);
    expect(rule).toMatch(/-webkit-line-clamp:\s*3/);
    expect(rule).toMatch(/overflow:\s*hidden/);
    /* 長字串仍要在窄欄內斷行，不可溢出到隔壁欄 */
    expect(rule).toMatch(/overflow-wrap:\s*anywhere/);
  });
});
