// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import ResourcesPage from "./ResourcesPage";
import { withQueryClient } from "../../../queries/testing";

/**
 * 建立中佔位列：立即模式送出時後端把 start_at 設成送出當下，排進 worker 之前
 * provisioning_status 仍是 idle。曾因此一送出就顯示「超時 (0 分鐘)」，
 * 而且「到期日」欄放的是開始時間，看起來像機器馬上到期。
 * 審核中的申請不寫「開通中」小字（還沒核准，不會開通）；已核准、機器還在建的才寫。
 */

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
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "admin" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));

const NOW = new Date("2026-10-29T03:00:00Z");

let root;
let host;

async function flush() {
  await act(async () => {
    /* TanStack Query 以 macrotask 批次通知，先等一個 timer tick */
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

function approvedRequest(overrides) {
  return {
    id: "req-1",
    hostname: "admin-vm",
    resource_type: "vm",
    cores: 2,
    memory: 2048,
    status: "approved",
    vmid: null,
    provisioning_status: "idle",
    created_at: "2026-10-29T02:59:50Z",
    start_at: "2026-10-29T02:59:50Z",
    end_at: null,
    expiry_date: null,
    ...overrides,
  };
}

async function renderCreatingRow(request) {
  mocks.listRequests.mockResolvedValue({ data: [request] });
  await act(async () => { root.render(withQueryClient(<ResourcesPage />)); });
  await flush();
  return [...host.querySelectorAll("tr")].find((tr) => tr.textContent.includes(request.hostname));
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue([]);
  mocks.listMySessions.mockResolvedValue([]);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
});

describe("ResourcesPage creating row", () => {
  test("an immediate request that was just submitted is not shown as overdue", async () => {
    const row = await renderCreatingRow(approvedRequest());

    expect(row.textContent).not.toContain("CreatingRow.statusOverdue");
    expect(row.textContent).toContain("CreatingRow.statusScheduling");
  });

  test("a request still waiting long after its start time is shown as overdue", async () => {
    const row = await renderCreatingRow(approvedRequest({ start_at: "2026-10-29T02:30:00Z" }));

    expect(row.textContent).toContain("CreatingRow.statusOverdue");
  });

  test("the expiry column shows no end instead of the start time for an open-ended request", async () => {
    const row = await renderCreatingRow(approvedRequest());

    expect(row.textContent).toContain("ResourceRow.unlimited");
    expect(row.textContent).not.toContain("2026/10/29");
  });

  test("the expiry column shows the end of the requested window", async () => {
    const row = await renderCreatingRow(approvedRequest({ end_at: "2026-12-31T12:00:00Z" }));

    expect(row.textContent).toContain("2026/12/31");
    expect(row.textContent).not.toContain("2026/10/29");
  });

  test("a request still under review has no provisioning note; an approved one being built does", async () => {
    mocks.listRequests.mockResolvedValue({
      data: [
        { id: "r1", status: "pending", hostname: "wait-vm", resource_type: "vm", vmid: null },
        { id: "r2", status: "approved", provisioning_status: "running", hostname: "prov-vm", resource_type: "vm", vmid: null },
      ],
    });

    await act(async () => { root.render(withQueryClient(<ResourcesPage />)); });
    await flush();

    const rowOf = (name) => [...host.querySelectorAll("tr")].find((tr) => tr.textContent.includes(name));
    /* 審核中：狀態徽章是「審核中」，環境欄只有「資源申請」，沒有那行開通中的小字 */
    expect(rowOf("wait-vm").textContent).toContain("CreatingRow.statusPendingReview");
    expect(rowOf("wait-vm").textContent).toContain("CreatingRow.resourceRequestLabel");
    expect(rowOf("wait-vm").textContent).not.toContain("CreatingRow.creating");
    /* 開通中：小字照舊 */
    expect(rowOf("prov-vm").textContent).toContain("CreatingRow.statusProvisioning");
    expect(rowOf("prov-vm").textContent).toContain("CreatingRow.creating");
  });
  test("沒有 vmid 的開通失敗申請走機器列，不畫只能取消申請的建立中列", async () => {
    mocks.list.mockResolvedValue([{
      vmid: null,
      name: "failed-vm",
      type: "qemu",
      status: "failed",
      is_placeholder: true,
      request_id: "req-1",
      can_control: true,
      can_delete: true,
      machine_kind: "personal",
    }]);
    mocks.listRequests.mockResolvedValue({
      data: [approvedRequest({ hostname: "failed-vm", provisioning_status: "failed" })],
    });

    await act(async () => { root.render(withQueryClient(<ResourcesPage />)); });
    await flush();

    const rows = [...host.querySelectorAll("tr")].filter((tr) => tr.textContent.includes("failed-vm"));
    expect(rows).toHaveLength(1);
    expect(rows[0].textContent).toContain("ResourcesPage.statusFailed");
    expect(rows[0].textContent).not.toContain("CreatingRow.statusProvisionFailed");
    expect(rows[0].textContent).not.toContain("CreatingRow.cancelRequest");
    expect(rows[0].querySelector('button[aria-label="ResourceRow.moreActions"]')).toBeTruthy();
  });

  test("快速練習群組回收中：底下還沒建好的機器跟著顯示回收中，不寫開通中", async () => {
    mocks.list.mockResolvedValue([]);
    mocks.listRequests.mockResolvedValue({ data: [] });
    mocks.listMySessions.mockResolvedValue([{
      id: "s1",
      title: "n8n 與 AI 智慧自動化",
      status: "reclaiming",
      expiresAt: null,
      machines: [
        { id: "m1", requestId: "q1", vmid: null, name: "n8n", type: "lxc", os_info: "n8n", status: "provisioning", ip: null, node: "pve-01" },
        { id: "m2", requestId: "q2", vmid: null, name: "PostgreSQL", type: "lxc", os_info: "PostgreSQL", status: "provisioning", ip: null, node: "pve-01" },
      ],
    }]);

    await act(async () => { root.render(withQueryClient(<ResourcesPage />)); });
    await flush();

    const machineRows = [...host.querySelectorAll("tr")].filter((tr) => tr.textContent.includes("n8n") || tr.textContent.includes("PostgreSQL")).slice(-2);
    expect(machineRows).toHaveLength(2);
    for (const row of machineRows) {
      expect(row.textContent).toContain("ResourcesPage.statusReclaiming");
      expect(row.textContent).not.toContain("ResourcesPage.statusProvisioning");
      expect(row.textContent).not.toContain("EnvironmentMachineRow.creating");
    }
  });
});
