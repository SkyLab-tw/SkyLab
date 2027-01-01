/**
 * pendingResources.test.js
 * 驗證「我的資源」建立中 placeholder 的判斷：
 * 已消耗（機器被刪除／轉範本）的 approved 申請單即使 vmid 為空也不是建立中。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";

vi.mock("./vmRequests", () => ({
  VmRequestsService: { list: vi.fn(), cancel: vi.fn() },
}));

import { isConsumedRequest, isCreatingRequest, pendingSignature } from "./pendingResources";

const DELETED = "Resource deleted by user";

beforeEach(() => {
  vi.clearAllMocks();
});

describe("isCreatingRequest", () => {
  test("已刪除機器的申請單即使 vmid 被清空也不是建立中（test-123 案例）", () => {
    const consumed = {
      status: "approved",
      vmid: null,
      provisioning_status: "failed",
      provisioning_error: DELETED,
      review_comment: DELETED,
      resource_warning: DELETED,
    };
    expect(isCreatingRequest(consumed)).toBe(false);
  });

  test("其他終態不是建立中", () => {
    for (const status of ["rejected", "cancelled", "expired"]) {
      expect(isCreatingRequest({ status, vmid: null })).toBe(false);
    }
  });
});

describe("isConsumedRequest", () => {
  test("審核人留的一般備註不算已消耗", () => {
    expect(isConsumedRequest({ review_comment: "OK，已核准" })).toBe(false);
    expect(isConsumedRequest({ provisioning_error: "clone failed: timeout" })).toBe(false);
    expect(isConsumedRequest({})).toBe(false);
    expect(isConsumedRequest(null)).toBe(false);
  });
});

describe("pendingSignature", () => {
  test("同一組申請不論順序簽章相同", () => {
    const a = { id: "1", status: "approved", vmid: null, provisioning_status: "running" };
    const b = { id: "2", status: "pending", vmid: null, provisioning_status: null };
    expect(pendingSignature([a, b])).toBe(pendingSignature([b, a]));
  });

  test("階段變化會改變簽章", () => {
    const before = [{ id: "1", status: "approved", vmid: null, provisioning_status: "running" }];
    const after = [{ id: "1", status: "approved", vmid: 480, provisioning_status: "completed" }];
    expect(pendingSignature(before)).not.toBe(pendingSignature(after));
  });
});
