// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import ResourcesPage from "./ResourcesPage";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listMySessions: vi.fn(),
  listRequests: vi.fn(),
  t: (key) => key,
}));

vi.mock("../../../services/resources", () => ({ ResourcesService: { list: mocks.list } }));
vi.mock("../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: mocks.listMySessions } }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: { list: mocks.listRequests } }));
vi.mock("react-router-dom", () => ({ useNavigate: () => vi.fn() }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "teacher" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({
  default: ({ kind, plain }) => <span data-kind={kind} data-plain={plain ? "true" : "false"} />,
}));

let root;
let host;
let client;
const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<ResourcesPage />, client)); });
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const rowNamed = (name) => [...host.querySelectorAll("tbody tr")]
  .find((tr) => tr.querySelector('td:first-child [data-guide="resource-open-detail"]')?.textContent === name);

async function openMenuFor(name) {
  const row = rowNamed(name);
  expect(row).toBeTruthy();
  const menuButton = row.querySelector('button[aria-label="ResourceRow.moreActions"]');
  expect(menuButton).toBeTruthy();
  await act(async () => {
    menuButton.click();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  window.localStorage.clear();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.t = (key) => key;
  mocks.listMySessions.mockResolvedValue([]);
  mocks.listRequests.mockResolvedValue({ data: [] });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, get: () => 320 });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
});

describe("ResourcesPage 轉成範本選單", () => {
  test("個人機器有「轉成範本」動作", async () => {
    mocks.list.mockResolvedValue([
      { vmid: 101, name: "mine", type: "qemu", status: "running", request_id: "r101", machine_kind: "personal" },
    ]);
    await renderPage();
    await openMenuFor("mine");
    expect(document.body.textContent).toContain("PowerMenu.convertTemplate");
  });

  /* 快速練習的機器由練習整組回收，單台轉成範本會讓練習少一台 */
  test("快速練習機沒有「轉成範本」動作", async () => {
    mocks.list.mockResolvedValue([
      { vmid: 301, name: "practice", type: "qemu", status: "running", request_id: "r301", machine_kind: "quick_practice" },
    ]);
    await renderPage();
    await openMenuFor("practice");
    expect(document.body.textContent).not.toContain("PowerMenu.convertTemplate");
  });
});
