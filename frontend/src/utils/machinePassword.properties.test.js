import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  MACHINE_PASSWORD_MAX_LENGTH,
  MACHINE_PASSWORD_MIN_LENGTH,
  machinePasswordIssues,
  machinePasswordRules,
} from "./machinePassword";

/*
 * 後端 `backend/app/schemas/resource_settings.py` 的 PasswordResetRequest：
 * Field(min_length=8, max_length=64)（pydantic 數的是字碼）＋ `any(ch.isspace() for ch in value)` 就拒絕。
 * PYTHON_SPACE 是 Python 3.13 的 str.isspace() 完整清單。
 */
const PYTHON_SPACE = new Set([
  0x9, 0xa, 0xb, 0xc, 0xd, 0x1c, 0x1d, 0x1e, 0x1f, 0x20, 0x85, 0xa0, 0x1680,
  0x2000, 0x2001, 0x2002, 0x2003, 0x2004, 0x2005, 0x2006, 0x2007, 0x2008, 0x2009, 0x200a,
  0x2028, 0x2029, 0x202f, 0x205f, 0x3000,
].map((code) => String.fromCodePoint(code)));

/* 後端只回「收不收」；前端還沒輸入時多一條 noWhitespace，所以只比對 length 與空白兩件事 */
function backendAccepts(password) {
  const chars = [...password];
  return chars.length >= MACHINE_PASSWORD_MIN_LENGTH
    && chars.length <= MACHINE_PASSWORD_MAX_LENGTH
    && !chars.some((ch) => PYTHON_SPACE.has(ch));
}

const SPACE_DISAGREEMENTS = ["\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\ufeff"];

const agreedChar = fc.oneof(
  fc.constantFrom(..."aZ9!- \t\u3000"),
  fc.string({ unit: "binary", minLength: 1, maxLength: 1 })
    .filter((ch) => ch.length === 1 && !(ch >= "\ud800" && ch <= "\udfff") && !SPACE_DISAGREEMENTS.includes(ch)),
);

describe("machinePasswordIssues properties", () => {
  it("accepts exactly what the backend accepts for BMP text without the disputed whitespace characters", async () => {
    await fc.assert(
      fc.property(fc.array(agreedChar, { maxLength: 72 }).map((chars) => chars.join("")), (password) => {
        expect(machinePasswordIssues(password).length === 0).toBe(backendAccepts(password));
      }),
      { numRuns: 300 },
    );
  });

  // 與平台帳號密碼同一個問題：前端 String.length 數 UTF-16 單元，後端數字碼
  // 修正前的反例："😀" 重複 40 次前端算 80（太長），後端只有 40、會收；"abcd😀😀" 前端算 8 個字放行，後端只有 6 個、拒絕
  it("counts the length in code points like the backend", async () => {
    await fc.assert(
      fc.property(
        fc.array(fc.oneof(fc.constantFrom(..."abc1"), fc.constantFrom("😀", "𠀀")), { maxLength: 70 }).map((chars) => chars.join("")),
        (password) => {
          expect(machinePasswordIssues(password).length === 0).toBe(backendAccepts(password));
        },
      ),
      { examples: [["😀".repeat(40)]] },
    );
  });

  // 修正前的反例："abcdefg\x1c"：前端放行，後端的 isspace() 認為是空白而拒絕；"abcdefg\ufeff" 則相反
  it("rejects exactly the backend's whitespace", async () => {
    await fc.assert(
      fc.property(fc.constantFrom(...SPACE_DISAGREEMENTS), (space) => {
        const password = `abcdefg${space}`;
        expect(machinePasswordIssues(password).length === 0).toBe(backendAccepts(password));
      }),
      { examples: [["\x1c"]] },
    );
  });

  it("only ever adds rules for Windows: the Linux issues come first and unchanged", async () => {
    await fc.assert(
      fc.property(fc.oneof(fc.string({ unit: "binary", maxLength: 80 }), fc.constant(null), fc.constant(undefined)), (password) => {
        const linux = machinePasswordIssues(password);
        const windows = machinePasswordIssues(password, { windows: true });
        expect(windows.slice(0, linux.length)).toEqual(linux);
        expect(windows.slice(linux.length).every((key) => !["length", "noWhitespace"].includes(key))).toBe(true);
        const allowed = machinePasswordRules({ windows: true }).map((rule) => rule.key);
        expect(windows.every((key) => allowed.includes(key))).toBe(true);
      }),
    );
  });

  it("flags whitespace exactly when the password is empty or contains Python whitespace", async () => {
    await fc.assert(
      fc.property(fc.string({ unit: "binary", maxLength: 80 }), (password) => {
        expect(machinePasswordIssues(password).includes("noWhitespace")).toBe(
          password === "" || [...password].some((ch) => PYTHON_SPACE.has(ch)),
        );
      }),
      { examples: [["abcdefg\x1c"], ["abcdefg\x85"], ["abcdefg\ufeff"]] },
    );
  });
});
