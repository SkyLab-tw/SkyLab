import { readFileSync } from "node:fs";
import { compileString } from "sass";
import { describe, expect, test } from "vitest";

/*
 * CourseOperations.module.scss 不自帶 @use，靠 vite 的 additionalData 注入變數與 mixin；
 * 這裡補上相對路徑的 @use 再編譯，檢查編譯後實際套用的規則，而不是只看原始碼字串。
 */
const sourcePath = new URL("./CourseOperations.module.scss", import.meta.url);

function compiledCss() {
  const source = readFileSync(sourcePath, "utf8");
  return compileString(
    `@use "../../assets/styles/variables" as *;\n@use "../../assets/styles/mixins" as *;\n${source}`,
    { syntax: "scss", url: sourcePath },
  ).css;
}

function ruleBodies(css, selector) {
  const bodies = [];
  let index = 0;
  while (true) {
    const start = css.indexOf(`${selector} {`, index);
    if (start < 0) return bodies;
    const open = css.indexOf("{", start);
    const close = css.indexOf("}", open);
    bodies.push(css.slice(open + 1, close));
    index = close + 1;
  }
}

/* 取出所有內容含 marker 的 @media 區塊（到下一個 @media 為止） */
function mediaBlocks(css, marker) {
  const blocks = [];
  let index = 0;
  while (true) {
    const start = css.indexOf(marker, index);
    if (start < 0) return blocks;
    const next = css.indexOf("@media", start + marker.length);
    blocks.push(css.slice(start, next < 0 ? undefined : next));
    index = start + marker.length;
  }
}

describe("CourseOperations 樣式", () => {
  test("工作區外層用 overflow: clip 裁切，不建立捲動容器，勾選時的批量列才能黏住頁面捲動", () => {
    const css = compiledCss();

    const bodies = ruleBodies(css, ".workspaceContent");
    expect(bodies.length).toBeGreaterThan(0);
    expect(bodies.some((body) => /overflow:\s*clip/.test(body))).toBe(true);
    expect(bodies.some((body) => /overflow:\s*hidden/.test(body))).toBe(false);
  });

  test("剛建立好的環境用 .envChoices>button.envChoiceSuggested 提高權重，淡底才蓋得過按鈕的 transparent", () => {
    const css = compiledCss();

    const suggested = /\.envChoices\s*>\s*button\.envChoiceSuggested\s*\{[^}]*background:/;
    const selected = /\.envChoices\s*>\s*button\.envChoiceSelected\s*\{/;
    expect(css).toMatch(suggested);
    expect(css).toMatch(selected);
    // 沒有更高的 .envChoices>button 權重，淡底永遠被蓋掉
    expect(css).not.toMatch(/(^|\n)\.envChoiceSuggested\s*\{/);
    // 已選樣式寫在後面，同時建議與已選時仍以已選為準
    expect(css.search(suggested)).toBeLessThan(css.search(selected));
  });

  test("拓撲選中節點不另外畫外框，選中外圈交給自訂節點自己畫", () => {
    const css = compiledCss();

    expect(css).not.toMatch(
      /\.react-flow__node\.selected\s*\{[^}]*box-shadow:\s*0 0 0 2px/,
    );
    // 上面壓掉 xyflow 預設外框的那條規則還在
    expect(css).toMatch(/\.react-flow__node\.selected[^{]*\{[^}]*box-shadow:\s*none !important/);
  });

  test("手機版不對直欄的 .classFacts 寫格線規則，基底的直欄與分隔線照舊", () => {
    const css = compiledCss();

    expect(css).not.toMatch(/\.classFacts\s*>\s*div:nth-child\(odd\)/);
    expect(css).not.toMatch(/\.classFacts\s*>\s*div:nth-last-child/);
    expect(ruleBodies(css, ".classFacts").some((body) => /grid-template-columns/.test(body))).toBe(false);
    expect(ruleBodies(css, ".classFacts").some((body) => /display:\s*flex/.test(body))).toBe(true);
  });

  test("窄版熱力圖圖例歸零 margin-left 並靠左，不再被外層內距多縮排一層", () => {
    const css = compiledCss();

    // 768px 以下改直欄時，圖例要歸零基底的 margin-left: auto，否則會抵銷 stretch 並推向右側
    const mdBlocks = mediaBlocks(css, "@media (max-width: 767.98px)");
    const legendBlocks = mdBlocks.filter((block) => /\.heatLegend\s*\{/.test(block));
    expect(legendBlocks.length).toBeGreaterThan(0);
    expect(legendBlocks.some((block) => /\.heatLegend\s*\{[^}]*margin-left:\s*0/.test(block))).toBe(true);
    expect(legendBlocks.some((block) => /\.heatLegend\s*\{[^}]*justify-content:\s*flex-start/.test(block))).toBe(true);

    // 576px 以下不再替圖例加左右內距（外層已有），.heatAttention 是直欄子項也不用 flex-basis
    const smBlocks = mediaBlocks(css, "@media (max-width: 575.98px)");
    expect(smBlocks.length).toBeGreaterThan(0);
    const smCss = smBlocks.join("\n");
    expect(smCss).not.toMatch(/\.heatLegend\s*\{[^}]*padding-(?:left|right):\s*16px/);
    expect(smCss).not.toMatch(/\.heatAttention\s*\{[^}]*flex-basis:\s*100%/);

    // 桌機圖例仍靠右
    expect(ruleBodies(css, ".heatLegend").some((body) => /margin-left:\s*auto/.test(body))).toBe(true);
  });
});
