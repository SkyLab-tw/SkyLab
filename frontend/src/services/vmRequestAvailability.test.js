/**
 * vmRequestAvailability.test.js
 * 驗證預覽可用時段帶的是瀏覽器的 IANA 時區，而不是寫死的 Asia/Taipei：
 * 月曆格子與送出的 start_at／end_at 都是以當地時區換算的，
 * 後端要以同一個時區分日，畫面上的顏色才和送出的區間對得上。
 */

import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const { apiPostMock } = vi.hoisted(() => ({ apiPostMock: vi.fn() }));

vi.mock("./api", () => ({
  apiPost: apiPostMock,
}));

import { VmRequestAvailabilityService } from "./vmRequestAvailability";

function stubTimeZone(timeZone) {
  const Original = Intl.DateTimeFormat;
  vi.spyOn(Intl, "DateTimeFormat").mockImplementation((...args) => {
    const fmt = new Original(...args);
    return { ...fmt, resolvedOptions: () => ({ ...fmt.resolvedOptions(), timeZone }) };
  });
}

beforeEach(() => {
  apiPostMock.mockReset();
  apiPostMock.mockResolvedValue({ days: [] });
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("VmRequestAvailabilityService.preview 時區", () => {
  test("帶上瀏覽器的時區，讓後端以當地日期分日", async () => {
    stubTimeZone("America/Los_Angeles");

    await VmRequestAvailabilityService.preview({ resource_type: "lxc", cores: 2, memory: 2048 });

    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/vm-requests/availability",
      {
        resource_type: "lxc",
        cores: 2,
        memory: 2048,
        days: 90,
        timezone: "America/Los_Angeles",
        detail: false,
      },
      {},
    );
  });

  test("呼叫端帶的 options（例如 AbortSignal）照舊傳給 apiPost", async () => {
    stubTimeZone("Asia/Tokyo");
    const controller = new AbortController();

    await VmRequestAvailabilityService.preview(
      { resource_type: "vm", cores: 4, memory: 4096 },
      { signal: controller.signal },
    );

    const [, body, options] = apiPostMock.mock.calls[0];
    expect(body.timezone).toBe("Asia/Tokyo");
    expect(options).toEqual({ signal: controller.signal });
  });
});
