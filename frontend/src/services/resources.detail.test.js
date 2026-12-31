/**
 * resources.detail.test.js
 * 驗證 ResourcesService 詳情端點的 URL 組裝與 body。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { PVE_TASK_TIMEOUT_MS, ResourcesService } from "./resources";

/** 假 localStorage */
function fakeStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

/** 模擬 fetch Response */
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

describe("ResourcesService 詳情端點", () => {
  test("getStats 組出 RRD 路徑與 timeframe", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { timeframe: "day", data: [] }));

    await ResourcesService.getStats(105, "day");

    const [url] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/resources/105/stats?timeframe=day");
  });

  test("getSnapshotCapability 以 GET 查詢這台機器能否使用快照", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonRes(200, { available: false, reason: "unsupported" }),
    );

    const result = await ResourcesService.getSnapshotCapability(105);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/resources/105/snapshot-capability");
    expect(init?.method ?? "GET").toBe("GET");
    expect(result).toEqual({ available: false, reason: "unsupported" });
  });

  test("createSnapshot 以 POST 送出快照參數", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { success: true }));

    await ResourcesService.createSnapshot(105, {
      snapname: "before-upgrade",
      description: "升級前",
      vmstate: false,
    });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/resources/105/snapshots");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({
      snapname: "before-upgrade",
      description: "升級前",
      vmstate: false,
    });
  });

  test("getBackupCapability 以 GET 查詢這台機器能否使用備份", async () => {
    const body = { available: true, reason: null, requires_shutdown: true, max_count: 2 };
    fetchMock.mockResolvedValueOnce(jsonRes(200, body));

    const result = await ResourcesService.getBackupCapability(105);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/resources/105/backup-capability");
    expect(init?.method ?? "GET").toBe("GET");
    expect(result).toEqual(body);
  });

  test("listBackups 以 GET 取得備份清單", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, []));

    await ResourcesService.listBackups(105);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/resources\/105\/backups$/);
    expect(init?.method ?? "GET").toBe("GET");
  });

  test("createBackup 以 POST 送出描述", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(202, { message: "ok", task_id: "t1" }));

    const result = await ResourcesService.createBackup(105, { description: "升級前" });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/resources\/105\/backups$/);
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ description: "升級前" });
    expect(result.task_id).toBe("t1");
  });

  test("restoreBackup 以 POST 送出 volid", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(202, { message: "ok", task_id: "t2" }));

    await ResourcesService.restoreBackup(105, "pbs:backup/ct/105/2026-09-20T00:00:00Z");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/resources/105/backups/restore");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ volid: "pbs:backup/ct/105/2026-09-20T00:00:00Z" });
  });

  test("deleteBackup 以 DELETE 送出，volid 放在編碼過的 query", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { message: "ok" }));

    await ResourcesService.deleteBackup(105, "pbs:backup/ct/105/2026-09-20T00:00:00Z");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(
      "/api/v1/resources/105/backups?volid=pbs%3Abackup%2Fct%2F105%2F2026-09-20T00%3A00%3A00Z",
    );
    expect(init.method).toBe("DELETE");
  });

  test("updateSpecDirect 以 PUT 送出規格", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, {}));

    await ResourcesService.updateSpecDirect(105, { cores: 4, memory: 8192, requested_disk: 50 });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/resources/105/spec/direct");
    expect(init.method).toBe("PUT");
  });

  test("updateExpiryDirect 以 PUT 送出到期日與管理員的時區，無期限要明確送 null", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, { vmid: 105, expiry_date: null }));

    await ResourcesService.updateExpiryDirect(105, { expiry_date: null, timezone: "Asia/Taipei" });
    await ResourcesService.updateExpiryDirect(105, { expiry_date: "2027-06-30", timezone: "Asia/Taipei" });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/resources/105/expiry/direct");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body)).toEqual({ expiry_date: null, timezone: "Asia/Taipei" });
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ expiry_date: "2027-06-30", timezone: "Asia/Taipei" });
  });

  test("getGpus／getGpuOptions／setGpus 打對的端點", async () => {
    const accepted = {
      message: "ok",
      task_id: "spec-apply-abc",
      request: { id: "abc", change_type: "gpu", direct: true },
    };
    fetchMock
      .mockResolvedValueOnce(jsonRes(200, { data: [], node: "pve-a", adjustable: true, locked_reason: null }))
      .mockResolvedValueOnce(jsonRes(200, { data: [], current_node: "pve-a" }))
      .mockResolvedValueOnce(jsonRes(200, { data: [], current_node: "pve-a" }))
      .mockResolvedValueOnce(jsonRes(202, accepted));

    await ResourcesService.getGpus(150);
    await ResourcesService.getGpuOptions(150, { mode: "add" });
    await ResourcesService.getGpuOptions(150);
    const result = await ResourcesService.setGpus(
      150,
      [{ mapping_id: "gpu0", mdev_profile: null }],
      [{ mapping_id: "gpu1", mdev_profile: "nvidia-4" }],
    );

    const [gpusUrl, gpusInit] = fetchMock.mock.calls[0];
    expect(gpusUrl).toMatch(/\/api\/v1\/resources\/150\/gpus$/);
    expect(gpusInit.method).toBe("GET");
    expect(fetchMock.mock.calls[1][0]).toMatch(/\/api\/v1\/resources\/150\/gpu-options\?mode=add$/);
    /* 沒給 mode 時不帶查詢字串，由後端用預設的 replace */
    expect(fetchMock.mock.calls[2][0]).toMatch(/\/api\/v1\/resources\/150\/gpu-options$/);
    const [putUrl, putInit] = fetchMock.mock.calls[3];
    expect(putUrl).toMatch(/\/api\/v1\/resources\/150\/gpus$/);
    expect(putInit.method).toBe("PUT");
    /* expected：畫面上的那份清單，後端拿它和 PVE 現況比對，不同就 409 */
    expect(JSON.parse(putInit.body)).toEqual({
      gpus: [{ mapping_id: "gpu0", mdev_profile: null }],
      expected: [{ mapping_id: "gpu1", mdev_profile: "nvidia-4" }],
    });
    /* 202 的回應原樣交回 */
    expect(result).toEqual(accepted);
  });

  test.each([
    ["start", () => ResourcesService.start(105)],
    ["stop", () => ResourcesService.stop(105)],
    ["shutdown", () => ResourcesService.shutdown(105)],
    ["reboot", () => ResourcesService.reboot(105)],
    ["reset", () => ResourcesService.reset(105)],
    ["createSnapshot", () => ResourcesService.createSnapshot(105, { snapname: "s1", description: "", vmstate: false })],
    ["deleteSnapshot", () => ResourcesService.deleteSnapshot(105, "s1")],
    ["rollbackSnapshot", () => ResourcesService.rollbackSnapshot(105, "s1")],
    ["createInitSnapshot", () => ResourcesService.createInitSnapshot(105)],
    ["updateSpecDirect", () => ResourcesService.updateSpecDirect(105, { cores: 4, memory: 8192 })],
  ])("%s 20 秒才回也不算逾時（後端要等 PVE 任務結束）", async (_name, call) => {
    expect(PVE_TASK_TIMEOUT_MS).toBe(120_000);
    await expectResolvesAfterDelay(call, 20_000);
  });

  test("逐台 sessionStatus 已移除，改用批次的 mySessionStatuses", () => {
    expect(ResourcesService.sessionStatus).toBeUndefined();
  });

  test("mySessionStatuses 一次取回本人所有機器的 session 狀態", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, [{ vmid: 105, should_warn: true }]));

    const result = await ResourcesService.mySessionStatuses();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/resources/my/session-status");
    expect(init?.method ?? "GET").toBe("GET");
    expect(result).toEqual([{ vmid: 105, should_warn: true }]);
  });
});
