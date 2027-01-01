import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

describe("ResourcesPage 名稱按鈕樣式", () => {
  test("名稱按鈕靠左對齊且 hover 換主色，而不是被直欄 flex 撐滿置中", () => {
    const { css } = compile(
      fileURLToPath(new URL("./ResourcesPage.module.scss", import.meta.url)),
    );

    expect(css).toMatch(/\.nameCell \.nameLink\s*\{[^}]*text-align:\s*left/);
    expect(css).toMatch(/\.nameCell \.nameLink\s*\{[^}]*align-self:\s*flex-start/);
    expect(css).toMatch(/\.nameCell \.nameLink\s*\{[^}]*max-width:\s*100%/);
    expect(css).toMatch(/\.nameCell \.nameLink:hover\s*\{[^}]*color:\s*var\(--color-primary\)/);
  });

  test("收起來源欄時名稱在橫排裡跟來源徽章垂直置中，而不是貼上緣", () => {
    const { css } = compile(
      fileURLToPath(new URL("./ResourcesPage.module.scss", import.meta.url)),
    );

    expect(css).toMatch(/\.nameLine > \.nameLink\s*\{[^}]*align-self:\s*center/);
    /* 優先度相同時要靠較晚的規則蓋過 .nameCell .nameLink 的貼上緣 */
    expect(css.indexOf(".nameLine > .nameLink")).toBeGreaterThan(css.indexOf(".nameCell .nameLink"));
  });
});
