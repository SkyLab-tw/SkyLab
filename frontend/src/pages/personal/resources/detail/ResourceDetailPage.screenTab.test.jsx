// @vitest-environment happy-dom
/**
 * 「畫面」分頁在詳情頁的位置與誰看得到，以及分頁寫進網址：
 * 重新整理或另開瀏覽器分頁要停在同一個分頁（畫面分頁尤其需要）。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import ResourceDetailPage from "./ResourceDetailPage";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  getSnapshotCapability: vi.fn(),
  getBackupCapability: vi.fn(),
  listForResource: vi.fn(),
  location: null,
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
vi.mock("./ScreenTab", () => ({ default: ({ vmid }) => <p data-testid="screen-tab" data-vmid={vmid} /> }));
vi.mock("./MonitoringTab", () => ({ default: () => <p data-testid="monitoring-tab" /> }));
vi.mock("./SpecificationsTab", () => ({ default: () => <p data-testid="specifications-tab" /> }));
vi.mock("./SnapshotsTab", () => ({ default: () => <p data-testid="snapshots-tab" /> }));
vi.mock("./BackupsTab", () => ({ default: () => <p data-testid="backups-tab" /> }));
vi.mock("./AuditLogsTab", () => ({ default: () => <p data-testid="audit-tab" /> }));
vi.mock("./AdvancedSettingsTab", () => ({ default: () => <p data-testid="advanced-tab" /> }));
vi.mock("./ResourceDetailGuideDemo", () => ({ default: ({ tab }) => <p data-testid={`guide-demo-${tab}`} /> }));

let host, root;

function LocationProbe() {
  mocks.location = useLocation();
  return null;
}

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage(path = "/my-resources/105") {
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={[path]}>
        <LocationProbe />
        <Routes>
          <Route path="/my-resources/:vmid" element={<ResourceDetailPage />} />
        </Routes>
      </MemoryRouter>,
      createTestQueryClient(),
    ));
  });
  await flush();
  await flush();
  await flush();
}

const tabKeys = () => [...host.querySelectorAll("[data-guide-tab]")].map((el) => el.dataset.guideTab);
const tabButton = (key) => host.querySelector(`[data-guide-tab="resource-${key}"]`);
const shown = (testId) => host.querySelector(`[data-testid="${testId}"]`) !== null;

async function clickTab(key) {
  await act(async () => tabButton(key).click());
  await flush();
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.location = null;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  mocks.get.mockResolvedValue({ access_role: "owner", can_manage: true, type: "lxc", status: "running" });
  mocks.getSnapshotCapability.mockResolvedValue({ available: true, reason: null });
  mocks.getBackupCapability.mockResolvedValue({ available: false, reason: "not_configured" });
  mocks.listForResource.mockResolvedValue({ count: 0 });
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

test("畫面分頁排在總覽後面", async () => {
  await renderPage();

  expect(tabKeys().slice(0, 3)).toEqual(["resource-overview", "resource-screen", "resource-monitoring"]);
});

test("被分享的使用者也有畫面分頁（可以用主控台，只是不能改設定）", async () => {
  mocks.get.mockResolvedValue({ access_role: "shared", can_manage: false, owner_email: "owner@example.edu" });

  await renderPage();

  expect(tabKeys()).toEqual(["resource-overview", "resource-screen", "resource-monitoring", "resource-advanced"]);
});

test("點分頁會把分頁寫進網址，回到總覽就拿掉", async () => {
  await renderPage();
  expect(mocks.location.search).toBe("");

  await clickTab("screen");
  expect(shown("screen-tab")).toBe(true);
  expect(mocks.location.search).toBe("?tab=screen");

  await clickTab("monitoring");
  expect(mocks.location.search).toBe("?tab=monitoring");

  await clickTab("overview");
  expect(shown("overview-tab")).toBe(true);
  expect(mocks.location.search).toBe("");
});

test("網址帶著分頁進來（重新整理、另開瀏覽器分頁）就直接開那個分頁", async () => {
  await renderPage("/my-resources/105?tab=screen");

  expect(shown("screen-tab")).toBe(true);
  expect(shown("overview-tab")).toBe(false);
  expect(host.querySelector('[data-testid="screen-tab"]').dataset.vmid).toBe("105");
});

test("網址上其他參數在切分頁時要留著", async () => {
  await renderPage("/my-resources/105?from=assistant");

  await clickTab("screen");

  expect(new URLSearchParams(mocks.location.search).get("from")).toBe("assistant");
  expect(new URLSearchParams(mocks.location.search).get("tab")).toBe("screen");
});

test("網址指到不存在或這台機器沒有的分頁時退回總覽", async () => {
  mocks.getSnapshotCapability.mockResolvedValue({ available: false, reason: "unsupported" });

  await renderPage("/my-resources/105?tab=snapshots");
  expect(shown("overview-tab")).toBe(true);

  await act(async () => root.unmount());
  root = createRoot(host);
  await renderPage("/my-resources/105?tab=nonsense");
  expect(shown("overview-tab")).toBe(true);
});

test("導覽示範頁也有畫面分頁", async () => {
  await renderPage("/my-resources/demo?tab=screen");

  expect(tabKeys()).toContain("resource-screen");
  expect(shown("guide-demo-screen")).toBe(true);
});
