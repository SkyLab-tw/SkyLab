// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import ResourcesPage from "./ResourcesPage";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

/**
 * 機器名稱要能用鍵盤點進詳情頁；整組開關機只送給狀態對得上的機器，
 * 已在目標狀態的不送去後端撞錯（避免不實的「部分失敗」）。
 */

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  batchActionInChunks: vi.fn(),
  listMySessions: vi.fn(),
  listRequests: vi.fn(),
  buildEnvironmentGroups: vi.fn(),
  navigate: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
  t: (key) => key,
}));

vi.mock("../../../services/resources", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    ResourcesService: { list: mocks.list, batchActionInChunks: mocks.batchActionInChunks },
  };
});
vi.mock("../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: mocks.listMySessions } }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: { list: mocks.listRequests } }));
vi.mock("../../../utils/environmentGroups", () => ({
  buildEnvironmentGroups: mocks.buildEnvironmentGroups,
  groupedResourceKeys: (groups = []) => ({
    requestIds: new Set(groups.flatMap((g) => g.machines.map((m) => String(m.requestId)))),
    vmids: new Set(groups.flatMap((g) => g.machines.map((m) => m.vmid))),
  }),
}));
vi.mock("react-router-dom", () => ({ useNavigate: () => mocks.navigate }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "student" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));
vi.mock("../../../components/PowerMenu/PowerMenu", () => ({
  default: ({ items = [], onControl }) => (
    <div>
      {items.map((item) => (
        <button key={item.action} type="button" data-action={item.action} disabled={item.disabled} onClick={() => onControl(item.action)}>
          {item.label}
        </button>
      ))}
    </div>
  ),
}));
vi.mock("./TerminalDialog", () => ({ default: () => null }));
vi.mock("./VncDialog", () => ({ default: () => null }));

let root;
let host;
let client;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<ResourcesPage />, client)); });
  await flush();
}

function rowOf(text) {
  return [...host.querySelectorAll("tr")].find((tr) => tr.textContent.includes(text));
}

function groupWith(machines) {
  return [{
    id: "course-a",
    kind: "course",
    title: "課程 A",
    status: "active",
    timingLabel: "—",
    nodeLabel: "pve1",
    machines,
  }];
}

const machine = (vmid, status) => ({
  id: `m-${vmid}`,
  name: `machine-${vmid}`,
  vmid,
  requestId: vmid,
  status,
  os: "Ubuntu",
  resource: { vmid, can_control: true },
});

async function openGroupMenu() {
  const menuButton = rowOf("課程 A").querySelector('button[aria-label="EnvironmentGroupRows.groupPowerTitle"]');
  await act(async () => { menuButton.click(); });
  await flush();
}

beforeEach(() => {
  vi.resetAllMocks();
  window.localStorage.clear();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue([]);
  mocks.listMySessions.mockResolvedValue([]);
  mocks.listRequests.mockResolvedValue({ data: [] });
  mocks.buildEnvironmentGroups.mockReturnValue([]);
  mocks.batchActionInChunks.mockResolvedValue({ succeeded: 1, failed: 0 });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  window.localStorage.clear();
});

describe("ResourcesPage detail navigation by keyboard", () => {
  test("a single machine name is a button that opens its detail page", async () => {
    mocks.list.mockResolvedValue([
      { vmid: 101, name: "web-01", type: "qemu", status: "running", request_id: 1 },
    ]);
    await renderPage();

    const nameButton = host.querySelector('button[data-guide="resource-open-detail"]');
    expect(nameButton).toBeTruthy();
    expect(nameButton.textContent).toBe("web-01");
    await act(async () => { nameButton.click(); });
    expect(mocks.navigate).toHaveBeenCalledWith("/my-resources/101");
  });

  test("an environment machine name is a button that opens its detail page", async () => {
    mocks.buildEnvironmentGroups.mockReturnValue(groupWith([machine(202, "stopped")]));
    await renderPage();

    const row = rowOf("machine-202");
    const nameButton = [...row.querySelectorAll("button")].find((button) => button.textContent === "machine-202");
    expect(nameButton).toBeTruthy();
    await act(async () => { nameButton.click(); });
    expect(mocks.navigate).toHaveBeenCalledWith("/my-resources/202");
  });
});

