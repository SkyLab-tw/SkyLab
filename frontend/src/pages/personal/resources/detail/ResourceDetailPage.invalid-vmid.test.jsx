// @vitest-environment happy-dom
/**
 * 網址的機器編號不是正整數（例如開通中、還沒有 VMID 的機器組出 /my-resources/null）：
 * 不打 API、不畫分頁，直接顯示找不到，不能出現「#NaN」加一句通用錯誤。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import ResourceDetailPage from "./ResourceDetailPage";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  getSnapshotCapability: vi.fn(),
  getBackupCapability: vi.fn(),
  listForResource: vi.fn(),
}));
vi.mock("../../../../services/resources", () => ({
  ResourcesService: {
    get: mocks.get,
    getSnapshotCapability: mocks.getSnapshotCapability,
    getBackupCapability: mocks.getBackupCapability,
  },
}));
vi.mock("../../../../services/auditLogs", () => ({
  AuditLogsService: { listForResource: mocks.listForResource },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock("./OverviewTab", () => ({ default: () => <p data-testid="overview-tab" /> }));

let host, root;

async function renderPage(path) {
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/my-resources/:vmid" element={<ResourceDetailPage />} />
        </Routes>
      </MemoryRouter>,
      createTestQueryClient(),
    ));
  });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  mocks.get.mockResolvedValue({ access_role: "owner", can_manage: true, type: "qemu", status: "running" });
  mocks.getSnapshotCapability.mockResolvedValue({ available: true, reason: null });
  mocks.getBackupCapability.mockResolvedValue({ available: false, reason: "not_configured" });
  mocks.listForResource.mockResolvedValue({ count: 0 });
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

test.each(["null", "undefined", "NaN", "0", "-3", "101abc"])("編號 %s：顯示找不到、不打 API、不畫分頁", async (vmid) => {
  await renderPage(`/my-resources/${vmid}`);

  expect(host.textContent).toContain("Error.notFoundTitle");
  expect(host.textContent).not.toContain("#");
  expect(host.querySelector("[data-guide-tab]")).toBeNull();
  expect(mocks.get).not.toHaveBeenCalled();
  expect(mocks.getSnapshotCapability).not.toHaveBeenCalled();
  expect(mocks.listForResource).not.toHaveBeenCalled();
  /* 頁首的「返回列表」照樣在 */
  expect(host.textContent).toContain("ResourceDetailPage.backToList");
});

test("正常編號照常查詢並畫分頁", async () => {
  await renderPage("/my-resources/105");

  expect(mocks.get).toHaveBeenCalledWith(105);
  expect(host.textContent).toContain("#105");
  expect(host.querySelector("[data-guide-tab]")).not.toBeNull();
});
