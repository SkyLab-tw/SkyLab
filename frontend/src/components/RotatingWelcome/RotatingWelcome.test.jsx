// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

// 模擬 lazyLocaleBackend：只有已載入的語言能取到自己的翻譯，
// 未載入的語言會像 fallbackLng 一樣退回繁體中文；loadLanguages 需測試手動放行才算載入完。
const fake = vi.hoisted(() => {
  const state = {
    language: "zh-TW",
    loaded: new Set(["zh-TW|login"]),
    loadCalls: [],
    pending: [],
  };
  const texts = {
    "zh-TW": "歡迎使用 SkyLab",
    en: "Welcome to SkyLab",
    ja: "SkyLab へようこそ",
  };
  const i18n = {
    get language() {
      return state.language;
    },
    getFixedT(lang, ns) {
      return () => (state.loaded.has(`${lang}|${ns}`) ? texts[lang] : texts["zh-TW"]);
    },
    hasResourceBundle(lang, ns) {
      return state.loaded.has(`${lang}|${ns}`);
    },
    loadLanguages(lngs) {
      state.loadCalls.push([...lngs]);
      return new Promise((resolve) => {
        state.pending.push(() => {
          lngs.forEach((lng) => state.loaded.add(`${lng}|login`));
          resolve();
        });
      });
    },
  };
  return { state, texts, i18n };
});

vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({
    t: () => (fake.state.loaded.has(`${fake.state.language}|login`) ? fake.texts[fake.state.language] : fake.texts["zh-TW"]),
    i18n: fake.i18n,
  }),
}));

import RotatingWelcome from "./RotatingWelcome";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  vi.useFakeTimers();
  fake.state.language = "zh-TW";
  fake.state.loaded = new Set(["zh-TW|login"]);
  fake.state.loadCalls = [];
  fake.state.pending = [];
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
});

const shown = () => host.querySelector("span[lang]");

async function renderWelcome() {
  await act(async () => {
    root.render(<RotatingWelcome i18nKey="OnboardingPage.welcomeTitle" />);
  });
}

async function advance(ms) {
  await act(async () => {
    vi.advanceTimersByTime(ms);
  });
}

async function finishLoading() {
  await act(async () => {
    fake.state.pending.splice(0).forEach((resolvePending) => resolvePending());
    await Promise.resolve();
    await Promise.resolve();
  });
}

test("尚未載入的語言不進輪播，載入完成後依序顯示三種語言", async () => {
  await renderWelcome();

  expect(fake.state.loadCalls).toEqual([["en", "ja"]]);
  expect(shown().getAttribute("lang")).toBe("zh-TW");
  expect(shown().textContent).toBe("歡迎使用 SkyLab");

  // 載入完成前輪播只有已載入的語言，轉幾圈都還是中文，不會重複顯示退回來的中文
  await advance(2500 * 2);
  expect(shown().getAttribute("lang")).toBe("zh-TW");
  expect(shown().textContent).toBe("歡迎使用 SkyLab");

  await finishLoading();
  expect(shown().getAttribute("lang")).toBe("zh-TW");

  await advance(2500);
  expect(shown().getAttribute("lang")).toBe("en");
  expect(shown().textContent).toBe("Welcome to SkyLab");

  await advance(2500);
  expect(shown().getAttribute("lang")).toBe("ja");
  expect(shown().textContent).toBe("SkyLab へようこそ");

  await advance(2500);
  expect(shown().getAttribute("lang")).toBe("zh-TW");
  expect(shown().textContent).toBe("歡迎使用 SkyLab");
});

test("目前是英文時只載入缺的日文，並從英文開始輪播", async () => {
  fake.state.language = "en";
  fake.state.loaded = new Set(["zh-TW|login", "en|login"]);

  await renderWelcome();

  expect(fake.state.loadCalls).toEqual([["ja"]]);
  expect(shown().getAttribute("lang")).toBe("en");
  expect(shown().textContent).toBe("Welcome to SkyLab");

  await advance(2500);
  expect(shown().getAttribute("lang")).toBe("zh-TW");
  expect(shown().textContent).toBe("歡迎使用 SkyLab");

  await finishLoading();
  await advance(2500);
  expect(shown().getAttribute("lang")).toBe("en");
  expect(shown().textContent).toBe("Welcome to SkyLab");

  await advance(2500);
  expect(shown().getAttribute("lang")).toBe("ja");
  expect(shown().textContent).toBe("SkyLab へようこそ");
});

describe("RotatingWelcome React Compiler", () => {
  test("RotatingWelcome 可被 React Compiler 編譯，不被整個略過", async () => {
    const fs = await import("node:fs");
    const path = await import("node:path");
    const { fileURLToPath } = await import("node:url");
    const babelModule = await import("@babel/core");
    const compilerModule = await import("babel-plugin-react-compiler");
    const transformSync = babelModule.transformSync ?? babelModule.default?.transformSync;
    const reactCompiler = compilerModule.default ?? compilerModule;
    const sourcePath = path.join(path.dirname(fileURLToPath(import.meta.url)), "RotatingWelcome.jsx");
    const events = [];
    const logger = { logEvent: (_filename, event) => { events.push(event); } };
    transformSync(fs.readFileSync(sourcePath, "utf8"), {
      filename: "RotatingWelcome.jsx",
      plugins: [[reactCompiler, { logger }]],
      parserOpts: { plugins: ["jsx"] },
      configFile: false,
      babelrc: false,
    });
    expect(events.some((event) => event.kind === "CompileSuccess" && event.fnName === "RotatingWelcome")).toBe(true);
  }, 30_000);
});
