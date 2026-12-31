import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { describe, expect, test } from "vitest";
import { createMock, D, NOW } from "../../website/scripts/manual-shots/lib/mock.mjs";
import { fakeJwt, registerCommon } from "../../website/scripts/manual-shots/mocks/common.mjs";
import * as infra from "../../website/scripts/manual-shots/mocks/infra.mjs";

// stableTokens 在 infra.mjs 曾以一週到期的 token 覆寫 common.mjs 的
// refresh-token，但 common.mjs 的 fakeJwt 現在也是 NOW + 7 天到期，
// 兩者回應相同，所以覆寫已刪除（L-008）。這裡鎖住：共用預設本身就
// 提供一週到期的 refresh-token，且五個場景不再匯入或呼叫 stableTokens。

const read = (path) => readFileSync(fileURLToPath(new URL(path, import.meta.url)), "utf8");
const decodePayload = (jwt) => JSON.parse(Buffer.from(jwt.split(".")[1], "base64url").toString());

function dispatch(m, method, pathname, opts = {}) {
  const hit = m.match(method, pathname);
  if (!hit) return null;
  return hit.handler({
    mt: hit.mt,
    url: new URL(pathname, "http://mock"),
    body: opts.body,
    query: opts.query ?? {},
    headers: {},
    method,
    state: m.state,
  });
}

describe("manual-shots refresh-token 只靠 common.mjs（L-008）", () => {
  test("fakeJwt 在 NOW 之後一週到期", () => {
    expect(decodePayload(fakeJwt("user-1"))).toMatchObject({
      sub: "user-1",
      exp: Math.floor((NOW + 7 * D) / 1000),
      type: "access",
    });
  });

  test("只註冊 registerCommon 就能 refresh，且回傳目前使用者的 token", () => {
    const m = createMock("zh-TW");
    registerCommon(m);
    const result = dispatch(m, "POST", "/api/v1/login/refresh-token");
    expect(result.refresh_token).toBe("rt.student");
    expect(decodePayload(result.access_token)).toMatchObject({
      sub: m.users.student.id,
      exp: Math.floor((NOW + 7 * D) / 1000),
    });

    m.state.role = "admin";
    const adminResult = dispatch(m, "POST", "/api/v1/login/refresh-token");
    expect(adminResult.refresh_token).toBe("rt.admin");
    expect(decodePayload(adminResult.access_token)).toMatchObject({ sub: m.users.admin.id });
  });

  test("infra.mjs 不再匯出 stableTokens，也不需要只供它使用的 b64 與 NOW", () => {
    expect("stableTokens" in infra).toBe(false);
    const source = read("../../website/scripts/manual-shots/mocks/infra.mjs");
    expect(source).not.toContain("stableTokens");
    expect(source).not.toContain("const b64");
    expect(source).not.toContain("NOW");
  });

  test.each(["gpu-management", "ldap", "monitoring", "pve-connections", "storage"])(
    "%s 場景不再匯入或呼叫 stableTokens",
    (page) => {
      const source = read(`../../website/scripts/manual-shots/scenes/${page}.mjs`);
      expect(source).not.toContain("stableTokens");
    },
  );
});
