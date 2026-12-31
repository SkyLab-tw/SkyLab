import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";

/* 純樣式修正沒有瀏覽器可跑，改以解析 SCSS 原文驗證（修正前都會失敗） */
const scss = readFileSync(new URL("./Games.module.scss", import.meta.url), "utf8");

describe("減少動態效果(L-918)", () => {
  test("reduced-motion 規則關掉 restarting 座位子元素與被擋申請卡的動畫，進度格補靜態填滿樣式", () => {
    const start = scss.indexOf("@media (prefers-reduced-motion: reduce)");
    expect(start).toBeGreaterThan(-1);
    const block = scss.slice(start);

    // restarting 的閃爍掛在 .seat[data-state="restarting"] i，只列 .seat 蓋不到
    expect(block).toContain(".seat i");
    expect(block).toContain(".blockedCard");
    const progressRule = block.match(/\.progress i\s*\{([^}]*)\}/);
    expect(progressRule).not.toBeNull();
    expect(progressRule[1]).toContain("background: var(--px-primary)");
  });
});
