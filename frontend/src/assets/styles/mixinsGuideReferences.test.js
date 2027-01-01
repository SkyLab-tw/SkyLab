import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";

// 樣式規範已從已刪除的 docs/ 搬到 website/guides/，共用 mixin 的註解
// 必須指向現存的英文路徑與英文段落名稱，否則開發者查不到規範。
const source = readFileSync(fileURLToPath(new URL("./_mixins.scss", import.meta.url)), "utf8");
const dataToolbarSource = readFileSync(
  fileURLToPath(new URL("../../components/DataToolbar/DataToolbar.jsx", import.meta.url)),
  "utf8",
);

describe("_mixins.scss 樣式規範引用", () => {
  test("不引用已刪除的 docs/frontend-style-guide", () => {
    expect(source).not.toContain("docs/frontend-style-guide");
  });

  test("表單與表格 mixin 指向 website 規範的 Forms 與 Tables 段", () => {
    expect(source).toContain('website/guides/frontend-style-guide.md「Forms」段');
    expect(source).toContain('website/guides/frontend-style-guide.md「Tables」段');
  });

  test("DataToolbar 指向 website 規範的 List toolbar and batch actions 段", () => {
    expect(dataToolbarSource).not.toContain("docs/frontend-style-guide");
    expect(dataToolbarSource).toContain(
      'website/guides/frontend-style-guide.md「List toolbar and batch actions (DataToolbar)」',
    );
  });
});
