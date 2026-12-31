import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";

const scss = readFileSync(new URL("./QuickTemplateFolder.module.scss", import.meta.url), "utf8");

/* 前蓋是固定高度的 flex 直欄，取頂層規則的內容檢查截斷與收縮設定 */
function ruleBody(selector) {
  const match = scss.match(new RegExp(`\\.${selector}\\s*\\{([^}]*)\\}`));
  expect(match, `找不到 .${selector} 規則`).toBeTruthy();
  return match[1];
}

describe("QuickTemplateFolder 前蓋內容", () => {
  test("名稱與說明都有限行數且不被 flex 壓縮，避免長名稱把說明切成半截", () => {
    expect(ruleBody("name")).toMatch(/-webkit-line-clamp:\s*2/);
    expect(ruleBody("name")).toMatch(/flex-shrink:\s*0/);
    expect(ruleBody("name")).toMatch(/overflow:\s*hidden/);
    /* 名稱兩行已佔去大半前蓋，說明只留一行才放得下，否則會被壓到一行以下 */
    expect(ruleBody("description")).toMatch(/-webkit-line-clamp:\s*1/);
    expect(ruleBody("description")).toMatch(/flex-shrink:\s*0/);
  });

  test("規格列不被壓縮，超出前蓋的內容截在前蓋內", () => {
    expect(ruleBody("meta")).toMatch(/flex-shrink:\s*0/);
    expect(ruleBody("label")).toMatch(/overflow:\s*hidden/);
  });

  test("規格列只留一行，太長時最後一項以省略號截斷而不是換行溢出", () => {
    expect(ruleBody("meta")).toMatch(/flex-wrap:\s*nowrap/);
    expect(ruleBody("meta")).toMatch(/overflow:\s*hidden/);
    expect(ruleBody("meta")).toMatch(/gap:\s*4px\s+8px/);
    expect(scss).toMatch(/> span:last-child\s*\{[^}]*flex:\s*0 1 auto/);
    expect(scss).toMatch(/> span:last-child\s*\{[^}]*overflow:\s*hidden/);
    expect(scss).toMatch(/\.metaText\s*\{[^}]*text-overflow:\s*ellipsis/);
  });
});
