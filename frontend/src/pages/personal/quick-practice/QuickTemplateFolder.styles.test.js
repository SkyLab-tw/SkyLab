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
  test("名稱最多兩行且不被 flex 壓縮，避免長名稱把說明切成半截", () => {
    expect(ruleBody("name")).toMatch(/-webkit-line-clamp:\s*2/);
    expect(ruleBody("name")).toMatch(/flex-shrink:\s*0/);
    expect(ruleBody("name")).toMatch(/overflow:\s*hidden/);
  });

  test("說明吃名稱與規格列之間剩下的高度，剩餘高度夠兩行時才放兩行", () => {
    /* 外層吃剩餘高度並作為高度容器，說明本身只負責截斷，間距由外層算進去 */
    expect(ruleBody("descriptionBox")).toMatch(/flex:\s*1 1 0/);
    expect(ruleBody("descriptionBox")).toMatch(/min-height:\s*0/);
    expect(ruleBody("descriptionBox")).toMatch(/container-type:\s*size/);
    expect(ruleBody("descriptionBox")).toMatch(/margin-top:\s*2px/);
    expect(ruleBody("description")).toMatch(/-webkit-line-clamp:\s*1/);
    expect(ruleBody("description")).toMatch(/overflow:\s*hidden/);
    expect(ruleBody("description")).not.toMatch(/margin-top/);
    expect(ruleBody("description")).not.toMatch(/flex-shrink/);
    /* 說明字級 12px、行高 1.5，一行 18px、兩行 36px；名稱兩行時剩約 21px
       只留一行，名稱一行時剩約 45px 才放第二行 */
    expect(ruleBody("description")).toMatch(/font-size:\s*\$font-size-12/);
    expect(ruleBody("description")).toMatch(/line-height:\s*1\.5/);
    expect(scss).toMatch(/@container\s*\(min-height:\s*36px\)\s*\{\s*\.description\s*\{[^}]*-webkit-line-clamp:\s*2/);
  });

  test("規格列不被壓縮，超出前蓋的內容截在前蓋內", () => {
    expect(ruleBody("meta")).toMatch(/flex-shrink:\s*0/);
    expect(ruleBody("meta")).toMatch(/margin-top:\s*auto/);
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
