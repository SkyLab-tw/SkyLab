/**
 * account.emailChange.test.js
 * 驗證換信箱 service：密碼與驗證碼一併送出，沒帶的欄位不進請求。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { AccountService } from "./account";

function fakeStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

const jsonRes = (body, status = 200) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

describe("AccountService 換信箱", () => {
  test("requestEmailChange() 送出 email、目前密碼與驗證碼", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes({}));

    await AccountService.requestEmailChange({
      email: "new@x.edu",
      currentPassword: "secret",
      totpCode: "123456",
    });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/users/me/email-change");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({
      email: "new@x.edu",
      current_password: "secret",
      totp_code: "123456",
    });
  });

  test("未啟用兩步驟驗證時不送 totp_code", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes({}));

    await AccountService.requestEmailChange({
      email: "new@x.edu",
      currentPassword: "secret",
    });

    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      email: "new@x.edu",
      current_password: "secret",
    });
  });

  test("後端拒絕時 throw，錯誤訊息保留", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes({ detail: "密碼錯誤" }, 400));

    await expect(
      AccountService.requestEmailChange({
        email: "new@x.edu",
        currentPassword: "wrong",
      }),
    ).rejects.toMatchObject({ status: 400, message: "密碼錯誤" });
  });
});
