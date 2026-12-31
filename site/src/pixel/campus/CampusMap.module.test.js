import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";

/* 純樣式修正沒有瀏覽器可跑，改以解析 SCSS 原文驗證權重（修正前都會失敗） */
const scss = readFileSync(new URL("./CampusMap.module.scss", import.meta.url), "utf8");

describe("減少動態效果時章魚不探頭(L-027)", () => {
  test("reduced-motion 規則用 .peek .peekPose 關掉動畫，權重才蓋得過原本的 .peek .peekPose", () => {
    const start = scss.indexOf("@media (prefers-reduced-motion: reduce)");
    expect(start).toBeGreaterThan(-1);
    const block = scss.slice(start);

    // 原本的動畫就寫在 .peek .peekPose（兩個 class），只寫 .peekPose（一個 class）蓋不過去
    expect(block).toContain(".peek .peekPose");
    expect(block).not.toMatch(/^\s*\.peekPose\s*\{/m);
    const peekRule = block.match(/\.peek \.peekPose\s*\{([^}]*)\}/);
    expect(peekRule).not.toBeNull();
    expect(peekRule[1]).toContain("animation: none");
  });
});
