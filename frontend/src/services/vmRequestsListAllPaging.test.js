/**
 * vmRequestsListAllPaging.test.js
 * VmRequestsService.listAll 的第二個參數（分頁）要向後相容：
 * 只帶狀態的舊呼叫端（管理員儀表板）維持 limit=100，skip 只有非 0 才帶。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { VmRequestsService } from "./vmRequests";
import { fakeStorage, jsonRes } from "../testUtils";

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

describe("VmRequestsService.listAll 分頁參數", () => {
  test("status 為 all 或未給時不帶狀態篩選", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonRes(200, { data: [], count: 0 }))
      .mockResolvedValueOnce(jsonRes(200, { data: [], count: 0 }));

    await VmRequestsService.listAll("all");
    await VmRequestsService.listAll();

    for (const [url] of fetchMock.mock.calls) {
      expect(url).not.toContain("status=");
      expect(url).toContain("limit=100");
    }
  });
});
