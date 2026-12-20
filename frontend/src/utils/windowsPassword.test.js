import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  WINDOWS_PASSWORD_RULES,
  windowsCategoryShortfall,
  windowsPasswordIssues,
} from "./windowsPassword";

const categoriesRule = WINDOWS_PASSWORD_RULES.find((rule) => rule.key === "windowsCategories");

describe("windowsPasswordIssues", () => {
  it.each(["Passw0rd", "student123!", "STUDENT123!", "Student!!", "學生Pass12", "abc 123 XYZ"])(
    "accepts %s (three or more categories)",
    (password) => {
      expect(windowsPasswordIssues(password)).toEqual([]);
    },
  );

  it.each(["password1", "PASSWORD", "12345678", "abcdefgh!"])(
    "rejects %s (fewer than three categories)",
    (password) => {
      expect(windowsPasswordIssues(password)).toEqual(["windowsCategories"]);
    },
  );

  it("rejects passwords containing the account name, case-insensitively", () => {
    expect(windowsPasswordIssues("MyAdmin#2026")).toEqual(["windowsUsername"]);
    expect(windowsPasswordIssues("xxADMINxx9!")).toEqual(["windowsUsername"]);
  });

  it("requires at least 8 characters", () => {
    expect(windowsPasswordIssues("Ab1!")).toEqual(["length"]);
    expect(windowsPasswordIssues(undefined)).toEqual(["length", "windowsCategories"]);
  });
});

describe("windowsCategoryShortfall", () => {
  it("counts how many more types are needed and which ones are unused", () => {
    expect(windowsCategoryShortfall("password1")).toEqual({
      need: 1,
      missing: ["uppercase", "symbol"],
    });
    expect(windowsCategoryShortfall("password")).toEqual({
      need: 2,
      missing: ["uppercase", "digit", "symbol"],
    });
    expect(windowsCategoryShortfall("Passw0rd")).toEqual({ need: 0, missing: ["symbol"] });
  });

  it("counts caseless letters as their own type without suggesting them", () => {
    expect(windowsCategoryShortfall("學生pass")).toEqual({
      need: 1,
      missing: ["uppercase", "digit", "symbol"],
    });
  });
});

/* 後端 `backend/tests/properties/test_login_password_properties.py` 有同一張表；改一邊要改另一邊。
 * 後半是兩邊曾經分到不同類、或 Windows 根本不計的字元。 */
const CATEGORY_SAMPLES = [
  ["A", "uppercase"], ["É", "uppercase"], ["Ω", "uppercase"], ["Я", "uppercase"], ["ϒ", "uppercase"],
  ["a", "lowercase"], ["ß", "lowercase"], ["é", "lowercase"], ["ω", "lowercase"], ["я", "lowercase"],
  ["0", "digit"], ["5", "digit"], ["9", "digit"],
  ["!", "symbol"], ["#", "symbol"], ["_", "symbol"], ["~", "symbol"], ["`", "symbol"],
  ["學", "letter"], ["あ", "letter"], ["한", "letter"], ["ª", "letter"], ["ǅ", "letter"],
  [" ", null], ["\\", null], ["€", null], ["£", null], ["²", null], ["１", null],
  ["٣", null], ["🄰", null], ["😀", null], ["\t", null],
];

const SUGGESTED = ["uppercase", "lowercase", "digit", "symbol"];

/* charCategory 沒有匯出：從單一字元的 shortfall 還原它被算成哪一類 */
function categoryOf(ch) {
  const { need, missing } = windowsCategoryShortfall(ch);
  const present = SUGGESTED.filter((name) => !missing.includes(name));
  if (present.length > 0) return present[0];
  return need === 3 ? null : "letter";
}

describe("character categories", () => {
  it.each(CATEGORY_SAMPLES)("classifies %j as %s", (ch, expected) => {
    expect(categoryOf(ch)).toBe(expected);
  });

  it("counts every documented special character as a symbol and 0-9 as digits", () => {
    const documented = "'-!\"#$%&()*,./:;?@[]^_`{|}~+<=>";
    expect(new Set(documented).size).toBe(31);
    expect(new Set([...documented].map(categoryOf))).toEqual(new Set(["symbol"]));
    expect(new Set([..."0123456789"].map(categoryOf))).toEqual(new Set(["digit"]));
  });

  it.each(["abcdefg1€", "abcdefg1 ", "ABCDEFG1\\", "abcdefg１!", "abcdefg²!"])(
    "rejects %s: characters Windows ignores do not count as a category",
    (password) => {
      expect(windowsPasswordIssues(password)).toEqual(["windowsCategories"]);
    },
  );

  it("agrees with the count of distinct categories for any text", async () => {
    await fc.assert(
      fc.property(fc.string({ unit: "binary", maxLength: 40 }), (password) => {
        const categories = new Set([...password].map(categoryOf).filter(Boolean));
        const { need } = windowsCategoryShortfall(password);
        expect(need).toBe(Math.max(0, 3 - categories.size));
        expect(windowsPasswordIssues(password).includes("windowsCategories")).toBe(
          categories.size < 3,
        );
      }),
    );
  });

  it("never needs more categories after characters are added", async () => {
    await fc.assert(
      fc.property(
        fc.string({ unit: "binary", maxLength: 30 }),
        fc.string({ unit: "binary", maxLength: 30 }),
        fc.string({ unit: "binary", maxLength: 30 }),
        (before, password, after) => {
          const { need } = windowsCategoryShortfall(password);
          expect(windowsCategoryShortfall(before + password + after).need).toBeLessThanOrEqual(need);
        },
      ),
    );
  });
});

describe("windowsCategories rule describe", () => {
  it("stays hidden until something is typed", () => {
    expect(categoriesRule.describe("")).toBeNull();
  });

  it("only suggests the types that are still missing", () => {
    expect(categoriesRule.describe("password1")).toEqual({
      key: "windowsAddOneType",
      options: ["windowsType.uppercase", "windowsType.symbol"],
    });
    expect(categoriesRule.describe("password")).toEqual({
      key: "windowsAddTwoTypes",
      options: ["windowsType.uppercase", "windowsType.digit", "windowsType.symbol"],
    });
  });

  it("reports enough types once three are present", () => {
    expect(categoriesRule.describe("Passw0rd")).toEqual({ key: "windowsCategoriesMet" });
  });
});
