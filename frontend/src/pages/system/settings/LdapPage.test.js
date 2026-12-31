import { describe, expect, test } from "vitest";
import { buildUpdatePayload, ldapFormProblem, toPayload } from "./LdapPage";

const form = {
  enabled: true,
  server_uri: "ldaps://ad.example.edu",
  use_starttls: false,
  bind_dn: "CN=svc,DC=example,DC=edu",
  bind_password: "",
  user_search_base: "DC=example,DC=edu",
  user_filter_template: "(sAMAccountName={username})",
  email_attribute: "mail",
  name_attribute: "displayName",
  teacher_group_dn: "CN=Teachers,DC=example,DC=edu",
  admin_group_dn: "CN=SkyLabAdmins,DC=example,DC=edu",
  auto_create_users: true,
  connect_timeout_seconds: 5,
};

describe("LdapPage toPayload 群組 DN 可清空", () => {
  test("清空管理員／老師群組 DN 送空字串，不送 null（null 會被後端當成不變更）", () => {
    const payload = toPayload({ ...form, admin_group_dn: "", teacher_group_dn: "   " });
    expect(payload.admin_group_dn).toBe("");
    expect(payload.teacher_group_dn).toBe("");
  });

  test("有值時去掉前後空白後照送", () => {
    const payload = toPayload({ ...form, admin_group_dn: "  CN=A,DC=x  " });
    expect(payload.admin_group_dn).toBe("CN=A,DC=x");
    expect(payload.teacher_group_dn).toBe(form.teacher_group_dn);
  });

  test("bind 密碼留空仍代表不變更", () => {
    expect(toPayload(form).bind_password).toBeNull();
  });
});

describe("LdapPage buildUpdatePayload 只送變更欄位", () => {
  test("沒改時送空物件，改一欄只送那一欄", () => {
    expect(buildUpdatePayload(form, form)).toEqual({});
    expect(buildUpdatePayload({ ...form, server_uri: "ldaps://new.example.edu" }, form)).toEqual({
      server_uri: "ldaps://new.example.edu",
    });
  });

  test("清空群組 DN 算有變更（送空字串），密碼留空不送、輸入密碼才送", () => {
    expect(buildUpdatePayload({ ...form, teacher_group_dn: "   " }, form)).toEqual({
      teacher_group_dn: "",
    });
    expect(buildUpdatePayload({ ...form, bind_password: "secret" }, form)).toEqual({
      bind_password: "secret",
    });
    expect(buildUpdatePayload({ ...form, bind_password: "" }, form)).toEqual({});
  });
});

describe("LdapPage ldapFormProblem 驗證", () => {
  test("合法表單沒有問題；逾時清空或超出範圍會擋下", () => {
    expect(ldapFormProblem(form)).toBeNull();
    expect(ldapFormProblem({ ...form, connect_timeout_seconds: Number.NaN })).toBe(
      "LdapTab.toastInvalidConnectTimeout",
    );
    expect(ldapFormProblem({ ...form, connect_timeout_seconds: 0 })).toBe(
      "LdapTab.toastInvalidConnectTimeout",
    );
    expect(ldapFormProblem({ ...form, connect_timeout_seconds: 61 })).toBe(
      "LdapTab.toastInvalidConnectTimeout",
    );
    expect(ldapFormProblem({ ...form, connect_timeout_seconds: 1.5 })).toBe(
      "LdapTab.toastInvalidConnectTimeout",
    );
  });

  test("啟用 LDAP 時過濾範本或 Email 屬性為空會擋下，停用時不擋", () => {
    expect(ldapFormProblem({ ...form, user_filter_template: "  " })).toBe(
      "LdapTab.toastMissingUserSearchFields",
    );
    expect(ldapFormProblem({ ...form, email_attribute: "" })).toBe(
      "LdapTab.toastMissingUserSearchFields",
    );
    expect(ldapFormProblem({ ...form, enabled: false, user_filter_template: "", email_attribute: "" })).toBeNull();
  });
});
