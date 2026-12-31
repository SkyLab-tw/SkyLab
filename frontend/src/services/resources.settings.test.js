/**
 * resources.settings.test.js
 * 驗證 ResourcesService 進階設定端點（規格摘要、開機選項、憑證、標籤備註、共享轉移）的 URL 與 body。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { ResourcesService } from "./resources";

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

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

function lastCall() {
  const [url, init] = fetchMock.mock.calls.at(-1);
  return { url, init, body: init?.body ? JSON.parse(init.body) : undefined };
}

/** 讓 fetch 在 delayMs 後才回應；被逾時中止時照 abort 拒絕。 */
function mockDelayedResponse(delayMs) {
  fetchMock.mockImplementation((_url, init) => new Promise((resolve, reject) => {
    const timer = setTimeout(() => resolve(jsonRes(200, {})), delayMs);
    init.signal.addEventListener("abort", () => {
      clearTimeout(timer);
      reject(new DOMException("aborted", "AbortError"));
    });
  }));
}

/** 讓 fetch 一直不回應；被逾時中止時照 abort 拒絕。 */
function mockNeverResponding() {
  fetchMock.mockImplementation((_url, init) => new Promise((_resolve, reject) => {
    init.signal.addEventListener("abort", () => {
      reject(new DOMException("aborted", "AbortError"));
    });
  }));
}

async function expectResolvesAfterDelay(call, delayMs) {
  vi.useFakeTimers();
  try {
    mockDelayedResponse(delayMs);
    const pending = call();
    pending.catch(() => {});
    await vi.advanceTimersByTimeAsync(delayMs);
    await expect(pending).resolves.toEqual({});
  } finally {
    vi.useRealTimers();
  }
}

describe("ResourcesService 進階設定端點", () => {
  test("getSpecs 打 /specs", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { cpu_cores: 2 }));
    await ResourcesService.getSpecs(105);
    expect(lastCall().url).toContain("/api/v1/resources/105/specs");
  });

  test("updateBootOptions 用 PUT 送出 boot_order", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, {}));
    await ResourcesService.updateBootOptions(105, { boot_order: ["scsi0", "net0"] });
    const { url, init, body } = lastCall();
    expect(url).toContain("/api/v1/resources/105/boot-options");
    expect(init.method).toBe("PUT");
    expect(body).toEqual({ boot_order: ["scsi0", "net0"] });
  });

  test("resetPassword 留空時送 null", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { password: "x" }));
    await ResourcesService.resetPassword(105);
    const { url, init, body } = lastCall();
    expect(url).toContain("/api/v1/resources/105/credentials/reset-password");
    expect(init.method).toBe("POST");
    expect(body).toEqual({ password: null });
  });

  test.each([
    ["resetPassword", () => ResourcesService.resetPassword(105)],
    ["regenerateSshKey", () => ResourcesService.regenerateSshKey(105)],
    ["addAuthorizedKey", () => ResourcesService.addAuthorizedKey(105, "ssh-ed25519 AAAA test")],
    ["removeAuthorizedKey", () => ResourcesService.removeAuthorizedKey(105, "ssh-ed25519 AAAA test")],
  ])("%s 20 秒才回也不算逾時（後端可能要等重開機或容器內指令）", async (_name, call) => {
    await expectResolvesAfterDelay(call, 20_000);
  });

  test("resetPassword 一直不回應時在 120 秒丟逾時（早於代理的 130 秒上限）", async () => {
    vi.useFakeTimers();
    try {
      mockNeverResponding();
      const pending = ResourcesService.resetPassword(105);
      const assertion = expect(pending).rejects.toMatchObject({ status: 408, timeout: true });
      await vi.advanceTimersByTimeAsync(120_000);
      await assertion;
    } finally {
      vi.useRealTimers();
    }
  });

  test("removeAuthorizedKey 用 DELETE 帶 JSON body", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { authorized_keys: [] }));
    await ResourcesService.removeAuthorizedKey(105, "ssh-ed25519 AAAA test");
    const { url, init, body } = lastCall();
    expect(url).toContain("/api/v1/resources/105/credentials/authorized-keys");
    expect(init.method).toBe("DELETE");
    expect(body).toEqual({ public_key: "ssh-ed25519 AAAA test" });
  });

  test("addShare / removeShare / transferOwnership 的路徑與 body", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, {}));
    await ResourcesService.addShare(105, "friend@example.com");
    expect(lastCall().url).toContain("/api/v1/resources/105/shares");
    expect(lastCall().body).toEqual({ email: "friend@example.com" });

    await ResourcesService.removeShare(105, "share-1");
    expect(lastCall().url).toContain("/api/v1/resources/105/shares/share-1");
    expect(lastCall().init.method).toBe("DELETE");

    await ResourcesService.transferOwnership(105, "new@example.com", true);
    expect(lastCall().url).toContain("/api/v1/resources/105/transfer");
    expect(lastCall().body).toEqual({ email: "new@example.com", keep_access: true });
  });
});
