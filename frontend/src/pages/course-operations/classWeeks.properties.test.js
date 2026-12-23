import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { isWeekVisible, parseStudentEmails, VISIBLE_WEEK_STATUSES, visibleWeekCount, weekFilesPayload } from "./classWeeks";

/* 學校信箱：後端 normalize_email 讀得出來的寫法（小寫、沒有空白、一個 @） */
const email = fc
  .tuple(fc.stringMatching(/^[a-z0-9][a-z0-9._%+-]{0,10}$/), fc.stringMatching(/^[a-z0-9]{1,8}(\.[a-z]{2,4}){1,2}$/))
  .map(([local, domain]) => `${local}@${domain}`);
/* 大小寫混雜的同一個信箱 */
const mixedCase = (value) => fc.array(fc.boolean(), { minLength: value.length, maxLength: value.length })
  .map((flags) => [...value].map((ch, index) => (flags[index] ? ch.toUpperCase() : ch)).join(""));
/* 通訊錄顯示名稱：可以有空白與中文，不含角括號與分隔符號 */
const displayName = fc.string({
  unit: fc.constantFrom("王", "小", "明", "W", "a", "n", "g", " ", ".", "-", "'", "(", ")"),
  maxLength: 12,
});
const gap = fc.stringMatching(/^[ \t]{0,2}$/);
const separator = fc.constantFrom(",", ";", "\n", "\r\n", ", ", " ; ", "\n\n");

/* 同一格寫成「信箱」「<信箱>」「名字 <信箱>」三種之一 */
const rosterCell = email.chain((address) =>
  fc.tuple(
    fc.constant(address),
    mixedCase(address).chain((shown) =>
      fc.oneof(
        fc.constant(shown),
        gap.map((space) => `<${space}${shown}${space}>`),
        fc.tuple(displayName, gap).map(([name, space]) => `${name} <${space}${shown}${space}>`),
      ),
    ),
  ),
);

/* 後端 roster_csv.normalize_email 的規則（Python）：strip、「結尾是一對角括號且整格只有一對」取括號內再 strip、
   轉小寫；沒有 @、@ 前後是空的、網域裡還有 @、中間有空白都讀不出來（None）。
   Python 的 str.isspace／strip 認得的空白和 JS 的 trim 不完全一樣，這裡照 Python 的列。 */
const PY_SPACE = new Set([
  "\t", "\n", "\v", "\f", "\r", "\x1c", "\x1d", "\x1e", "\x1f", " ", "\x85", "\xa0", "\u1680",
  "\u2000", "\u2001", "\u2002", "\u2003", "\u2004", "\u2005", "\u2006", "\u2007", "\u2008", "\u2009", "\u200a",
  "\u2028", "\u2029", "\u202f", "\u205f", "\u3000",
]);
function pyStrip(value) {
  const chars = [...value];
  while (chars.length && PY_SPACE.has(chars[0])) chars.shift();
  while (chars.length && PY_SPACE.has(chars.at(-1))) chars.pop();
  return chars.join("");
}
function backendNormalizeEmail(raw) {
  let value = pyStrip(raw);
  const count = (ch) => [...value].filter((c) => c === ch).length;
  if (value.endsWith(">") && count("<") === 1 && count(">") === 1) value = pyStrip(value.slice(value.indexOf("<") + 1, -1));
  value = value.toLowerCase();
  const at = value.indexOf("@");
  const local = at < 0 ? "" : value.slice(0, at);
  const domain = at < 0 ? "" : value.slice(at + 1);
  if (at < 0 || !local || !domain || domain.includes("@") || value.length > 254 || [...value].some((c) => PY_SPACE.has(c))) {
    return null;
  }
  return value;
}

