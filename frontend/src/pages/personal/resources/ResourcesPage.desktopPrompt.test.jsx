// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";

/* 頁首下載鈕的提示卡只給偵測到的 Windows 桌機；偵測不出系統的桌機（Linux 等）兩顆鈕都列出但不跳卡；手機、平板裝不了，不放下載鈕 */

const mocks = vi.hoisted(() => ({
  platform: null,
  mobile: false,
  list: vi.fn(),
  listMySessions: vi.fn(),
  listRequests: vi.fn(),
  t: (key) => key,
}));

vi.mock("../../../services/desktopClient", () => ({
  getDesktopClientPlatform: () => mocks.platform,
  isMobileDevice: () => mocks.mobile,
  getDesktopClientDownloadUrl: (platform) => `https://example.test/${platform}`,
}));
vi.mock("../../../services/resources", () => ({
  ResourcesService: { list: mocks.list, get: vi.fn(), start: vi.fn() },
}));
vi.mock("../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: mocks.listMySessions } }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: { list: mocks.listRequests } }));
vi.mock("react-router-dom", () => ({ useNavigate: () => vi.fn() }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "student" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <header>{children}</header> }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));
vi.mock("./DesktopClientPrompt", () => ({
  default: ({ children }) => <span data-testid="desktop-prompt">{children}</span>,
}));

let root;
let host;

/* 整頁的模組第一次載入要先轉譯，整套測試並行時光這一步就可能超過單一測試的 5 秒上限，
   逾時的那次還會晚一步把畫面畫進下一個測試。先在這裡載入一次（不算在任何測試的時間裡），
   之後每個情境的重新載入只是重新執行 */
await import("./ResourcesPage");

/* desktopDownloads 在模組載入時就依平台算好，每個情境重新載入一次頁面模組 */
async function renderPage(platform, { mobile = false } = {}) {
  mocks.platform = platform;
  mocks.mobile = mobile;
  vi.resetModules();
  const { default: ResourcesPage } = await import("./ResourcesPage");
  await act(async () => { root.render(withQueryClient(<ResourcesPage />)); });
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

function downloadLinks() {
  return [...host.querySelectorAll("header a")].map((link) => link.getAttribute("href"));
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue([]);
  mocks.listMySessions.mockResolvedValue([]);
  mocks.listRequests.mockResolvedValue({ data: [] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("ResourcesPage 連線 App 提示卡", () => {
  test("偵測到 Windows：只列 Windows 下載鈕，並包上提示卡", async () => {
    await renderPage("windows");
    expect(downloadLinks()).toEqual(["https://example.test/windows"]);
    expect(host.querySelector('[data-testid="desktop-prompt"] a')?.getAttribute("href")).toBe("https://example.test/windows");
  });

  test("偵測不出系統的桌機（Linux 等）：兩顆下載鈕都列出，但不跳提示卡", async () => {
    await renderPage(null);
    expect(downloadLinks()).toEqual(["https://example.test/windows", "https://example.test/macos"]);
    expect(host.querySelector('[data-testid="desktop-prompt"]')).toBeNull();
  });

  test("macOS：只列 macOS 下載鈕，不跳提示卡", async () => {
    await renderPage("macos");
    expect(downloadLinks()).toEqual(["https://example.test/macos"]);
    expect(host.querySelector('[data-testid="desktop-prompt"]')).toBeNull();
  });

  test("手機、平板：裝不了桌面 App，不放下載鈕也不跳提示卡", async () => {
    await renderPage(null, { mobile: true });
    expect(downloadLinks()).toEqual([]);
    expect(host.querySelector('[data-testid="desktop-prompt"]')).toBeNull();
  });
});
