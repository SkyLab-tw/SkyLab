import { beforeEach, describe, expect, test, vi } from "vitest";

vi.mock("./api", () => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPut: vi.fn(),
}));

import { apiGet, apiPut } from "./api";
import { MiningIncidentsService } from "./miningIncidents";

beforeEach(() => {
  vi.clearAllMocks();
});

describe("MiningIncidentsService 豁免", () => {
  test("listExemptions 讀取目前的豁免名單", async () => {
    apiGet.mockResolvedValueOnce([{ vmid: 205, exempt: true }]);

    await expect(MiningIncidentsService.listExemptions()).resolves.toEqual([
      { vmid: 205, exempt: true },
    ]);
    expect(apiGet).toHaveBeenCalledWith("/api/v1/mining-incidents/exemptions");
  });

  test("setExemption 以 PUT 設定或解除某台機器的豁免", async () => {
    apiPut.mockResolvedValueOnce({ vmid: 205, exempt: false });

    await expect(MiningIncidentsService.setExemption(205, false)).resolves.toEqual({
      vmid: 205,
      exempt: false,
    });
    expect(apiPut).toHaveBeenCalledWith("/api/v1/mining-incidents/exemptions/205", {
      exempt: false,
    });
  });
});
