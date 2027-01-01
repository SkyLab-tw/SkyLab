import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

function rulesBySelector(css) {
  const rules = new Map();
  for (const match of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const selectors = match[1].split(",").map((selector) => selector.trim());
    for (const selector of selectors) {
      const bodies = rules.get(selector) ?? [];
      bodies.push(match[2]);
      rules.set(selector, bodies);
    }
  }
  return rules;
}

describe("TeacherReplyNote 長字串換行", () => {
  test("完整版與摘要版編譯後都有 overflow-wrap: anywhere，不可斷行的長網址或檔案 ID 不會穿出提示框", () => {
    const { css } = compile(
      fileURLToPath(new URL("./TeacherReplyNote.module.scss", import.meta.url)),
    );
    const rules = rulesBySelector(css);
    for (const selector of [".text", ".textClamped"]) {
      const bodies = rules.get(selector) ?? [];
      expect(bodies.length).toBeGreaterThan(0);
      expect(
        bodies.some((body) => /overflow-wrap:\s*anywhere/.test(body)),
      ).toBe(true);
    }
  });
});