describe("parseStudentEmails properties", () => {
  // Regression: 30a3be8b 通訊錄格式「王小明 <s1@school.edu>」的名字原本被空白拆成好幾個「信箱」
  it("reads only the address from every address-book style cell, whatever the separators", async () => {
    await fc.assert(
      fc.property(fc.array(rosterCell, { minLength: 1, maxLength: 8 }), fc.array(separator, { minLength: 8, maxLength: 8 }), (cells, seps) => {
        const text = cells.map(([, shown], index) => (index ? seps[index] : "") + shown).join("");
        expect(parseStudentEmails(text)).toEqual([...new Set(cells.map(([address]) => address))]);
      }),
    );
  });

  // Regression: 30a3be8b 前端與後端 roster_csv.normalize_email 對同一格讀出來的位址要一樣，否則查不到帳號、又多留一個
  it("reads a single cell the same way as the backend normalize_email (ASCII cells)", async () => {
    const asciiCell = fc.string({
      unit: fc.constantFrom("a", "B", "0", "@", ".", "<", ">", " ", "\t", "王", "_", "-"),
      maxLength: 16,
    });
    await fc.assert(
      fc.property(asciiCell, (cell) => {
        const backend = backendNormalizeEmail(cell);
        if (backend !== null) expect(parseStudentEmails(cell)).toEqual([backend]);
      }),
    );
  });

  /* Python 的 strip 會去掉 \x1c-\x1f、\x85，JS 的 trim 不會；反過來 JS 會去掉 BOM（\ufeff），Python 不會。
     同一格兩邊讀出不同位址時，pendingInviteEmails 用後端回的 not_found 對不到輸入框，先加入名單的按鈕就不出現 */
  // 已知不符：cell "a@a\x85" 後端讀成 "a@a"，前端讀成 "a@a\x85"
  it.fails("reads a single cell the same way as the backend normalize_email (cells with Unicode whitespace)", async () => {
    const space = fc.string({ unit: fc.constantFrom(" ", "\x1c", "\x1f", "\x85", "\ufeff", "\u3000", "\xa0"), maxLength: 3 });
    const unicodeCell = fc
      .tuple(space, email, space, fc.boolean(), displayName)
      .map(([before, address, after, named, name]) => (named ? `${name} <${before}${address}${after}>` : before + address + after));
    await fc.assert(
      fc.property(unicodeCell, (cell) => {
        const backend = backendNormalizeEmail(cell);
        if (backend !== null) expect(parseStudentEmails(cell)).toEqual([backend]);
      }),
    );
  });

  it("returns unique, non-empty, lower-case entries without separators for any text", async () => {
    await fc.assert(
      fc.property(fc.string({ unit: "binary", maxLength: 60 }), (text) => {
        const emails = parseStudentEmails(text);
        expect(new Set(emails).size).toBe(emails.length);
        for (const entry of emails) {
          expect(entry.length).toBeGreaterThan(0);
          expect(entry).toBe(entry.toLowerCase());
          expect(entry).toBe(entry.trim());
          expect(entry).not.toMatch(/[,;\r\n]/);
        }
      }),
    );
  });

  it("does not depend on which separator joins the entries", async () => {
    await fc.assert(
      fc.property(fc.array(rosterCell, { maxLength: 8 }), separator, separator, (cells, a, b) => {
        const shown = cells.map(([, cell]) => cell);
        expect(parseStudentEmails(shown.join(a))).toEqual(parseStudentEmails(shown.join(b)));
      }),
    );
  });

  /* 加入失敗的信箱會用換行接回輸入框（ClassSetupPage setEmails(rejected.join("\n"))），再讀一次要讀回同一份 */
  it("reads back the same list after joining its own output with newlines", async () => {
    await fc.assert(
      fc.property(fc.array(rosterCell, { maxLength: 8 }), separator, (cells, sep) => {
        const once = parseStudentEmails(cells.map(([, cell]) => cell).join(sep));
        expect(parseStudentEmails(once.join("\n"))).toEqual(once);
      }),
    );
  });
});

describe("week helpers properties", () => {
  const week = fc.record({ status: fc.oneof(fc.constantFrom(...VISIBLE_WEEK_STATUSES, "draft", "archived"), fc.string()) });

  it("counts exactly the weeks the backend sends to students", async () => {
    await fc.assert(
      fc.property(fc.array(week, { maxLength: 20 }), (weeks) => {
        const count = visibleWeekCount(weeks);
        expect(count).toBe(weeks.filter((item) => ["published", "completed"].includes(item.status)).length);
        expect(count).toBeLessThanOrEqual(weeks.length);
      }),
    );
  });

  it("treats missing weeks as hidden", async () => {
    await fc.assert(
      fc.property(fc.constantFrom(undefined, null, {}), (value) => {
        expect(isWeekVisible(value)).toBe(false);
      }),
    );
  });

  it("only ever sends id and target_path, never a storage key the browser chose", async () => {
    const file = fc.record(
      {
        id: fc.oneof(fc.integer({ min: 1 }), fc.uuid(), fc.constant(null)),
        filename: fc.string(),
        storage_key: fc.string(),
        target_path: fc.option(fc.string(), { nil: undefined }),
      },
      { requiredKeys: ["id"] },
    );
    await fc.assert(
      fc.property(fc.option(fc.array(file, { maxLength: 8 }), { nil: undefined }), (files) => {
        const payload = weekFilesPayload(files);
        const uploaded = (files ?? []).filter((item) => item.id);
        expect(payload).toHaveLength(uploaded.length);
        payload.forEach((entry, index) => {
          expect(Object.keys(entry).sort()).toEqual(["id", "target_path"]);
          expect(entry.id).toBe(String(uploaded[index].id));
          expect(entry.target_path).toBe(uploaded[index].target_path ?? null);
        });
      }),
    );
  });
});
