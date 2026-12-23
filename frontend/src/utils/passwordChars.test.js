import { describe, expect, it } from "vitest";
import { PYTHON_WHITESPACE_CLASS, codePointLength, hasWhitespace } from "./passwordChars";

/* Python 3 以 `[c for c in range(0x110000) if chr(c).isspace()]` 得到的完整清單 */
const PYTHON_SPACE = new Set([
  0x9, 0xa, 0xb, 0xc, 0xd, 0x1c, 0x1d, 0x1e, 0x1f, 0x20, 0x85, 0xa0, 0x1680,
  0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200a,
  0x2028, 0x2029, 0x202f, 0x205f, 0x3000,
]);

describe("passwordChars", () => {
  it("counts characters, not UTF-16 units", () => {
    expect(codePointLength("")).toBe(0);
    expect(codePointLength("abc")).toBe(3);
    expect(codePointLength("😀😀")).toBe(2);
    expect("😀😀".length).toBe(4);
    expect(codePointLength("密碼𠀀")).toBe(3);
  });

  // 逐一檢查全部 1,114,112 個字碼，不是抽樣
  it("treats exactly Python's str.isspace() characters as whitespace", () => {
    const pattern = new RegExp(`^[${PYTHON_WHITESPACE_CLASS}]$`, "u");
    const mismatches = [];
    for (let code = 0; code <= 0x10ffff; code += 1) {
      if (pattern.test(String.fromCodePoint(code)) !== PYTHON_SPACE.has(code)) mismatches.push(code);
    }
    expect(mismatches).toEqual([]);
  });

  it("finds whitespace anywhere in the text", () => {
    expect(hasWhitespace("abc")).toBe(false);
    expect(hasWhitespace("a b")).toBe(true);
    expect(hasWhitespace("ab\x1c")).toBe(true);
    expect(hasWhitespace("ab\x85")).toBe(true);
    // JS 的 \s 把 U+FEFF 當空白，Python 不當
    expect(hasWhitespace("ab\ufeff")).toBe(false);
  });
});
