import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

describe("ListboxPopover 高度上限", () => {
  test("量位置前的預設高度上限是 480px，量完由 inline style 依剩下的空間縮", () => {
    const { css } = compile(
      fileURLToPath(new URL("./ListboxPopover.module.scss", import.meta.url)),
    );

    expect(css).toMatch(/\.listbox\s*\{[^}]*max-height:\s*min\(480px,\s*(?:calc\()?100vh - 16px\)?\)/);
    expect(css).not.toMatch(/max-height:\s*min\(420px/);
  });
});
