import { readFileSync } from "node:fs";
import { compileString } from "sass";
import { describe, expect, test } from "vitest";

/*
 * SpecificationsTab.module.scss 不自帶 @use，靠 vite 的 additionalData 注入變數與 mixin；
 * 這裡補上相對路徑的 @use 再編譯，檢查編譯後實際套用的規則。
 */
const sourcePath = new URL("./SpecificationsTab.module.scss", import.meta.url);

function compiledCss() {
  const source = readFileSync(sourcePath, "utf8");
  return compileString(
    `@use "../../../../assets/styles/variables" as *;\n@use "../../../../assets/styles/mixins" as *;\n${source}`,
    { syntax: "scss", url: sourcePath },
  ).css;
}

describe("SpecificationsTab 刻度標籤", () => {
  test("只剩一個刻度時標籤留在左緣內，不被推到拉桿左邊外面", () => {
    const css = compiledCss();

    /* 最左邊的刻度靠左對齊；只有一個刻度時它同時也是最後一個，
       若最後一格的規則還套到它，標籤會被 translateX(-100%) 推出欄位外。 */
    expect(css).toMatch(/\.ticks span:first-child\s*\{[^}]*transform:\s*translateX\(0\)/);
    expect(css).toMatch(/\.ticks span:last-child:not\(:first-child\)\s*\{[^}]*transform:\s*translateX\(-100%\)/);
    expect(css).not.toMatch(/\.ticks span:last-child\s*\{[^}]*transform:\s*translateX\(-100%\)/);
  });
});
