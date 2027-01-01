import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";

const scss = readFileSync(new URL("./AiApiChatTab.module.scss", import.meta.url), "utf8");

function reducedMotionBlock(source) {
  const start = source.indexOf("@media (prefers-reduced-motion: reduce)");
  expect(start).toBeGreaterThanOrEqual(0);
  return source.slice(start);
}

describe("AiApiChatTab 減少動態效果", () => {
  test("停用的是畫游標的子元素 ::after，不是沒有 content 的外層虛擬元素", () => {
    const block = reducedMotionBlock(scss);
    /* 游標畫在串流內容最後一段（段落、標題、清單最後一項、引用最後一段）的 ::after，
       外層 .markdownStreaming 本身沒有設定 content，選它不會有任何效果 */
    expect(block).toContain(".markdownStreaming > :is(p, h1, h2, h3, h4, h5, h6):last-child::after");
    expect(block).toContain(".markdownStreaming > :is(ul, ol):last-child > li:last-child::after");
    expect(block).toContain(".markdownStreaming > blockquote:last-child > p:last-child::after");
    expect(block).not.toContain(".markdownStreaming::after");
    expect(block).toMatch(/animation:\s*none/);
  });

  test("減少動態時狀態圓點與思考中的點也停下來", () => {
    const block = reducedMotionBlock(scss);
    expect(block).toContain(".statusDot");
    expect(block).toContain(".thinking span");
  });
});
