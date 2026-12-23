import * as fc from "fast-check";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import i18n from "../i18n";
import { joinClauses, joinList, joinSentence } from "./joinList";

const LANGUAGES = ["zh-TW", "en", "ja"];
const FULL_WIDTH = /[；。、，：]/;

let original;
beforeAll(async () => {
  original = i18n.language;
  await i18n.loadLanguages(["en", "ja"]);
});
afterAll(async () => {
  await i18n.changeLanguage(original);
});

/* 檔名、帳號這類項目：不含任何語系的分隔符號 */
const item = fc.string({ maxLength: 12 }).filter((text) => !/[、,；;。.]/.test(text));
const items = fc.array(item, { minLength: 1, maxLength: 6 });

describe("joinList properties", () => {
  it("splits back into the same items and only adds one separator between neighbours", async () => {
    for (const lng of LANGUAGES) {
      await i18n.changeLanguage(lng);
      const separator = joinList(["", ""]);
      await fc.assert(
        fc.property(items, (list) => {
          const joined = joinList(list);
          expect(joined.split(separator)).toEqual(list);
          expect(joined.length).toBe(list.reduce((sum, text) => sum + text.length, 0) + (list.length - 1) * separator.length);
        }),
      );
    }
  });

  it("joins nested lists the same as one flat list", async () => {
    for (const lng of LANGUAGES) {
      await i18n.changeLanguage(lng);
      await fc.assert(
        fc.property(items, items, (a, b) => {
          expect(joinList([joinList(a), joinList(b)])).toBe(joinList([...a, ...b]));
          expect(joinClauses([joinClauses(a), joinClauses(b)])).toBe(joinClauses([...a, ...b]));
        }),
      );
    }
  });

  it("builds a sentence as the joined clauses plus one closing mark", async () => {
    for (const lng of LANGUAGES) {
      await i18n.changeLanguage(lng);
      const end = joinSentence([""]);
      await fc.assert(
        fc.property(items, (list) => {
          expect(joinSentence(list)).toBe(`${joinClauses(list)}${end}`);
        }),
      );
    }
  });

  // Regression: 3c0f7050 班級頁用寫死的全形「；」「。」接句子，英文提示出現全形標點
  it("never puts full-width punctuation into English text built from ASCII clauses", async () => {
    await i18n.changeLanguage("en");
    await fc.assert(
      fc.property(fc.array(fc.string({ maxLength: 20 }), { maxLength: 6 }), (clauses) => {
        expect(joinSentence(clauses)).not.toMatch(FULL_WIDTH);
        expect(joinClauses(clauses)).not.toMatch(FULL_WIDTH);
        expect(joinList(clauses)).not.toMatch(FULL_WIDTH);
      }),
    );
  });

  it("uses full-width clause and sentence marks in Chinese and Japanese", async () => {
    for (const lng of ["zh-TW", "ja"]) {
      await i18n.changeLanguage(lng);
      await fc.assert(
        fc.property(
          fc.array(fc.string({ maxLength: 20 }).filter((text) => !/[;.]/.test(text)), { minLength: 1, maxLength: 6 }),
          (clauses) => {
            const sentence = joinSentence(clauses);
            expect(sentence.endsWith("。")).toBe(true);
            expect(sentence.split("；")).toHaveLength(clauses.length);
            expect(sentence).not.toMatch(/[;.]/);
          },
        ),
      );
    }
  });
});
