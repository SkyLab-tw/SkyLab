import { fileURLToPath } from "node:url";
import { compile } from "sass";
import { describe, expect, test } from "vitest";

describe("WireGuardConfigDialog 公鑰欄位錯誤樣式", () => {
  test("格式錯誤時紅框套在 input 上，而不是沒有邊框的 .field 容器上", () => {
    const { css } = compile(
      fileURLToPath(new URL("./WireGuardConfigDialog.module.scss", import.meta.url)),
    );

    expect(css).toMatch(/\.field\.fieldInvalid input\s*\{[^}]*border-color:\s*var\(--color-danger\)/);
    expect(css).toMatch(
      /\.field\.fieldInvalid input:focus\s*\{[^}]*border-color:\s*var\(--color-danger\)[^}]*box-shadow:/,
    );
    expect(css).not.toMatch(/^\.fieldInvalid\.fieldInvalid[\s:{]/m);
  });
});
