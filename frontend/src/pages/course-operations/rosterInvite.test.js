import { describe, expect, test } from "vitest";
import { emailsAfterInvite, invitableEmails, pendingInviteEmails } from "./rosterInvite";

/*
 * 名單上還沒有帳號的信箱可以「先加入名單」（學生還沒註冊、老師要先建機）。
 * 這裡是兩個頁面共用的判斷：哪些可以加、實際要加哪幾個、加完輸入框留什麼。
 */

describe("invitableEmails", () => {
  test("平台有開放註冊時，找不到帳號的信箱都可以先加入", () => {
    expect(invitableEmails({ not_found: ["a@x.edu"], invite_available: true })).toEqual(["a@x.edu"]);
  });

  test("平台沒開放註冊時一個都不行（留下的帳號沒有人能啟用）", () => {
    expect(invitableEmails({ not_found: ["a@x.edu"], invite_available: false })).toEqual([]);
  });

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

  test("輸入框的大小寫與分隔符號不影響比對", () => {
    expect(pendingInviteEmails("New@X.edu, other@x.edu", ["new@x.edu"])).toEqual(["new@x.edu"]);
  });
});

describe("emailsAfterInvite", () => {
  test("加進去的從輸入框拿掉，本來就沒送的留著", () => {
    const left = emailsAfterInvite("new@x.edu\nteacher@x.edu", ["new@x.edu"], { added: 1 });

    expect(left).toEqual(["teacher@x.edu"]);
  });

  test("不是有效的 Email、不是學生帳號的留著讓老師修", () => {
    const left = emailsAfterInvite("11056001\nt1@x.edu\nnew@x.edu", ["11056001", "t1@x.edu", "new@x.edu"], {
      added: 1,
      invalid_email: ["11056001"],
      invalid_role: ["t1@x.edu"],
    });

    expect(left).toEqual(["11056001", "t1@x.edu"]);
  });
});
