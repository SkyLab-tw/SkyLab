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

  test(".storageRow 的 .rowMain 仍保留 200px 最小寬度，窄版才會讓控制項換到下一行", () => {
    const css = compiledCss();
    /* .rowMain 是 flex: 1，把最小寬度改成 0 之後換行判斷會把它當成不佔寬度，
       名稱區在窄版只剩幾十 px、控制項也不換行，所以不可再有這條覆寫 */
    expect(css).not.toMatch(/\.storageRow > \.rowMain\s*\{[^}]*min-width:\s*0/);
    expect(css).toMatch(/\.rowMain\s*\{[^}]*min-width:\s*200px/);
  });

  test(".rowName 裡的徽章限高於列寬並截斷，不溢出到隔壁控制項", () => {
    const css = compiledCss();
    /* .badge 是 inline-flex，text-overflow 對裡面的直接文字不起作用；
       改成 inline-block 才截得斷並顯示「…」 */
    expect(css).toMatch(/\.rowName > \.badge\s*\{[^}]*display:\s*inline-block/);
    expect(css).toMatch(/\.rowName > \.badge\s*\{[^}]*max-width:\s*100%/);
    expect(css).toMatch(/\.rowName > \.badge\s*\{[^}]*overflow:\s*hidden/);
    expect(css).toMatch(/\.rowName > \.badge\s*\{[^}]*text-overflow:\s*ellipsis/);
  });
});