describe("ResourcesPage group power actions", () => {
  test("start all only sends stopped machines", async () => {
    mocks.buildEnvironmentGroups.mockReturnValue(groupWith([
      machine(101, "running"),
      machine(102, "stopped"),
    ]));
    await renderPage();
    await openGroupMenu();

    const startButton = host.querySelector('button[data-action="start"]');
    expect(startButton.disabled).toBe(false);
    await act(async () => { startButton.click(); });
    await flush();

    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([102], "start");
  });

  test("shutdown all only sends running machines", async () => {
    mocks.buildEnvironmentGroups.mockReturnValue(groupWith([
      machine(101, "running"),
      machine(102, "stopped"),
    ]));
    await renderPage();
    await openGroupMenu();

    const shutdownButton = host.querySelector('button[data-action="shutdown"]');
    expect(shutdownButton.disabled).toBe(false);
    await act(async () => { shutdownButton.click(); });
    await flush();

    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([101], "shutdown");
  });

  test("start all with only unknown results warns instead of erroring", async () => {
    mocks.buildEnvironmentGroups.mockReturnValue(groupWith([
      machine(101, "stopped"),
      machine(102, "stopped"),
    ]));
    mocks.batchActionInChunks.mockResolvedValue({
      total: 2, succeeded: 1, failed: 1, unknown: 1,
      results: [
        { vmid: 101, success: true },
        { vmid: 102, success: false, unknown: true, message: "請求逾時" },
      ],
    });
    await renderPage();
    await openGroupMenu();

    const startButton = host.querySelector('button[data-action="start"]');
    await act(async () => { startButton.click(); });
    await flush();

    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([101, 102], "start");
    expect(mocks.toast.warning).toHaveBeenCalledTimes(1);
    const message = mocks.toast.warning.mock.calls[0][0];
    expect(message).toContain("EnvironmentGroupRows.groupCommandSent");
    expect(message).toContain("BatchResult.unknownStillProcessing");
    expect(mocks.toast.error).not.toHaveBeenCalled();
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });

  test("start all with both failures and unknown results warns, counting only real failures", async () => {
    mocks.buildEnvironmentGroups.mockReturnValue(groupWith([
      machine(101, "stopped"),
      machine(102, "stopped"),
      machine(103, "stopped"),
    ]));
    mocks.batchActionInChunks.mockResolvedValue({
      total: 3, succeeded: 1, failed: 2, unknown: 1,
      results: [
        { vmid: 101, success: true },
        { vmid: 102, success: false, message: "時段已結束" },
        { vmid: 103, success: false, unknown: true, message: "請求逾時" },
      ],
    });
    await renderPage();
    await openGroupMenu();

    const startButton = host.querySelector('button[data-action="start"]');
    await act(async () => { startButton.click(); });
    await flush();

    expect(mocks.toast.warning).toHaveBeenCalledTimes(1);
    const message = mocks.toast.warning.mock.calls[0][0];
    expect(message).toContain("EnvironmentGroupRows.groupCommandPartial");
    expect(message).toContain("BatchResult.unknownStillProcessing");
    expect(mocks.toast.error).not.toHaveBeenCalled();
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });

  test("start all is disabled when every machine is already running", async () => {
    mocks.buildEnvironmentGroups.mockReturnValue(groupWith([
      machine(101, "running"),
      machine(102, "running"),
    ]));
    await renderPage();
    await openGroupMenu();

    expect(host.querySelector('button[data-action="start"]').disabled).toBe(true);
    expect(host.querySelector('button[data-action="shutdown"]').disabled).toBe(false);
  });
});
