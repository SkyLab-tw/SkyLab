import * as fc from "fast-check";
import { beforeAll, describe, expect, it } from "vitest";
import i18n from "../../../../i18n";
import zhPersonal from "../../../../locales/zh-TW/personal.json";
import { actionBadgeClass, actionLabel } from "./auditActions";

beforeAll(() => i18n.loadLanguages(["en", "ja"]));

const PREFIX = "AuditLogsTab.action.";
const TRANSLATED = Object.keys(zhPersonal).filter((key) => key.startsWith(PREFIX)).map((key) => key.slice(PREFIX.length));
const BADGES = ["badge_success", "badge_danger", "badge_info"];
const RECYCLE_BIN = { recycle_bin_trash: "badge_danger", recycle_bin_purge: "badge_danger", recycle_bin_restore: "badge_success" };
/* 後端 AuditAction 的寫法：小寫加底線 */
const actionCode = fc.stringMatching(/^[a-z][a-z0-9]*(_[a-z0-9]+){0,4}$/);
const t = (lng) => i18n.getFixedT(lng, "personal");

describe("actionLabel properties", () => {
  // Regression: ffd1c0b6 動作欄原本直接顯示 resource_start 這類後端代碼；翻好的動作三語都要有自己的譯文
  it("shows a real translation of every translated action in every language", async () => {
    await fc.assert(
      fc.property(fc.constantFrom(...TRANSLATED), (action) => {
        const zh = actionLabel(action, t("zh-TW"));
        expect(zh).not.toBe(action);
        for (const lng of ["en", "ja"]) {
          const text = actionLabel(action, t(lng));
          expect(text, `${lng} ${action}`).not.toBe(action);
          expect(text, `${lng} ${action}`).not.toBe(zh);
        }
      }),
      { numRuns: TRANSLATED.length * 3 },
    );
  });

  // Regression: ffd1c0b6 其餘（或日後新增的）動作退回原始代碼，不顯示 key 或空白
  it("falls back to the raw code for any action without a translation", async () => {
    await fc.assert(
      fc.property(fc.oneof(actionCode, fc.constantFrom("constructor", "toString", "__proto__", "hasOwnProperty")), fc.constantFrom("zh-TW", "en", "ja"), (action, lng) => {
        fc.pre(!TRANSLATED.includes(action));
        expect(actionLabel(action, t(lng))).toBe(action);
      }),
    );
  });
});

describe("actionBadgeClass properties", () => {
  it("uses only the semantic badge colours and follows the create/delete wording", async () => {
    await fc.assert(
      fc.property(fc.oneof(actionCode, fc.constantFrom(...TRANSLATED, ...Object.keys(RECYCLE_BIN))), (action) => {
        const badge = actionBadgeClass(action);
        expect(BADGES).toContain(badge);
        if (Object.hasOwn(RECYCLE_BIN, action)) expect(badge).toBe(RECYCLE_BIN[action]);
        else if (action.includes("create")) expect(badge).toBe("badge_success");
        else if (action.includes("delete")) expect(badge).toBe("badge_danger");
        else expect(badge).toBe("badge_info");
      }),
    );
  });

  /* RECYCLE_BIN_BADGES 是一般物件：動作代碼剛好是 Object.prototype 上的名字時，回傳的是內建函式而不是 class 名稱 */
  // 修正前的反例：actionBadgeClass("constructor") 回傳 Object 建構函式
  it("returns a badge class for any action code, including prototype property names", async () => {
    await fc.assert(
      fc.property(fc.constantFrom("constructor", "toString", "valueOf", "hasOwnProperty", "__proto__"), (action) => {
        expect(BADGES).toContain(actionBadgeClass(action));
      }),
    );
  });
});
