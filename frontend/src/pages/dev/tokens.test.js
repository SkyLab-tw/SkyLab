/**
 * parseThemeTokens 的回歸測試：宣告值寫成多行時也要收得到，
 * 而且 body 區塊裡不是 --shadow 開頭的 token 不能歸進 Shadows。
 */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";
import { parseThemeTokens } from "./tokens";

function findGroup(groups, title) {
  return groups.find((group) => group.title === title);
}

function tokenNames(group) {
  return group ? group.tokens.map((token) => token.name) : [];
}

describe("parseThemeTokens", () => {
  test("多行宣告累積到分號才輸出，並合併成單行值", () => {
    const groups = parseThemeTokens(`
:root {
  /* ----- Colors ----- */
  --color-a: #ffffff;
}
body {
  --shadow-glass:
    0 4px 16px rgba(0, 0, 0, 0.1),
    inset 0 1px 0 rgba(255, 255, 255, 0.7);
  --shadow-sm: 0 1px 3px rgba(0, 0, 0, 0.1);
}
`);

    const shadows = findGroup(groups, "Shadows");
    expect(tokenNames(shadows)).toEqual(["--shadow-glass", "--shadow-sm"]);
    expect(shadows.tokens[0].value).toBe(
      "0 4px 16px rgba(0, 0, 0, 0.1), inset 0 1px 0 rgba(255, 255, 255, 0.7)",
    );
  });

  test("body 區塊的非陰影 token 另外分組，不歸進 Shadows", () => {
    const groups = parseThemeTokens(`
:root {
  /* ----- Colors ----- */
  --color-a: #ffffff;
}
body {
  --color-track: red;
  --color-overlay: rgba(0, 0, 0, 0.25);
  --shadow-color: #435a95;
}
`);

    expect(tokenNames(findGroup(groups, "Shadows"))).toEqual(["--shadow-color"]);
    expect(tokenNames(findGroup(groups, "Body"))).toEqual([
      "--color-track",
      "--color-overlay",
    ]);
  });

  test(":root 區塊的多行宣告仍歸在該區塊的標頭分組裡", () => {
    const groups = parseThemeTokens(`
:root {
  /* ----- Colors ----- */
  --color-a:
    rgba(0, 0, 0, 0.1),
    rgba(255, 255, 255, 0.7);
}
body {
  --shadow-sm: 0 1px 3px rgba(0, 0, 0, 0.1);
}
`);

    const colors = findGroup(groups, "Colors");
    expect(tokenNames(colors)).toEqual(["--color-a"]);
    expect(colors.tokens[0].value).toBe("rgba(0, 0, 0, 0.1), rgba(255, 255, 255, 0.7)");
  });

  test("實際的 _themes.scss：--shadow-glass 在 Shadows，軌道與遮罩不在", () => {
    /* Vitest 裡 ?raw 匯入 SCSS 會回空字串，實際檔案改用檔案讀取載入 */
    const source = readFileSync(
      fileURLToPath(new URL("../../assets/styles/_themes.scss", import.meta.url)),
      "utf8",
    );
    const groups = parseThemeTokens(source);

    const shadows = findGroup(groups, "Shadows");
    expect(shadows.tokens.some((token) => token.name === "--shadow-glass")).toBe(true);
    expect(tokenNames(shadows)).not.toContain("--color-track");
    expect(tokenNames(shadows)).not.toContain("--color-overlay");
    expect(tokenNames(findGroup(groups, "Body"))).toEqual([
      "--color-track",
      "--color-overlay",
    ]);
  });
});
