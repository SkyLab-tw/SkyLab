/**
 * vmRequests.test.js
 * 驗證 VmRequestsService 的 URL 組裝。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { VmRequestsService } from "./vmRequests";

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

describe("VmRequestsService", () => {
  test("advise 以 POST 送出工作負載欄位", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonRes(200, { resource_type: "lxc", confidence: "high", reasons: [] }),
    );

    await VmRequestsService.advise({ reason: "跑 nginx 網站", cores: 2, memory: 2048 });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/vm-requests/advise");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({
      reason: "跑 nginx 網站",
      cores: 2,
      memory: 2048,
    });
  });

  test("listAll 的 limit 小於一頁時只打一次且照送", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { data: [], count: 0 }));

    await VmRequestsService.listAll("pending", { limit: 1 });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url] = fetchMock.mock.calls[0];
    const params = new URL(url, "http://x").searchParams;
    expect(params.get("status")).toBe("pending");
    expect(params.get("limit")).toBe("1");
    expect(params.get("skip")).toBeNull();
  });

  test("list 預設抓全部：超過一頁時用 skip 分頁補齊，較舊的申請不會漏掉", async () => {
    const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ id: `r${from + i}` }));
    fetchMock
      .mockResolvedValueOnce(jsonRes(200, { data: rows(0, 100), count: 150 }))
      .mockResolvedValueOnce(jsonRes(200, { data: rows(100, 50), count: 150 }));

    const res = await VmRequestsService.list();

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const firstParams = new URL(fetchMock.mock.calls[0][0], "http://x").searchParams;
    expect(fetchMock.mock.calls[0][0]).toContain("/api/v1/vm-requests/my");
    expect(firstParams.get("limit")).toBe("100");
    expect(firstParams.get("skip")).toBeNull();
    const secondParams = new URL(fetchMock.mock.calls[1][0], "http://x").searchParams;
    expect(secondParams.get("limit")).toBe("100");
    expect(secondParams.get("skip")).toBe("100");
    expect(res.data).toHaveLength(150);
    expect(res.data[149].id).toBe("r149");
    expect(res.count).toBe(150);
  });

  test("list 總數在一頁內時只打一次", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonRes(200, { data: [{ id: "r0" }, { id: "r1" }], count: 2 }),
    );

    const res = await VmRequestsService.list();

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const params = new URL(fetchMock.mock.calls[0][0], "http://x").searchParams;
    expect(params.get("limit")).toBe("100");
    expect(params.get("skip")).toBeNull();
    expect(res.data.map((row) => row.id)).toEqual(["r0", "r1"]);
    expect(res.count).toBe(2);
  });

  test("list 呼叫端帶較小 limit 時只打一次且照送", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { data: [], count: 0 }));

    await VmRequestsService.list({ limit: 5 });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const params = new URL(fetchMock.mock.calls[0][0], "http://x").searchParams;
    expect(params.get("limit")).toBe("5");
    expect(params.get("skip")).toBeNull();
  });

  test("listAll 的 limit 超過後端上限 100 時用 skip 分頁補齊，較舊的待審件不會漏掉", async () => {
    const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ id: `r${from + i}` }));
    fetchMock
      .mockResolvedValueOnce(jsonRes(200, { data: rows(0, 100), count: 150 }))
      .mockResolvedValueOnce(jsonRes(200, { data: rows(100, 50), count: 150 }));

    const res = await VmRequestsService.listAll("pending", { limit: 1000 });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const firstParams = new URL(fetchMock.mock.calls[0][0], "http://x").searchParams;
    expect(firstParams.get("limit")).toBe("100");
    expect(firstParams.get("skip")).toBeNull();
    const secondParams = new URL(fetchMock.mock.calls[1][0], "http://x").searchParams;
    expect(secondParams.get("limit")).toBe("100");
    expect(secondParams.get("skip")).toBe("100");
    expect(res.data).toHaveLength(150);
    expect(res.count).toBe(150);
  });

  test("create 打到 /api/v1/vm-requests/ 並帶 requested_mode", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, {}));

    await VmRequestsService.create({ resource_type: "vm", requested_mode: "auto" });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/vm-requests/");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({
      resource_type: "vm",
      requested_mode: "auto",
    });
  });
});
