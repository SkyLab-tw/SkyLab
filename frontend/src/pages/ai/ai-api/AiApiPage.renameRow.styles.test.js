import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

function ruleBody(css, selector) {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const bodies = [...css.matchAll(new RegExp(`${escaped}\\s*\\{([^}]*)\\}`, "g"))].map((match) => match[1]);
  expect(bodies.length, `編譯後找不到 ${selector} 的規則`).toBeGreaterThan(0);
  return bodies.join("\n");
}

describe("AiApiPage 金鑰改名列", () => {
  test("輸入框吃剩餘寬度並可縮小，窄欄時不溢出到狀態欄", () => {
    const { css } = compile(fileURLToPath(new URL("./AiApiPage.module.scss", import.meta.url)));
    const input = ruleBody(css, ".renameInput");
    // 金鑰欄 210px 扣掉左右內距只剩 178px，固定 176px 的輸入框加兩顆鈕與間距會溢出到狀態欄。
    expect(input).not.toMatch(/(?:^|[\n;]\s*)width:\s*176px/);
    expect(input).toMatch(/flex:\s*1\s+1\s+0/);
    expect(input).toMatch(/min-width:\s*0/);
    expect(input).toMatch(/max-width:\s*176px/);
  });

  test("送出與取消鈕維持 32px，不被欄寬壓扁", () => {
    const { css } = compile(fileURLToPath(new URL("./AiApiPage.module.scss", import.meta.url)));
    const buttons = ruleBody(css, ".renameRow > button");
    expect(buttons).toMatch(/flex:\s*0\s+0\s+auto/);
  });

  test("改名列本身可縮小，卡片模式的標題軌也收得下", () => {
    const { css } = compile(fileURLToPath(new URL("./AiApiPage.module.scss", import.meta.url)));
    expect(ruleBody(css, ".renameRow")).toMatch(/min-width:\s*0/);
  });
});
