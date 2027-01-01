import { readFileSync } from "node:fs";
import { compileString } from "sass";
import { describe, expect, test } from "vitest";

/*
 * ResourceDetailPage.module.scss 不自帶 @use，靠 vite 的 additionalData 注入變數與 mixin；
 * 這裡補上相對路徑的 @use 再編譯，檢查編譯後實際套用的規則。
 */
const sourcePath = new URL("../ResourceDetailPage.module.scss", import.meta.url);

function compiledCss() {
  const source = readFileSync(sourcePath, "utf8");
  return compileString(
    `@use "../../../../assets/styles/variables" as *;\n@use "../../../../assets/styles/mixins" as *;\n${source}`,
    { syntax: "scss", url: sourcePath },
  ).css;
}

function ruleBody(css, selector) {
  const match = css.match(new RegExp(`\\${selector}\\s*\\{([^}]*)\\}`));
  return match?.[1] ?? "";
}

describe("防火牆備註欄", () => {
  test("備註欄換行顯示全文，不截斷；長字串也能斷開", () => {
    const css = compiledCss();

    const noteCell = ruleBody(css, ".noteCell");
    expect(noteCell).toMatch(/overflow-wrap:\s*anywhere/);
    expect(noteCell).toMatch(/white-space:\s*normal/);
    expect(noteCell).not.toMatch(/text-overflow:\s*ellipsis/);

    const noteText = ruleBody(css, ".noteText");
    expect(noteText).toMatch(/overflow-wrap:\s*anywhere/);
    expect(noteText).toMatch(/white-space:\s*normal/);

    const noteHint = ruleBody(css, ".noteHint");
    expect(noteHint).toMatch(/display:\s*flex/);
    /* 不可換行：flex 換行會依子元素最大內容寬度決定，長文字會把鎖頭推到自己一行 */
    expect(noteHint).not.toMatch(/flex-wrap:\s*wrap/);
    expect(noteHint).toMatch(/align-items:\s*flex-start/);
    expect(noteHint).toMatch(/overflow-wrap:\s*anywhere/);
    /* 鎖頭維持在第一行文字旁：圖示不可被壓縮，文字可縮到欄寬內換行 */
    expect(css).toMatch(/\.noteHint\s*>\s*span\[aria-hidden=(?:"true"|true)\]\s*\{[^}]*flex-shrink:\s*0/);
    const noteHintText = ruleBody(css, ".noteHintText");
    expect(noteHintText).toMatch(/flex:\s*1\s+1\s+auto/);
    expect(noteHintText).toMatch(/min-width:\s*0/);
    expect(noteHintText).toMatch(/overflow-wrap:\s*anywhere/);
  });

  test("收進 Port 欄的 .hintLine 與 .foldedLine 樣子不變，.detailCell 仍截斷", () => {
    const css = compiledCss();

    expect(ruleBody(css, ".hintLine")).toMatch(/display:\s*inline-flex/);
    expect(ruleBody(css, ".foldedLine")).toMatch(/display:\s*block/);
    const detailCell = ruleBody(css, ".detailCell");
    expect(detailCell).toMatch(/text-overflow:\s*ellipsis/);
    expect(detailCell).toMatch(/white-space:\s*nowrap/);
  });
});
