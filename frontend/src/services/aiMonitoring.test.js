import { beforeEach, describe, expect, test, vi } from "vitest";

const { apiGetMock, apiGetBlobMock } = vi.hoisted(() => ({
  apiGetMock: vi.fn(),
  apiGetBlobMock: vi.fn(),
}));

vi.mock("./api", () => ({ apiGet: apiGetMock, apiGetBlob: apiGetBlobMock }));

import { AiMonitoringService } from "./aiMonitoring";

describe("AiMonitoringService", () => {
  beforeEach(() => {
    apiGetMock.mockReset();
    apiGetMock.mockResolvedValue({});
    apiGetBlobMock.mockReset();
    apiGetBlobMock.mockResolvedValue(new Blob(["id,model_name"]));
  });

  test("overview 傳送時間 bucket 與比較設定", async () => {
    await AiMonitoringService.overview({
      startDate: "2026-09-01T00:00:00.000Z",
      endDate: "2026-09-08T00:00:00.000Z",
      bucket: "hour",
      compare: true,
      source: "api_key",
      tz: "Asia/Taipei",
    });

    expect(apiGetMock).toHaveBeenCalledWith(
      "/api/v1/ai-api/monitoring/overview?start_date=2026-09-01T00%3A00%3A00.000Z&end_date=2026-09-08T00%3A00%3A00.000Z&bucket=hour&compare=true&source=api_key&tz=Asia%2FTaipei",
    );
  });

  test("overview 沒帶 tz 時用瀏覽器時區切日", async () => {
    await AiMonitoringService.overview({ bucket: "day" });

    const url = apiGetMock.mock.calls[0][0];
    expect(url).toMatch(/^\/api\/v1\/ai-api\/monitoring\/overview\?bucket=day&tz=[^&]+$/);
  });

  test("exportCsv 用 Blob 下載並帶上篩選條件", async () => {
    const blob = await AiMonitoringService.exportCsv({
      startDate: "2026-09-01T00:00:00.000Z",
      endDate: "2026-09-08T00:00:00.000Z",
      source: "all",
      status: "error",
      modelName: "Qwen/Qwen2.5-7B",
    });

    expect(apiGetBlobMock).toHaveBeenCalledWith(
      "/api/v1/ai-api/monitoring/export?start_date=2026-09-01T00%3A00%3A00.000Z&end_date=2026-09-08T00%3A00%3A00.000Z&source=all&status=error&model_name=Qwen%2FQwen2.5-7B",
    );
    expect(blob).toBeInstanceOf(Blob);
  });

  test("template 呼叫清單可以帶模型名稱篩選", async () => {
    await AiMonitoringService.listTemplateCalls({
      startDate: "2026-09-01T00:00:00.000Z",
      endDate: "2026-09-08T00:00:00.000Z",
      modelName: "Qwen/Qwen2.5-7B",
      limit: 100,
    });

    expect(apiGetMock).toHaveBeenCalledWith(
      "/api/v1/ai-api/monitoring/template-calls?start_date=2026-09-01T00%3A00%3A00.000Z&end_date=2026-09-08T00%3A00%3A00.000Z&model_name=Qwen%2FQwen2.5-7B&limit=100",
    );
  });

  test("runtime 使用管理員專用的觀測端點", async () => {
    await AiMonitoringService.runtime();

    expect(apiGetMock).toHaveBeenCalledWith(
      "/api/v1/ai-api/monitoring/litellm-runtime",
    );
  });

  test("使用者用量可以限定為申請金鑰呼叫", async () => {
    await AiMonitoringService.listUsersUsage({
      startDate: "2026-09-01T00:00:00.000Z",
      endDate: "2026-09-08T00:00:00.000Z",
      limit: 100,
      source: "api_key",
    });

    expect(apiGetMock).toHaveBeenCalledWith(
      "/api/v1/ai-api/monitoring/users?start_date=2026-09-01T00%3A00%3A00.000Z&end_date=2026-09-08T00%3A00%3A00.000Z&limit=100&source=api_key",
    );
  });
});
