import { describe, expect, test } from "vitest";
import { batchActiveTargets, buildUserPayload, userMatchesKeyword } from "./AdminPage";

const form = {
  email: " admin@example.edu ",
  full_name: " ",
  password: "",
  role: "student",
  is_active: false,
  totp_required: true,
};

describe("AdminPage 使用者表單 payload", () => {
  test("編輯自己時不送 role／is_active／email，避免把自己停用或降級、或繞過信箱驗證流程", () => {
    const payload = buildUserPayload(form, { isSelf: true });
    expect(payload).not.toHaveProperty("role");
    expect(payload).not.toHaveProperty("is_active");
    expect(payload).not.toHaveProperty("email");
    expect(payload).toMatchObject({ full_name: null, totp_required: true });
  });

  test("編輯別人時照送 role／is_active", () => {
    expect(buildUserPayload(form)).toMatchObject({ role: "student", is_active: false });
  });

  test("編輯自己時即使填了密碼也不送，避免繞過原密碼檢查", () => {
    const withPw = { ...form, password: "longpassword" };
    expect(buildUserPayload(withPw, { isSelf: true })).not.toHaveProperty("password");
    expect(buildUserPayload(withPw, { isSelf: true, user: { ...form, email: "admin@example.edu", full_name: null, role: "student", is_active: false, totp_required: true } })).not.toHaveProperty("password");
  });

  test("LDAP 帳號不送本地密碼，其餘有填才送", () => {
    const withPw = { ...form, password: "longpassword" };
    expect(buildUserPayload(withPw, { isLdap: true })).not.toHaveProperty("password");
    expect(buildUserPayload(withPw).password).toBe("longpassword");
    expect(buildUserPayload(form)).not.toHaveProperty("password");
  });
});

describe("AdminPage 編輯使用者只送變更欄位", () => {
  const user = {
    email: "alice@school.local",
    full_name: "Alice",
    role: "student",
    is_active: true,
    totp_required: false,
    ai_rpm_override: null,
    ai_max_in_progress_override: null,
  };
  const unchangedForm = {
    email: "alice@school.local",
    full_name: "Alice",
    password: "",
    role: "student",
    is_active: true,
    totp_required: false,
    ai_rpm_override: "",
    ai_max_in_progress_override: "",
  };

  test("沒改任何欄位時 payload 是空的，不把開啟當下的舊值重送", () => {
    expect(buildUserPayload(unchangedForm, { user })).toEqual({});
  });

  test("只改角色時不重送未改的 *.local 信箱與啟用狀態", () => {
    expect(buildUserPayload({ ...unchangedForm, role: "teacher" }, { user })).toEqual({ role: "teacher" });
  });

  test("只改姓名時不重送 is_active，別人剛停用的帳號不會被改回啟用", () => {
    expect(buildUserPayload({ ...unchangedForm, full_name: " Alice B. " }, { user }))
      .toEqual({ full_name: "Alice B." });
    expect(buildUserPayload({ ...unchangedForm, totp_required: true }, { user }))
      .toEqual({ totp_required: true });
  });

  test("信箱真的改了才送新信箱；姓名清空送 null", () => {
    expect(buildUserPayload({ ...unchangedForm, email: " alice@example.edu " }, { user }))
      .toEqual({ email: "alice@example.edu" });
    expect(buildUserPayload({ ...unchangedForm, full_name: "  " }, { user }))
      .toEqual({ full_name: null });
  });

  test("編輯自己時即使表單裡角色與啟用狀態不同，也不送這兩欄", () => {
    const payload = buildUserPayload(
      { ...unchangedForm, role: "admin", is_active: false, full_name: "Me" },
      { user, isSelf: true },
    );
    expect(payload).toEqual({ full_name: "Me" });
  });

  test("編輯自己時即使改了 Email，也不送 Email；改別人時照送", () => {
    expect(buildUserPayload(
      { ...unchangedForm, email: "me-new@example.edu" },
      { user, isSelf: true },
    )).toEqual({});
    expect(buildUserPayload(
      { ...unchangedForm, email: "me-new@example.edu" },
      { user },
    )).toEqual({ email: "me-new@example.edu" });
  });
});

describe("AdminPage 批量啟用／停用適用對象", () => {
  const users = [
    { id: "approved-off", is_active: false, registration_status: "approved" },
    { id: "approved-on", is_active: true, registration_status: "approved" },
    { id: "pending-email", is_active: false, registration_status: "pending_email" },
    { id: "pending-review", is_active: false, registration_status: "pending_review" },
    { id: "rejected", is_active: false, registration_status: "rejected" },
    { id: "no-status", is_active: false },
  ];

  test("啟用只送停用中的已核准帳號，待驗證、待審核與已拒絕的略過", () => {
    expect(batchActiveTargets(users, true).map((user) => user.id)).toEqual(["approved-off", "no-status"]);
  });

  test("停用只送啟用中的帳號，不看註冊狀態", () => {
    expect(batchActiveTargets(users, false).map((user) => user.id)).toEqual(["approved-on"]);
  });
});

describe("AdminPage 搜尋比對", () => {
  const teacher = { email: "wang@example.edu", full_name: "王小明", role: "teacher" };

  test("比對畫面上顯示的角色名稱，不是英文角色代碼", () => {
    expect(userMatchesKeyword(teacher, "教師", "教師")).toBe(true);
    expect(userMatchesKeyword(teacher, "teacher", "教師")).toBe(false);
    expect(userMatchesKeyword(teacher, "學生", "教師")).toBe(false);
  });

  test("英文介面的角色名稱不分大小寫", () => {
    expect(userMatchesKeyword(teacher, "teach", "Teacher")).toBe(true);
  });

  test("姓名與 Email 照舊比對；沒有姓名的帳號不會出錯", () => {
    expect(userMatchesKeyword(teacher, "王小", "教師")).toBe(true);
    expect(userMatchesKeyword(teacher, "wang@", "教師")).toBe(true);
    expect(userMatchesKeyword({ ...teacher, full_name: null }, "王小", "教師")).toBe(false);
  });
});
