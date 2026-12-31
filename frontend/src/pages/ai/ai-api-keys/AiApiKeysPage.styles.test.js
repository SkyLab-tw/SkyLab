import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

/* 編譯後的 CSS 是扁平的規則（媒體查詢只是外框），逐一取出某選擇器的所有規則內容 */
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

function mediaBlock(css, marker) {
  const start = css.indexOf(marker);
  expect(start).toBeGreaterThanOrEqual(0);
  return css.slice(start);
}

describe("AiApiKeysPage 工具列版面", () => {
  test("桌機版工具列可換行，左組可縮、搜尋框最小寬度放寬，內容區窄時不會被切掉", () => {
    const { css } = compile(fileURLToPath(new URL("./AiApiKeysPage.module.scss", import.meta.url)));

    expect(ruleBodies(css, ".controlsRow").some((body) => /flex-direction:\s*row/.test(body) && /flex-wrap:\s*wrap/.test(body))).toBe(true);
    expect(ruleBodies(css, ".segmentGroup").some((body) => /flex:\s*0 1 auto/.test(body) && /min-width:\s*0/.test(body))).toBe(true);
    expect(ruleBodies(css, ".segmentGroup").some((body) => /flex-shrink:\s*0/.test(body))).toBe(false);
    expect(ruleBodies(css, ".searchBox").some((body) => /min-width:\s*180px/.test(body))).toBe(true);
    expect(ruleBodies(css, ".searchBox").some((body) => /min-width:\s*240px/.test(body))).toBe(false);
  });

  test("576px 以下切換器與篩選鈕直排，各自佔滿一列，不互相擠壓", () => {
    const { css } = compile(fileURLToPath(new URL("./AiApiKeysPage.module.scss", import.meta.url)));
    const block = mediaBlock(css, "@media (max-width: 575.98px)");

    expect(block).toMatch(/\.segmentGroup\s*\{[^}]*flex-direction:\s*column/);
    expect(block).not.toContain(".toolbar");
    expect(block).toMatch(/\.statusTabs\s*\{[^}]*width:\s*100%/);
    expect(block).toMatch(/\.filterArea\s*\{[^}]*width:\s*100%/);
  });
});
