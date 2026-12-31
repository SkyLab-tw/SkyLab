/**
 * responseMessage.test.js
 * 錯誤訊息解析共用後：api.js（request／apiPostForm）與 auth.js（loginLdap 等）
 * 對 FastAPI 422 的 detail 陣列、物件 detail 都要給出字串，不能把陣列塞進 err.message。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { readResponseError, readResponseMessage } from "./responseMessage";
import { apiPost, apiPostForm } from "./api";
import { loginLdap } from "./auth";

function fakeStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

const jsonRes = (status, body = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

const VALIDATION_ERROR = {
  detail: [{ loc: ["body", "password"], msg: "String should have at most 255 characters", type: "string_too_long" }],
};

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

describe("readResponseMessage", () => {
  test("字串 detail 或 message 原樣回傳", async () => {
    expect(await readResponseMessage(jsonRes(400, { detail: "壞掉了" }))).toBe("壞掉了");
    expect(await readResponseMessage(jsonRes(400, { message: "也壞了" }))).toBe("也壞了");
  });

  test("422 的 detail 陣列取第一筆 msg", async () => {
    expect(await readResponseMessage(jsonRes(422, VALIDATION_ERROR)))
      .toBe("String should have at most 255 characters");
  });

  test("物件 detail 取其 message；看不懂的形狀退回 HTTP 狀態", async () => {
    expect(await readResponseMessage(jsonRes(409, { detail: { message: "衝突", code: "x" } }))).toBe("衝突");
    expect(await readResponseMessage(jsonRes(422, { detail: [{ loc: [] }] }))).toBe("HTTP 422");
    expect(await readResponseMessage(jsonRes(500, { detail: { code: 1 } }))).toBe("HTTP 500");
  });

  test("body 不是 JSON 時退回 HTTP 狀態", async () => {
    const res = { status: 502, json: async () => { throw new SyntaxError("bad json"); } };
    expect(await readResponseMessage(res)).toBe("HTTP 502");
  });
});

describe("readResponseError", () => {
  test("422 的每一筆 detail 都保留 loc 最後一段當欄位與 msg，不只第一筆", async () => {
    const result = await readResponseError(jsonRes(422, {
      detail: [
        { loc: ["body", "memory_overcommit_ratio"], msg: "Input should be less than or equal to 2", type: "less_than_equal" },
        { loc: ["body", "cpu_overcommit_ratio"], msg: "Input should be greater than or equal to 1", type: "greater_than_equal" },
        { loc: ["body", "scheduled_boot_batch_size"], msg: "Input should be a valid integer", type: "int_parsing" },
      ],
    }));

    expect(result.message).toBe("Input should be less than or equal to 2");
    expect(result.validationErrors).toEqual([
      { field: "memory_overcommit_ratio", msg: "Input should be less than or equal to 2", type: "less_than_equal" },
      { field: "cpu_overcommit_ratio", msg: "Input should be greater than or equal to 1", type: "greater_than_equal" },
      { field: "scheduled_boot_batch_size", msg: "Input should be a valid integer", type: "int_parsing" },
    ]);
  });

  test("沒有 msg 的 detail 不列入；字串 detail 與非 JSON 沒有逐欄位錯誤", async () => {
    expect(await readResponseError(jsonRes(422, { detail: [{ loc: ["body", "password"] }] })))
      .toEqual({ message: "HTTP 422", validationErrors: [] });
    expect(await readResponseError(jsonRes(400, { detail: "壞掉了" })))
      .toEqual({ message: "壞掉了", validationErrors: [] });
    const res = { status: 502, json: async () => { throw new SyntaxError("bad json"); } };
    expect(await readResponseError(res)).toEqual({ message: "HTTP 502", validationErrors: [] });
  });
});

describe("呼叫端一律拿到字串 message", () => {
  test("apiPostForm 遇到 422 detail 陣列", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(422, VALIDATION_ERROR));
    const err = await apiPostForm("/api/v1/login/access-token", { username: "a", password: "b" })
      .catch((e) => e);
    expect(err.status).toBe(422);
    expect(typeof err.message).toBe("string");
    expect(err.message).toBe("String should have at most 255 characters");
  });

  test("loginLdap 遇到 422 detail 陣列", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(422, VALIDATION_ERROR));
    const err = await loginLdap("s1234567", "x".repeat(300)).catch((e) => e);
    expect(err.status).toBe(422);
    expect(typeof err.message).toBe("string");
  });

  test("apiPost 遇到 422 detail 陣列", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(422, VALIDATION_ERROR));
    const err = await apiPost("/api/v1/anything", {}).catch((e) => e);
    expect(err).toMatchObject({ status: 422, message: "String should have at most 255 characters" });
    expect(err.validationErrors).toEqual([
      { field: "password", msg: "String should have at most 255 characters", type: "string_too_long" },
    ]);
  });

  test("apiPost 遇到多欄 422 時 message 仍是第一筆，validationErrors 保留全部欄位", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(422, {
      detail: [
        { loc: ["body", "memory_overcommit_ratio"], msg: "Input should be less than or equal to 2", type: "less_than_equal" },
        { loc: ["body", "cpu_overcommit_ratio"], msg: "Input should be greater than or equal to 1", type: "greater_than_equal" },
      ],
    }));
    const err = await apiPost("/api/v1/proxmox-config/", {}).catch((e) => e);
    expect(err.message).toBe("Input should be less than or equal to 2");
    expect(err.validationErrors.map((item) => item.field)).toEqual([
      "memory_overcommit_ratio",
      "cpu_overcommit_ratio",
    ]);
  });
});
