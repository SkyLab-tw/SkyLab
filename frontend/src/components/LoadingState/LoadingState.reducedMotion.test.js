import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

const scss = readFileSync(new URL("./LoadingState.module.scss", import.meta.url), "utf8");

function reducedMotionBlock(source) {
  const start = source.indexOf("@media (prefers-reduced-motion: reduce)");
  expect(start).toBeGreaterThanOrEqual(0);
  return source.slice(start);
}

describe("LoadingState 減少動態效果", () => {
  test("不把載入圖示整組隱藏，改顯示靜態替代品", () => {
    const block = reducedMotionBlock(scss);
    // 動畫方塊與台座可以藏起來，但 .loader 本身不能 display: none，
    // 否則只有 LoadingSpinner 的呼叫端（旁邊沒有文字）會整塊空白。
    expect(block).not.toMatch(/\.loader\s*\{[^}]*display:\s*none/);
    expect(block).toMatch(/\.loader::before\s*\{[^}]*content:\s*""/);
    expect(block).toMatch(/\.loader::before\s*\{[^}]*border-radius:\s*50%/);
    expect(block).toMatch(/\.loader::before\s*\{[^}]*var\(--color-primary\)/);
  });

  test("減少動態時停掉 3D 方塊與台座，並讓替代品維持可見尺寸", () => {
    const block = reducedMotionBlock(scss);
    expect(block).toContain(".loader .box");
    expect(block).toContain(".loader .ground");
    expect(block).toMatch(/display:\s*none/);
    // LoadingSpinner 依 size 寫進 inline style 的 zoom 要被蓋掉，
    // 否則替代品會被縮小到看不見。
    expect(block).toMatch(/\.loader\s*\{[^}]*zoom:\s*1 !important/);
    expect(block).toMatch(/\.loader\s*\{[^}]*margin-bottom:\s*0/);
  });

  test("SCSS 可以編譯，且編譯後 reduced-motion 區塊仍保留靜態替代品", () => {
    const { css } = compile(fileURLToPath(new URL("./LoadingState.module.scss", import.meta.url)));
    const start = css.indexOf("@media (prefers-reduced-motion: reduce)");
    expect(start).toBeGreaterThanOrEqual(0);
    const block = css.slice(start);
    expect(block).not.toMatch(/\.loader\s*\{[^}]*display:\s*none/);
    expect(block).toContain(".loader::before");
  });
});
