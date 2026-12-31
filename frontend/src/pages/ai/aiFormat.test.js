import { describe, expect, test } from "vitest";
import { formatModelDisplay, formatTokens, formatTokensAxis } from "./aiFormat";

describe("formatTokensAxis", () => {
  test("跟統計數字同一套 K／M 寫法，整數不帶 .0", () => {
    expect(formatTokensAxis(0)).toBe("0");
    expect(formatTokensAxis(999)).toBe("999");
    expect(formatTokensAxis(40000)).toBe("40K");
    expect(formatTokensAxis(1500)).toBe("1.5K");
    expect(formatTokensAxis(160000)).toBe("160K");
    expect(formatTokensAxis(2_000_000)).toBe("2M");
    expect(formatTokensAxis(2_500_000)).toBe("2.5M");
  });

  test("統計數字維持一位小數", () => {
    expect(formatTokens(487100)).toBe("487.1K");
    expect(formatTokens(40000)).toBe("40.0K");
  });
});

describe("formatModelDisplay", () => {
  test("Windows HF 快取路徑只顯示 org/name，不帶後面的目錄", () => {
    expect(
      formatModelDisplay(String.raw`C:\hf\models--Qwen--Qwen2.5-7B\snapshots\abc`),
    ).toBe("Qwen/Qwen2.5-7B");
  });
});
