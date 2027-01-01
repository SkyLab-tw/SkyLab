import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

/* 名稱與次要文字改成上下兩行後，次要文字不再佔右邊 40%：
   兩行各自單行截斷，名稱才不會被擠到看不到 VMID；圖示靠 .item 的
   align-items: center 維持置中 */
function compiledCss() {
  return compile(
    fileURLToPath(new URL("./BatchReviewDialog.module.scss", import.meta.url)),
  ).css;
}

function ruleBlock(css, selector) {
  const start = css.indexOf(`${selector} {`);
  if (start < 0) return "";
  return css.slice(start, css.indexOf("}", start));
}

describe("BatchReviewDialog 項目列", () => {
  test("名稱與次要文字上下兩行，兩行各自單行截斷", () => {
    const css = compiledCss();

    const texts = ruleBlock(css, ".itemTexts");
    expect(texts).toMatch(/flex-direction:\s*column/);
    expect(texts).toMatch(/flex:\s*1/);
    expect(texts).toMatch(/min-width:\s*0/);

    for (const selector of [".itemName", ".itemSub"]) {
      const block = ruleBlock(css, selector);
      expect(block).toContain("overflow: hidden");
      expect(block).toContain("text-overflow: ellipsis");
      expect(block).toContain("white-space: nowrap");
    }
  });

  test("次要文字不再限寬 40%，圖示維持置中", () => {
    const css = compiledCss();

    expect(css).not.toContain("max-width: 40%");
    /* 圖示與文字區塊在同一列置中：.item 的規則（可能與 .more 合併）裡有 align-items: center */
    expect(css).toMatch(/\.item[^{]*\{[^}]*align-items:\s*center/);
  });
});
