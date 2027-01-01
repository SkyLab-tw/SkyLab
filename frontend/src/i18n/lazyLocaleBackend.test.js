import i18next from "i18next";
import { describe, expect, test } from "vitest";
import { LAZY_LOCALE_RETRY_OPTIONS, loadLazyLocale } from "./index";

function callLoadLazyLocale(load) {
  return new Promise((resolve) => {
    loadLazyLocale(load, (error, data) => resolve({ error, data }));
  });
}

describe("loadLazyLocale", () => {
  test("載入成功時回報模組的預設匯出", async () => {
    const { error, data } = await callLoadLazyLocale(async () => ({
      default: { greeting: "Hello" },
    }));
    expect(error).toBeNull();
    expect(data).toEqual({ greeting: "Hello" });
  });

  test("載入成功但沒有預設匯出時回報模組本身", async () => {
    const { error, data } = await callLoadLazyLocale(async () => ({ greeting: "Hello" }));
    expect(error).toBeNull();
    expect(data).toEqual({ greeting: "Hello" });
  });

  test("載入失敗時連同真值一起回報錯誤，讓 i18next 重試而非放棄該語言", async () => {
    const failure = new Error("chunk failed");
    const { error, data } = await callLoadLazyLocale(async () => {
      throw failure;
    });
    expect(error).toBe(failure);
    // Connector 只在錯誤與資料同時存在時重試；資料為 null 會把狀態記成 -1 之後不再載入
    expect(data).toBeTruthy();
    expect(data).not.toBeNull();
    expect(data).toEqual({});
  });
});

async function createInstanceWithLoader(loader, { lng = "zh-TW" } = {}) {
  const instance = i18next.createInstance();
  await instance
    .use({
      type: "backend",
      init() {},
      read(language, namespace, callback) {
        if (language === "zh-TW") {
          callback(null, {});
          return;
        }
        loadLazyLocale(loader, callback);
      },
    })
    .init({
      lng,
      fallbackLng: "zh-TW",
      supportedLngs: ["zh-TW", "en", "ja"],
      ns: ["common"],
      defaultNS: "common",
      partialBundledLanguages: true,
      resources: { "zh-TW": { common: { greeting: "你好" } } },
      ...LAZY_LOCALE_RETRY_OPTIONS,
    });
  return instance;
}

describe("lazyLocaleBackend 重試", () => {
  test("載入失敗幾次後成功時，i18next 會重試並用載入到的翻譯", async () => {
    let attempts = 0;
    const instance = await createInstanceWithLoader(() => {
      attempts += 1;
      if (attempts < 3) return Promise.reject(new Error("chunk failed"));
      return Promise.resolve({ default: { greeting: "Hello" } });
    });

    await instance.changeLanguage("en");

    expect(attempts).toBe(3);
    expect(instance.t("greeting")).toBe("Hello");
  });

  test("全部重試都失敗後，再選同一語言仍會重新載入", async () => {
    let shouldFail = true;
    let attempts = 0;
    const instance = await createInstanceWithLoader(() => {
      attempts += 1;
      if (shouldFail) return Promise.reject(new Error("chunk failed"));
      return Promise.resolve({ default: { greeting: "Hello" } });
    });

    await instance.changeLanguage("en");
    expect(attempts).toBe(3);
    expect(instance.t("greeting")).toBe("你好");

    shouldFail = false;
    await instance.changeLanguage("en");

    expect(attempts).toBe(4);
    expect(instance.t("greeting")).toBe("Hello");
  });

  test("重試選項維持在短等待範圍內，避免載不到時長時間白畫面", () => {
    expect(LAZY_LOCALE_RETRY_OPTIONS).toEqual({ maxRetries: 2, retryTimeout: 300 });
  });

  test("初始語言載入一直失敗時，init 2 秒內完成且文字退回預設語言", async () => {
    let attempts = 0;
    const start = performance.now();
    const instance = await createInstanceWithLoader(
      () => {
        attempts += 1;
        return Promise.reject(new Error("chunk failed"));
      },
      { lng: "en" },
    );
    const elapsed = performance.now() - start;

    // 1 次嘗試＋2 次重試（等 300＋600 毫秒），不該等到 i18next 預設值的約 10.9 秒
    expect(attempts).toBe(3);
    expect(elapsed).toBeLessThan(2000);
    expect(instance.t("greeting")).toBe("你好");
  });
});
