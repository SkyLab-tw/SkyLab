import { afterEach, beforeAll, expect, test, vi } from "vitest";
import i18n from "../i18n";
import { fetchWithTimeout, readJsonBody } from "./fetchWithTimeout";

/* 與 locale_changes 提交的日文字串一致；locales/ja/services.json 補上後這段只是覆寫同值 */
const JA_TIMEOUT = "サーバーの応答がありません。しばらくしてから再度お試しください";
const JA_NETWORK_ERROR = "サーバーに接続できませんでした。ネットワーク接続を確認してから、もう一度お試しください。";

beforeAll(() => {
  i18n.addResources("ja", "services", {
    "api.requestTimeout": JA_TIMEOUT,
    "api.networkError": JA_NETWORK_ERROR,
  });
});

afterEach(async () => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  await i18n.changeLanguage("zh-TW");
});

test("逾時的錯誤訊息跟著介面語系，不是寫死的英文", async () => {
  await i18n.changeLanguage("ja");
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn((url, init) => new Promise((resolve, reject) => {
    init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
  })));

  const pending = fetchWithTimeout("/api/v1/slow", { method: "GET" }, 1000);
  const assertion = expect(pending).rejects.toMatchObject({
    status: 408,
    timeout: true,
    message: JA_TIMEOUT,
  });
  await vi.advanceTimersByTimeAsync(1000);
  await assertion;
});

test("斷網的 TypeError 轉成依語系的網路錯誤，不外洩瀏覽器的英文訊息", async () => {
  await i18n.changeLanguage("ja");
  const cause = new TypeError("Failed to fetch");
  vi.stubGlobal("fetch", vi.fn(() => Promise.reject(cause)));

  const error = await fetchWithTimeout("/api/v1/slow", { method: "GET" }, 1000).catch((e) => e);

  expect(error).toMatchObject({
    status: 0,
    networkError: true,
    message: JA_NETWORK_ERROR,
  });
  expect(error.message).not.toContain("Failed to fetch");
  expect(error.cause).toBe(cause);
});

test("讀 JSON body 時連線中斷的 TypeError 轉成網路錯誤，格式錯誤的 SyntaxError 照舊往外拋", async () => {
  const cause = new TypeError("network error");
  await expect(readJsonBody({ json: () => Promise.reject(cause) })).rejects.toMatchObject({
    status: 0,
    networkError: true,
    cause,
  });

  const syntaxError = new SyntaxError("invalid json");
  await expect(
    readJsonBody({ json: () => Promise.reject(syntaxError) }),
  ).rejects.toBe(syntaxError);
});

test("呼叫端取消仍是 cancelled，不當成逾時", async () => {
  vi.stubGlobal("fetch", vi.fn((url, init) => new Promise((resolve, reject) => {
    init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
  })));
  const controller = new AbortController();
  const pending = fetchWithTimeout("/api/v1/slow", { method: "GET", signal: controller.signal }, 1000);
  controller.abort();
  await expect(pending).rejects.toMatchObject({ status: 0, cancelled: true });
});
