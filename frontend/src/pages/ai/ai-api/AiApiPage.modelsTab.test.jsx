// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import AiApiPage from "./AiApiPage";

const mocks = vi.hoisted(() => ({
  listMyCredentials: vi.fn(),
  listMyRequests: vi.fn(),
  listModels: vi.fn(),
  copy: vi.fn(),
  t: (key, params) => (params?.name ? `${key}:${params.name}` : key),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/aiApi", () => ({
  AiApiService: {
    listMyCredentials: mocks.listMyCredentials,
    listMyRequests: mocks.listMyRequests,
    listModels: mocks.listModels,
  },
}));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: "student" } }) }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
/* 頁首只留 children：「申請金鑰」在頁首右側 */
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <div>{children}</div> }));

let root;
let host;
let client;

/* TanStack Query 的通知排在 setTimeout(0)：先等一個 timer tick 再等 microtask */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage() {
  await act(async () => root.render(withQueryClient(<AiApiPage />, client)));
  await flush();
}

async function openModelsTab() {
  const tab = host.querySelector('[role="tab"][data-guide-tab="models"]');
  await act(async () => tab.click());
  await flush();
  return tab;
}

const modelNames = () => [...host.querySelectorAll('[data-guide="ai-models-content"] code')].map((node) => node.textContent);

beforeEach(() => {
  vi.resetAllMocks();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  /* 還沒有金鑰、也沒申請過的學生：這個分頁就是要讓他在申請前看得到模型 */
  mocks.listMyCredentials.mockResolvedValue({ data: [] });
  mocks.listMyRequests.mockResolvedValue({ data: [] });
  mocks.copy.mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: mocks.copy } });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

describe("AI API 可用模型分頁", () => {
  test("沒有金鑰的學生也看得到模型清單，而且進分頁才查", async () => {
    mocks.listModels.mockResolvedValue({ data: [{ id: "llama-3.3-70b" }, { id: "qwen3-32b" }], count: 2 });
    await renderPage();
    expect(mocks.listModels).not.toHaveBeenCalled();

    const tab = await openModelsTab();

    expect(tab.getAttribute("aria-selected")).toBe("true");
    expect(mocks.listModels).toHaveBeenCalledTimes(1);
    expect(modelNames()).toEqual(["llama-3.3-70b", "qwen3-32b"]);
    /* 看完可以直接申請：頁首的「申請金鑰」還在 */
    expect(host.querySelector('[data-guide="ai-add-key"]')).not.toBeNull();
  });

  test("模型名稱照原樣顯示，複製到的也是原樣（要整串貼進程式的 model 欄位）", async () => {
    const id = "models--org--Jev-1.13";
    mocks.listModels.mockResolvedValue({ data: [{ id }], count: 1 });
    await renderPage();
    await openModelsTab();

    expect(modelNames()).toEqual([id]);
    await act(async () => host.querySelector(`[aria-label="AiApiPage.copyModelName:${id}"]`).click());

    expect(mocks.copy).toHaveBeenCalledWith(id);
    expect(mocks.toast.success).toHaveBeenCalledWith("AiApiPage.copiedSuccess");
  });

  test("查不到時顯示錯誤與重試，不寫成「沒有模型」；重試成功後列出清單", async () => {
    mocks.listModels.mockRejectedValueOnce(new Error("unavailable"));
    await renderPage();
    await openModelsTab();

    expect(host.textContent).not.toContain("AiApiPage.modelsEmptyTitle");
    const retry = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("Error.retry"));
    expect(retry).toBeDefined();

    mocks.listModels.mockResolvedValue({ data: [{ id: "qwen3-32b" }], count: 1 });
    await act(async () => retry.click());
    await flush();

    expect(modelNames()).toEqual(["qwen3-32b"]);
  });

  test("目錄是空的才顯示「目前沒有可用的模型」", async () => {
    mocks.listModels.mockResolvedValue({ data: [], count: 0 });
    await renderPage();
    await openModelsTab();

    expect(host.textContent).toContain("AiApiPage.modelsEmptyTitle");
    expect(host.querySelector('[data-guide="ai-models-content"] table')).toBeNull();
  });
});
