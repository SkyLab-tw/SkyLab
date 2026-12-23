// @vitest-environment happy-dom
import * as fc from "fast-check";
import { afterEach, describe, expect, it, vi } from "vitest";
import { wsBaseUrl } from "./wsUrl";

afterEach(() => {
  vi.unstubAllEnvs();
});

describe("wsBaseUrl properties", () => {
  it("keeps only the API host and maps https to wss, anything else to ws", async () => {
    await fc.assert(
      fc.property(
        fc.webUrl({ validSchemes: ["http", "https"], withQueryParameters: true, withFragments: true }),
        (apiUrl) => {
          vi.stubEnv("VITE_API_URL", apiUrl);
          const base = wsBaseUrl();
          const api = new URL(apiUrl);
          expect(base).toBe(`${api.protocol === "https:" ? "wss:" : "ws:"}//${api.host}`);
          /* 一定能再被解析成網址，且沒有路徑、查詢字串或片段 */
          const parsed = new URL(base);
          expect(parsed.host).toBe(api.host);
          expect(`${parsed.protocol}//${parsed.host}`).toBe(base);
        },
      ),
    );
  });

  it("is a fixed point: feeding the result back in (as http/https) gives the same host", async () => {
    await fc.assert(
      fc.property(fc.webUrl({ validSchemes: ["http", "https"] }), (apiUrl) => {
        vi.stubEnv("VITE_API_URL", apiUrl);
        const first = wsBaseUrl();
        vi.stubEnv("VITE_API_URL", first.replace(/^ws/, "http"));
        expect(wsBaseUrl()).toBe(first);
      }),
    );
  });
});
