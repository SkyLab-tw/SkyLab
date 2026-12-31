import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";

/* 純樣式修正沒有瀏覽器可跑，改以解析 SCSS 與 JSX 原文驗證選擇器（修正前都會失敗） */
const scss = readFileSync(new URL("./Room.module.scss", import.meta.url), "utf8");
const jsx = readFileSync(new URL("./RoomScene.jsx", import.meta.url), "utf8");

describe("泡泡說明文字與身分列分開(L-028)", () => {
  test("說明段落用專屬的 .text，.bubble 不再用 p 蓋到 RoleKicker 的 .kicker", () => {
    // 說明段落給專屬 class，RoomScene 也要真的用上
    expect(jsx).toContain("<p className={styles.text}");
    expect(scss).toMatch(/\.bubble\s*\{[\s\S]*?\.text\s*\{/);
    expect(scss).toMatch(/\.stage\[data-compact\]\s*\.bubble\s*\{[\s\S]*?\.text\s*\{/);
    expect(scss).toMatch(/\.stage\[data-stack\]\s*\.bubble\s*\{[\s\S]*?> \.text\s*\{/);

    // .bubble p（class＋元素）權重高於 RoleKicker 的 .kicker（單一 class），
    // 會把 --kicker-color／--kicker-size 蓋掉；三種版型都不該再有裸 p 規則
    expect(scss).not.toMatch(/^\s*p\s*\{/m);
    expect(scss).not.toContain("> p:not(:first-child)");
  });

  test("stack 版的身分列仍由第一個 p 定位，說明文字改由 .text 定位", () => {
    expect(scss).toMatch(/\.stage\[data-stack\]\s*\.bubble\s*\{[\s\S]*?> p:first-child\s*\{[^}]*grid-area: role/);
    expect(scss).toMatch(/\.stage\[data-stack\]\s*\.bubble\s*\{[\s\S]*?> \.text\s*\{[^}]*grid-area: text/);
  });
});

describe("roomScroll 殘留已移除(L-029)", () => {
  test("RoomScene 不再用未定義的 styles.roomScroll，橫向捲動由 .roomWrap 負責", () => {
    expect(jsx).not.toContain("roomScroll");
    expect(scss).not.toContain(".roomScroll");
    expect(scss).toMatch(/\.roomWrap\s*\{[^}]*overflow-x: auto/);
  });
});
