import { beforeEach, describe, expect, test, vi } from "vitest";
import { RecycleBinService } from "./recycleBin";

const jsonRes = (body = {}) => ({
  ok: true,
  status: 200,
  json: async () => body,
});

beforeEach(() => {
  vi.stubGlobal("localStorage", {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
  });
});

describe("RecycleBinService", () => {
  test("lists the recycle bin", async () => {
    const body = { items: [], retention_days: 30, can_see_all: false };
    const fetchMock = vi.fn().mockResolvedValue(jsonRes(body));
    vi.stubGlobal("fetch", fetchMock);

    await expect(RecycleBinService.list()).resolves.toEqual(body);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/recycle-bin$/);
    expect(init.method).toBe("GET");
  });

  test("restores and purges one item by kind and id", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonRes({ message: "ok" }));
    vi.stubGlobal("fetch", fetchMock);

    await RecycleBinService.restore("resource", 132);
    await RecycleBinService.purge("user_group", "6f1c2d3e-0000-4000-8000-000000000001");

    const [restoreUrl, restoreInit] = fetchMock.mock.calls[0];
    expect(restoreUrl).toMatch(/\/api\/v1\/recycle-bin\/resource\/132\/restore$/);
    expect(restoreInit.method).toBe("POST");

    const [purgeUrl, purgeInit] = fetchMock.mock.calls[1];
    expect(purgeUrl).toMatch(/\/api\/v1\/recycle-bin\/user_group\/6f1c2d3e-0000-4000-8000-000000000001$/);
    expect(purgeInit.method).toBe("DELETE");
  });
});
