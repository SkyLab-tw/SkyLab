// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const state = vi.hoisted(() => ({ language: "zh-TW" }));

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key) => key, i18n: { language: state.language } }),
}));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  vi.resetModules();
  vi.stubEnv("VITE_GOOGLE_CLIENT_ID", "test-client-id");
  delete window.google;
  document.getElementById("google-identity-services")?.remove();
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  delete window.google;
  document.getElementById("google-identity-services")?.remove();
  vi.unstubAllEnvs();
});

async function loadComponent() {
  const { default: GoogleSignIn } = await import("./GoogleSignIn");
  return GoogleSignIn;
}

function placeScript() {
  // 不設 src：只等元件掛上 load/error 監聽器，測試自己決定何時失敗
  const script = document.createElement("script");
  script.id = "google-identity-services";
  document.head.appendChild(script);
  return script;
}

test("script 載入失敗後清掉快取與標籤，重新掛載會再等一次載入結果", async () => {
  const GoogleSignIn = await loadComponent();
  const onError = vi.fn();
  const onCredential = vi.fn();

  const firstScript = placeScript();
  await act(async () => root.render(<GoogleSignIn onCredential={onCredential} onError={onError} />));
  expect(onError).not.toHaveBeenCalled();

  await act(async () => {
    firstScript.dispatchEvent(new Event("error"));
  });
  expect(onError).toHaveBeenCalledWith("Error.generic");
  expect(document.getElementById("google-identity-services")).toBeNull();

  // 重新掛載：若還留著被拒絕的 promise，會立刻再報一次錯；修好後要等新標籤的結果
  await act(async () => root.unmount());
  root = createRoot(host);
  const secondScript = placeScript();
  await act(async () => root.render(<GoogleSignIn onCredential={onCredential} onError={onError} />));
  expect(onError).toHaveBeenCalledTimes(1);
  expect(secondScript.isConnected).toBe(true);

  await act(async () => {
    secondScript.dispatchEvent(new Event("error"));
  });
  expect(onError).toHaveBeenCalledTimes(2);
  expect(document.getElementById("google-identity-services")).toBeNull();
});

test.each([
  ["zh-TW", "zh_TW"],
  ["en", "en"],
  ["ja", "ja"],
])("按鈕帶上介面語言 %s 對應的 locale %s", async (language, expectedLocale) => {
  state.language = language;
  const renderButton = vi.fn();
  window.google = {
    accounts: { id: { initialize: vi.fn(), renderButton } },
  };
  const GoogleSignIn = await loadComponent();

  await act(async () => root.render(<GoogleSignIn onCredential={vi.fn()} onError={vi.fn()} />));
  await act(async () => {});

  expect(renderButton).toHaveBeenCalledWith(expect.anything(), expect.objectContaining({ locale: expectedLocale }));
});
