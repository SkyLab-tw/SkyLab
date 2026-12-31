import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";

const source = readFileSync(
  fileURLToPath(new URL("./AiJudgePanel.jsx", import.meta.url)),
  "utf8",
);

function readLocale(path) {
  return JSON.parse(
    readFileSync(fileURLToPath(new URL(path, import.meta.url)), "utf8"),
  );
}

describe("AiJudgePanel 不再宣稱支援 .doc", () => {
  test("檔案選擇器與副檔名檢查只接受 .md、.txt、.docx、.pdf", () => {
    expect(source).toContain('accept=".md,.txt,.docx,.pdf"');
    expect(source).toContain(
      "const RUBRIC_FILE_EXTENSION = /\\.(?:md|txt|docx|pdf)$/i;",
    );
    expect(source).not.toContain("accept=\".md,.txt,.doc,");
    expect(source).not.toMatch(/RUBRIC_FILE_EXTENSION = .*\|doc\|/);
  });

  test("三語說明文字不再列出 .doc", () => {
    for (const lang of ["zh-TW", "en", "ja"]) {
      const teaching = readLocale(`../../../locales/${lang}/teaching.json`);
      const common = readLocale(`../../../locales/${lang}/common.json`);
      for (const text of [
        teaching["AiJudgePanel.attachFileTitle"],
        teaching["AiJudgePanel.attachmentTypeError"],
        common["UserGuide.aiJudge.assistant.text"],
      ]) {
        expect(text).toBeTypeOf("string");
        // .docx 含 .doc 前綴，只排除獨立的 .doc
        expect(text).not.toMatch(/\.doc(?![a-zA-Z])/);
      }
    }
  });
});
