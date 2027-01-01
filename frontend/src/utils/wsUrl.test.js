// @vitest-environment happy-dom
import { afterEach, describe, expect, test, vi } from "vitest";
import { wsBaseUrl } from "./wsUrl";
import { wsBaseUrl as legacyWsBaseUrl } from "../hooks/useClassroomSocket";

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("wsBaseUrl", () => {
  test("https API 轉成 wss，只留 host", () => {
    vi.stubEnv("VITE_API_URL", "https://skylab.example.edu/api");
    expect(wsBaseUrl()).toBe("wss://skylab.example.edu");
  });

  test("http API 轉成 ws（含 port）", () => {
    vi.stubEnv("VITE_API_URL", "http://localhost:8000");
    expect(wsBaseUrl()).toBe("ws://localhost:8000");
  });

  test("舊的 hooks/useClassroomSocket 匯入路徑仍指向同一個函式", () => {
    expect(legacyWsBaseUrl).toBe(wsBaseUrl);
  });
});
