import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  PASSWORD_MAX_LENGTH,
  PASSWORD_MIN_LENGTH,
  PASSWORD_RULES,
  isPasswordStrong,
  passwordIssues,
} from "./passwordPolicy";

/*
 * 後端 `backend/app/services/user/password_policy.py` 的規則，照它寫的字面意思：
 * - 長度是 Python 的 len()，數的是 Unicode 字碼（code point），不是 UTF-16 單元
 * - 大寫／小寫／數字只認 ASCII
 * - 「英數與空白以外的字元都算特殊符號」，空白是 Python 的 str.isspace()
 * PYTHON_SPACE 是以 Python 3.13 跑 `[c for c in range(0x110000) if chr(c).isspace()]` 得到的完整清單。
 */
const PYTHON_SPACE = new Set([
  0x9, 0xa, 0xb, 0xc, 0xd, 0x1c, 0x1d, 0x1e, 0x1f, 0x20, 0x85, 0xa0, 0x1680,
  0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200a,
  0x2028, 0x2029, 0x202f, 0x205f, 0x3000,
].map((code) => String.fromCodePoint(code)));

const ASCII_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ";
const ASCII_LOWER = "abcdefghijklmnopqrstuvwxyz";
const ASCII_DIGIT = "0123456789";

function backendIssues(password) {
  const chars = [...password];
  const issues = [];
  if (!(chars.length >= PASSWORD_MIN_LENGTH && chars.length <= PASSWORD_MAX_LENGTH)) issues.push("length");
  if (!chars.some((ch) => ASCII_UPPER.includes(ch))) issues.push("uppercase");
  if (!chars.some((ch) => ASCII_LOWER.includes(ch))) issues.push("lowercase");
  if (!chars.some((ch) => ASCII_DIGIT.includes(ch))) issues.push("digit");
  if (!chars.some((ch) => !(ASCII_UPPER + ASCII_LOWER + ASCII_DIGIT).includes(ch) && !PYTHON_SPACE.has(ch))) {
    issues.push("symbol");
  }
  return issues;
}

/* JS 的 \s 與 Python 的 isspace() 分歧的字元：前四個加 NEL 只有 Python 當空白，U+FEFF 只有 JS 當空白 */
const SPACE_DISAGREEMENTS = ["\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\ufeff"];

/* BMP 內、不含分歧空白字元的任意字元，再混進一定會用到的 ASCII 與常見符號 */
const agreedChar = fc.oneof(
  fc.constantFrom(..."Aa0!# \t，雲"),
  fc.string({ unit: "binary", minLength: 1, maxLength: 1 })
    .filter((ch) => ch.length === 1 && !(ch >= "\ud800" && ch <= "\udfff") && !SPACE_DISAGREEMENTS.includes(ch)),
);
const agreedPassword = fc.array(agreedChar, { maxLength: 140 }).map((chars) => chars.join(""));

describe("passwordIssues properties", () => {
  it("agrees with the backend rule on any BMP text without the disputed whitespace characters", async () => {
    await fc.assert(
      fc.property(agreedPassword, (password) => {
        expect(passwordIssues(password)).toEqual(backendIssues(password));
      }),
      { numRuns: 300 },
    );
  });

  // 後端用 len() 數字碼；前端的 String.length 數 UTF-16 單元，表情符號等 BMP 以外的字算兩個
  // 修正前的反例："Aa1!😀😀"：前端說長度夠（8 個單元），後端 len() 是 6，送出後被 400 擋下
  it("counts the length in code points like the backend", async () => {
    await fc.assert(
      fc.property(
        fc.array(fc.oneof(fc.constantFrom(..."Aa1!"), fc.constantFrom("😀", "𝐀", "𠀀")), { maxLength: 140 }).map((chars) => chars.join("")),
        (password) => {
          expect(passwordIssues(password).includes("length")).toBe(backendIssues(password).includes("length"));
        },
      ),
      { examples: [["Aa1!😀😀"]] },
    );
  });

  // 後端的空白是 str.isspace()：U+001C–U+001F、U+0085 是空白（不算符號），U+FEFF 不是空白（算符號）；JS 的 \s 剛好相反
  // 修正前的反例："Abcdefg1\x1c"：前端算有符號、通過，後端認為沒有符號
  it("treats exactly the backend's whitespace as not being a symbol", async () => {
    await fc.assert(
      fc.property(fc.constantFrom(...SPACE_DISAGREEMENTS), (space) => {
        const password = `Abcdefg1${space}`;
        expect(passwordIssues(password)).toEqual(backendIssues(password));
      }),
      { examples: [["\x1c"]] },
    );
  });

  it("reports issues in the fixed rule order and passes exactly when there are none", async () => {
    const order = PASSWORD_RULES.map((rule) => rule.key);
    await fc.assert(
      fc.property(fc.oneof(fc.string({ unit: "binary", maxLength: 140 }), fc.constant(null), fc.constant(undefined)), (password) => {
        const issues = passwordIssues(password);
        expect(issues).toEqual(order.filter((key) => issues.includes(key)));
        expect(isPasswordStrong(password)).toBe(issues.length === 0);
      }),
    );
  });

  it("never loses a character class by adding characters (only the length rule can start failing)", async () => {
    await fc.assert(
      fc.property(fc.string({ unit: "binary", maxLength: 60 }), fc.string({ unit: "binary", maxLength: 60 }), (password, extra) => {
        const after = passwordIssues(password + extra).filter((key) => key !== "length");
        const before = passwordIssues(password).filter((key) => key !== "length");
        for (const key of after) expect(before).toContain(key);
      }),
    );
  });

  it("accepts any password built from one of each class padded to a valid length", async () => {
    await fc.assert(
      fc.property(
        fc.constantFrom(...ASCII_UPPER), fc.constantFrom(...ASCII_LOWER), fc.constantFrom(...ASCII_DIGIT),
        fc.constantFrom(..."!@#$%^&*()-_=+[]{};:'\",.<>/?`~|\\，。！"),
        fc.string({ maxLength: PASSWORD_MAX_LENGTH - 4 }),
        (upper, lower, digit, symbol, rest) => {
          const password = `${upper}${lower}${digit}${symbol}${rest}`.padEnd(PASSWORD_MIN_LENGTH, "x");
          expect(passwordIssues(password)).toEqual([]);
        },
      ),
    );
  });
});
