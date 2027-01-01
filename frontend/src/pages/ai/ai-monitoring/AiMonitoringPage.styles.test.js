import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

describe("AiMonitoringPage 明細筆數提示", () => {
  test("筆數提示下方留 8px 間距，不貼著表格上緣", () => {
    const { css } = compile(
      fileURLToPath(new URL("./AiMonitoringPage.module.scss", import.meta.url)),
    );
    expect(css).toMatch(/\.detailDescription\s*\{[^}]*margin-bottom:\s*8px;/);
  });
});
