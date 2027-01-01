import { beforeAll, describe, expect, test } from "vitest";
import i18n from "../../i18n";
import { emailsAfterInvite, invitableEmails, pendingInviteEmails, rejectedRosterEmails, rosterProblemNotices } from "./rosterInvite";

/*
 * 名單上還沒有帳號的信箱可以「先加入名單」（學生還沒註冊、老師要先建機）。
 * 這裡是兩個頁面共用的判斷：哪些可以加、實際要加哪幾個、加完輸入框留什麼。
 */

describe("invitableEmails", () => {
  test("舊後端沒有這個欄位時當成不行", () => {
    expect(invitableEmails({ not_found: ["a@x.edu"] })).toEqual([]);
    expect(invitableEmails(undefined)).toEqual([]);
  });
});

describe("pendingInviteEmails", () => {
  test("只算輸入框裡還留著的：老師改掉或刪掉的不會被加進去", () => {
    const unregistered = ["typo@x.edu", "new@x.edu"];

    expect(pendingInviteEmails("fixed@x.edu\nnew@x.edu", unregistered)).toEqual(["new@x.edu"]);
    expect(pendingInviteEmails("", unregistered)).toEqual([]);
  });
});

describe("emailsAfterInvite", () => {
  test("不是有效的 Email、不是學生帳號的留著讓老師修", () => {
    const left = emailsAfterInvite("11056001\nt1@x.edu\nnew@x.edu", ["11056001", "t1@x.edu", "new@x.edu"], {
      added: 1,
      invalid_email: ["11056001"],
      invalid_role: ["t1@x.edu"],
    });

    expect(left).toEqual(["11056001", "t1@x.edu"]);
  });

  test("有帳號但現在不能加入的（停用、待審等）也留著讓老師看", () => {
    const left = emailsAfterInvite("off@x.edu\nnew@x.edu", ["off@x.edu", "new@x.edu"], {
      added: 1,
      unavailable: [{ email: "off@x.edu", reason: "inactive" }],
    });

    expect(left).toEqual(["off@x.edu"]);
  });
});

/*
 * 名單加入的回應裡，讀不出 Email 的值（invalid_email）與有帳號但現在不能加入的
 * （unavailable：停用、已刪除、註冊待審、被退回、同信箱有好幾個帳號）。
 * 兩個頁面加入學生、匯入 CSV、從群組匯入都要說出原因，不能默默略過。
 */
describe("rosterProblemNotices", () => {
  const fakeT = (key, { list }) => `${key}|${list}`;

  test("沒有問題、或舊後端沒有這些欄位時一句都沒有", () => {
    expect(rosterProblemNotices({ invalid_email: [], unavailable: [] }, fakeT)).toEqual([]);
    expect(rosterProblemNotices({}, fakeT)).toEqual([]);
    expect(rosterProblemNotices(undefined, fakeT)).toEqual([]);
  });
});

describe("RosterRefusal 語系", () => {
  beforeAll(() => i18n.loadLanguages(["en", "ja"]));

  const reasons = ["inactive", "deleted", "pending_review", "rejected", "duplicate", "frozen"];
  const input = {
    invalid_email: ["11056001"],
    unavailable: reasons.map((reason) => ({ email: `${reason}@x.edu`, reason })),
  };

  test.each(["zh-TW", "en", "ja"])("%s 每個原因都有翻譯", (lng) => {
    /* frozen 沒有專屬的 key，rosterProblemNotices 用 RosterRefusal.other。 */
    const keys = [
      "RosterRefusal.invalidEmail",
      "RosterRefusal.inactive",
      "RosterRefusal.deleted",
      "RosterRefusal.pending_review",
      "RosterRefusal.rejected",
      "RosterRefusal.duplicate",
      "RosterRefusal.other",
    ];
    /* getFixedT 找不到 key 時會退回 zh-TW 的文案，看起來跟有翻譯一樣；
       所以要關掉 fallback，直接查這個語系自己有沒有這個 key。 */
    for (const key of keys) {
      expect(i18n.exists(key, { lng, ns: "teaching", fallbackLng: false }), `${lng} 缺 ${key}`).toBe(true);
    }

    const notices = rosterProblemNotices(input, i18n.getFixedT(lng, "teaching"));

    expect(notices).toHaveLength(reasons.length + 1);
    for (const notice of notices) expect(notice).not.toMatch(/RosterRefusal/);
    expect(notices[0]).toContain("11056001");
    if (lng !== "zh-TW") {
      const zhNotices = rosterProblemNotices(input, i18n.getFixedT("zh-TW", "teaching"));
      notices.forEach((notice, index) => {
        expect(notice, `${lng} 的第 ${index + 1} 句退回了中文`).not.toBe(zhNotices[index]);
      });
    }
  });
});

describe("rejectedRosterEmails", () => {
  test("沒加進去、要留在輸入框修的：找不到、角色不符、格式錯誤、有帳號但不能加入", () => {
    expect(rejectedRosterEmails({
      added: 1,
      not_found: ["n@x.edu"],
      invalid_role: ["admin@x.edu"],
      invalid_email: ["11056001"],
      unavailable: [{ email: "off@x.edu", reason: "inactive" }],
    })).toEqual(["n@x.edu", "admin@x.edu", "11056001", "off@x.edu"]);
    expect(rejectedRosterEmails({ added: 0 })).toEqual([]);
  });
});
