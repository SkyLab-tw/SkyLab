import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

/* Storage 列在多個 PVE 連線時，名稱後面會接連線名稱與共享節點數兩顆徽章；
   .rowName 不換行又被 .rowMain 的 min-width 撐住時，徽章會溢出到旁邊的
   「速度等級」選單上。名稱與徽章要在列內換行／截斷，不可溢出到控制項。 */
function compiledCss() {
  return compile(
    fileURLToPath(new URL("./settings.module.scss", import.meta.url)),
  ).css;
}

describe("Storage 列的名稱與徽章", () => {
  test(".rowName 可換行且不限定最小寬度，長名稱可任意處斷行", () => {
    const css = compiledCss();
    expect(css).toMatch(/\.rowName\s*\{[^}]*flex-wrap:\s*wrap/);
    expect(css).toMatch(/\.rowName\s*\{[^}]*min-width:\s*0/);
    expect(css).toMatch(/\.rowName\s*\{[^}]*overflow-wrap:\s*anywhere/);
  });

  test(".storageRow 內的 .rowMain 不被 200px 最小寬度撐住", () => {
    const css = compiledCss();
    expect(css).toMatch(/\.storageRow > \.rowMain\s*\{[^}]*min-width:\s*0/);
  });

  test(".rowName 裡的徽章限高於列寬並截斷，不溢出到隔壁控制項", () => {
    const css = compiledCss();
    expect(css).toMatch(/\.rowName > \.badge\s*\{[^}]*max-width:\s*100%/);
    expect(css).toMatch(/\.rowName > \.badge\s*\{[^}]*overflow:\s*hidden/);
    expect(css).toMatch(/\.rowName > \.badge\s*\{[^}]*text-overflow:\s*ellipsis/);
  });
});
