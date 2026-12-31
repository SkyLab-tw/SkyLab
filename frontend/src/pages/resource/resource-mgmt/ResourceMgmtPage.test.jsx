// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import ResourceMgmtPage from "./ResourceMgmtPage";
import { resourceKeys } from "../../../queries/resources";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  listAll: vi.fn(),
  batchActionInChunks: vi.fn(),
  deleteResource: vi.fn(),
  listAllSessions: vi.fn(),
  buildEnvironmentGroups: vi.fn(),
  navigate: vi.fn(),
  confirm: vi.fn(),
  t: (key, opts) => (opts?.count !== undefined ? `${key}:${opts.count}` : key),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../services/resources", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    ResourcesService: {
      listAll: mocks.listAll,
      batchActionInChunks: mocks.batchActionInChunks,
      delete: mocks.deleteResource,
    },
  };
});
vi.mock("../../../services/quickPractice", () => ({
  QuickPracticeService: { listAllSessions: mocks.listAllSessions },
}));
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
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <div>{children}</div> }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));
vi.mock("../../../components/PowerMenu/PowerMenu", () => ({
  default: ({ items = [], onControl, onDeleteClick, onConvertTemplate }) => (
    <div>
      {items.map((item) => (
        <button key={item.action} type="button" data-action={item.action} onClick={() => onControl(item.action)}>
          {item.label}
        </button>
      ))}
      {onConvertTemplate && <button type="button" data-action="convert-template" onClick={onConvertTemplate}>convert-template</button>}
      {onDeleteClick && <button type="button" data-action="delete-row" onClick={onDeleteClick}>delete-row</button>}
    </div>
  ),
}));

let root;
let host;
/* 每個測試自己的 QueryClient；背景刷新在測試裡用 refreshList() 觸發（原本是 useAutoRefresh 的回呼） */
let client;
const LIST_KEY = resourceKeys.everyone;

function refreshList() {
  return client.refetchQueries({ queryKey: LIST_KEY });
}

async function flush() {
  await act(async () => {
    /* TanStack Query 以 macrotask 批次通知，先等一個 timer tick */
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

const vm = (vmid, extra = {}) => ({
  vmid, name: `vm-${vmid}`, type: "qemu", status: "stopped", request_id: vmid, ...extra,
});

function rowOf(name) {
  return [...host.querySelectorAll("tr")].find((row) => row.textContent.includes(name));
}

async function toggleRow(name) {
  const box = rowOf(name).querySelector('input[type="checkbox"]');
  await act(async () => { box.click(); });
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<ResourceMgmtPage />, client)); });
  await flush();
}

beforeEach(() => {
  vi.resetAllMocks();
  window.localStorage.clear();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.listAllSessions.mockResolvedValue([]);
  mocks.buildEnvironmentGroups.mockReturnValue([]);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("ResourceMgmtPage expiry column", () => {
  test("a machine limited only by its approved window shows the window end instead of no expiry", async () => {
    mocks.listAll.mockResolvedValueOnce([
      vm(101, { window_start_at: "2026-10-01T00:00:00Z", window_end_at: "2026-12-31T12:00:00Z" }),
    ]);
    await renderPage();

    expect(rowOf("vm-101").textContent).toContain("2026/12/31");
    expect(rowOf("vm-101").textContent).not.toContain("ResourceMgmtPage.noExpiry");
  });

  test("an approved window that ends before the expiry date is the expiry shown", async () => {
    mocks.listAll.mockResolvedValueOnce([
      vm(102, { expiry_date: "2027-03-01", window_start_at: "2026-10-01T00:00:00Z", window_end_at: "2026-12-31T12:00:00Z" }),
    ]);
    await renderPage();

    expect(rowOf("vm-102").textContent).toContain("2026/12/31");
    expect(rowOf("vm-102").textContent).not.toContain("2027/03/01");
  });
});

describe("ResourceMgmtPage sessions failure", () => {
  test("session load failure is announced once; repeated failures stay silent until a success", async () => {
    mocks.listAll.mockResolvedValue([vm(101)]);
    mocks.listAllSessions
      .mockRejectedValueOnce(new Error("503"))
      .mockRejectedValueOnce(new Error("503"))
      .mockResolvedValueOnce([])
      .mockRejectedValueOnce(new Error("503"));
    await renderPage();

    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error).toHaveBeenCalledWith("ResourceMgmtPage.sessionsLoadFailed");

    /* 持續失敗的背景重試不重複跳 */
    await act(async () => { await refreshList(); });
    await flush();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);

    /* 成功過一次後再失敗，才再提示一次 */
    await act(async () => { await refreshList(); });
    await flush();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);

    await act(async () => { await refreshList(); });
    await flush();
    expect(mocks.toast.error).toHaveBeenCalledTimes(2);
  });
});

describe("ResourceMgmtPage deleting status", () => {
  test("刪除中的機器顯示翻譯好的「刪除中」，不顯示原始狀態字串", async () => {
    mocks.listAll.mockResolvedValueOnce([
      vm(101, { status: "deleting", can_control: false }),
    ]);
    await renderPage();

    expect(rowOf("vm-101").textContent).toContain("ResourceMgmtPage.statusDeleting");
    expect(rowOf("vm-101").textContent).not.toContain("deleting");
  });
});

describe("ResourceMgmtPage 轉成範本", () => {
  async function openRowMenu(name) {
    const menuBtn = rowOf(name).querySelector('button[aria-label="ResourceMgmtPage.powerControlTitle"]');
    await act(async () => { menuBtn.click(); });
    await flush();
  }

  test("個人機器有「轉成範本」動作", async () => {
    mocks.listAll.mockResolvedValueOnce([
      vm(101, { status: "running", machine_kind: "personal" }),
    ]);
    await renderPage();
    await openRowMenu("vm-101");

    expect(host.querySelector('button[data-action="convert-template"]')).not.toBeNull();
  });

  /* 快速練習的機器由練習整組回收，單台轉成範本會讓練習少一台（同「我的資源」） */
  test("快速練習機沒有「轉成範本」動作", async () => {
    mocks.listAll.mockResolvedValueOnce([
      vm(301, { status: "running", machine_kind: "quick_practice" }),
    ]);
    await renderPage();
    await openRowMenu("vm-301");

    expect(host.querySelector('button[data-action="convert-template"]')).toBeNull();
  });
});

describe("ResourceMgmtPage", () => {
  test("Create resource opens the request form, not just the request list", async () => {
    mocks.listAll.mockResolvedValueOnce([]);
    await renderPage();
    await act(async () => { buttonByText("ResourceMgmtPage.createResource").click(); });
    expect(mocks.navigate).toHaveBeenCalledWith("/my-requests", { state: { create: true } });
  });

  test("Retry after a failed first load clears the error state", async () => {
    mocks.listAll
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValueOnce([]);

    await renderPage();
    const retry = buttonByText("Error.retry");
    expect(retry).toBeTruthy();

    await act(async () => { retry.click(); });
    await flush();

    expect(mocks.listAll).toHaveBeenCalledTimes(2);
    expect(buttonByText("Error.retry")).toBeUndefined();
  });

  test("group 'start all' reports partial failure instead of success", async () => {
    mocks.listAll.mockResolvedValue([]);
    mocks.buildEnvironmentGroups.mockReturnValue([{
      id: "course:1",
      kind: "course",
      title: "課程 A",
      timingLabel: "—",
      nodeLabel: "pve1",
      machines: [
        { id: "m1", vmid: 101, requestId: 1, status: "stopped", resource: { vmid: 101, status: "stopped" } },
        { id: "m2", vmid: 102, requestId: 2, status: "stopped", resource: { vmid: 102, status: "stopped" } },
      ],
    }]);
    mocks.batchActionInChunks.mockResolvedValue({ total: 2, succeeded: 1, failed: 1, results: [] });

    await act(async () => { root.render(withQueryClient(<ResourceMgmtPage />, client)); });
    await flush();

    const menuBtn = host.querySelector('button[aria-label="ResourceMgmtPage.groupPowerTitle"]');
    await act(async () => { menuBtn.click(); });
    const startAll = host.querySelector('button[data-action="start"]');
    await act(async () => { startAll.click(); });
    await flush();

    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([101, 102], "start");
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.toast.error).toHaveBeenCalledWith("ResourceMgmtPage.batchPartialFailToast");
  });

  test("group 'start all' with only unknown results warns instead of erroring", async () => {
    mocks.listAll.mockResolvedValue([]);
    mocks.buildEnvironmentGroups.mockReturnValue([{
      id: "course:1",
      kind: "course",
      title: "課程 A",
      timingLabel: "—",
      nodeLabel: "pve1",
      machines: [
        { id: "m1", vmid: 101, requestId: 1, status: "stopped", resource: { vmid: 101, status: "stopped" } },
        { id: "m2", vmid: 102, requestId: 2, status: "stopped", resource: { vmid: 102, status: "stopped" } },
      ],
    }]);
    mocks.batchActionInChunks.mockResolvedValue({
      total: 2, succeeded: 1, failed: 1, unknown: 1,
      results: [
        { vmid: 101, success: true },
        { vmid: 102, success: false, unknown: true, message: "請求逾時" },
      ],
    });

    await act(async () => { root.render(withQueryClient(<ResourceMgmtPage />, client)); });
    await flush();

    const menuBtn = host.querySelector('button[aria-label="ResourceMgmtPage.groupPowerTitle"]');
    await act(async () => { menuBtn.click(); });
    const startAll = host.querySelector('button[data-action="start"]');
    await act(async () => { startAll.click(); });
    await flush();

    expect(mocks.toast.warning).toHaveBeenCalledTimes(1);
    const message = mocks.toast.warning.mock.calls[0][0];
    expect(message).toContain("ResourceMgmtPage.groupCommandSent");
    expect(message).toContain("BatchResult.unknownStillProcessing:1");
    expect(mocks.toast.error).not.toHaveBeenCalled();
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });

  test("group 'start all' with both failures and unknown results counts only real failures", async () => {
    mocks.listAll.mockResolvedValue([]);
    mocks.buildEnvironmentGroups.mockReturnValue([{
      id: "course:1",
      kind: "course",
      title: "課程 A",
      timingLabel: "—",
      nodeLabel: "pve1",
      machines: [
        { id: "m1", vmid: 101, requestId: 1, status: "stopped", resource: { vmid: 101, status: "stopped" } },
        { id: "m2", vmid: 102, requestId: 2, status: "stopped", resource: { vmid: 102, status: "stopped" } },
        { id: "m3", vmid: 103, requestId: 3, status: "stopped", resource: { vmid: 103, status: "stopped" } },
      ],
    }]);
    mocks.batchActionInChunks.mockResolvedValue({
      total: 3, succeeded: 1, failed: 2, unknown: 1,
      results: [
        { vmid: 101, success: true },
        { vmid: 102, success: false, message: "時段已結束" },
        { vmid: 103, success: false, unknown: true, message: "請求逾時" },
      ],
    });

    await act(async () => { root.render(withQueryClient(<ResourceMgmtPage />, client)); });
    await flush();

    const menuBtn = host.querySelector('button[aria-label="ResourceMgmtPage.groupPowerTitle"]');
    await act(async () => { menuBtn.click(); });
    const startAll = host.querySelector('button[data-action="start"]');
    await act(async () => { startAll.click(); });
    await flush();

    expect(mocks.toast.warning).toHaveBeenCalledTimes(1);
    const message = mocks.toast.warning.mock.calls[0][0];
    expect(message).toContain("ResourceMgmtPage.batchPartialFailToast");
    expect(message).toContain("BatchResult.unknownStillProcessing:1");
    expect(mocks.toast.error).not.toHaveBeenCalled();
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });

  test("回收中的練習機器顯示翻譯好的狀態，不顯示原始狀態代碼", async () => {
    mocks.listAll.mockResolvedValue([]);
    mocks.buildEnvironmentGroups.mockReturnValue([{
      id: "quick:1",
      kind: "quick_practice",
      title: "練習 A",
      timingLabel: "—",
      nodeLabel: "pve1",
      machines: [
        { id: "m1", name: "lab-01", type: "qemu", status: "stopping", ip: "N/A", node: "—", os: "—", role: "—" },
        { id: "m2", name: "lab-02", type: "qemu", status: "reclaiming", ip: "N/A", node: "—", os: "—", role: "—" },
        { id: "m3", name: "lab-03", type: "qemu", status: "reclaimed", ip: "N/A", node: "—", os: "—", role: "—" },
      ],
    }]);

    await renderPage();

    expect(rowOf("lab-01").textContent).toContain("ResourceMgmtPage.statusStopping");
    expect(rowOf("lab-02").textContent).toContain("ResourceMgmtPage.statusReclaiming");
    expect(rowOf("lab-03").textContent).toContain("ResourceMgmtPage.statusReclaimed");
    expect(rowOf("lab-02").textContent).not.toContain("reclaiming");
  });

  async function openGroupMenuAndClick(action) {
    const menuBtn = host.querySelector('button[aria-label="ResourceMgmtPage.groupPowerTitle"]');
    await act(async () => { menuBtn.click(); });
    await act(async () => { host.querySelector(`button[data-action="${action}"]`).click(); });
    await flush();
  }

  test("整組關機只送執行中的機器，已關機的不送，結果提示略過台數", async () => {
    mocks.listAll.mockResolvedValue([]);
    mocks.buildEnvironmentGroups.mockReturnValue([{
      id: "course:1",
      kind: "course",
      title: "課程 A",
      timingLabel: "—",
      nodeLabel: "pve1",
      machines: [
        { id: "m1", vmid: 101, requestId: 1, name: "web", status: "running", type: "qemu", resource: { vmid: 101, status: "running" } },
        { id: "m2", vmid: 102, requestId: 2, name: "db", status: "stopped", type: "qemu", resource: { vmid: 102, status: "stopped" } },
        { id: "m3", vmid: 103, requestId: 3, name: "cache", status: "stopped", type: "qemu", resource: { vmid: 103, status: "stopped" } },
      ],
    }]);
    mocks.batchActionInChunks.mockResolvedValue({ total: 1, succeeded: 1, failed: 0, results: [] });

    await renderPage();
    await openGroupMenuAndClick("shutdown");

    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([101], "shutdown");
    expect(mocks.toast.success).toHaveBeenCalledWith("ResourceMgmtPage.groupCommandSkippedToast");
    expect(mocks.toast.error).not.toHaveBeenCalled();
  });

  test("整組開機只送已關機的機器，執行中的不送", async () => {
    mocks.listAll.mockResolvedValue([]);
    mocks.buildEnvironmentGroups.mockReturnValue([{
      id: "course:1",
      kind: "course",
      title: "課程 A",
      timingLabel: "—",
      nodeLabel: "pve1",
      machines: [
        { id: "m1", vmid: 101, requestId: 1, name: "web", status: "running", type: "qemu", resource: { vmid: 101, status: "running" } },
        { id: "m2", vmid: 102, requestId: 2, name: "db", status: "stopped", type: "qemu", resource: { vmid: 102, status: "stopped" } },
        { id: "m3", vmid: 103, requestId: 3, name: "cache", status: "paused", type: "qemu", resource: { vmid: 103, status: "paused" } },
      ],
    }]);
    mocks.batchActionInChunks.mockResolvedValue({ total: 2, succeeded: 2, failed: 0, results: [] });

    await renderPage();
    await openGroupMenuAndClick("start");

    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([102, 103], "start");
    expect(mocks.toast.success).toHaveBeenCalledWith("ResourceMgmtPage.groupCommandSkippedToast");
  });

  test("一台都不適用的整組關機不送出任何請求", async () => {
    mocks.listAll.mockResolvedValue([]);
    mocks.buildEnvironmentGroups.mockReturnValue([{
      id: "course:1",
      kind: "course",
      title: "課程 A",
      timingLabel: "—",
      nodeLabel: "pve1",
      machines: [
        { id: "m1", vmid: 101, requestId: 1, name: "web", status: "stopped", type: "qemu", resource: { vmid: 101, status: "stopped" } },
        { id: "m2", vmid: 102, requestId: 2, name: "db", status: "stopped", type: "qemu", resource: { vmid: 102, status: "stopped" } },
      ],
    }]);

    await renderPage();
    await openGroupMenuAndClick("shutdown");

    expect(mocks.batchActionInChunks).not.toHaveBeenCalled();
  });

  test("a group keeps its expanded/collapsed state after leaving and returning to the page", async () => {
    mocks.listAll.mockResolvedValue([]);
    const group = (id, title, vmid) => ({
      id,
      kind: "course",
      title,
      timingLabel: "—",
      nodeLabel: "pve1",
      machines: [{ id: `m-${vmid}`, name: `machine-${vmid}`, vmid, requestId: vmid, status: "stopped", resource: { vmid } }],
    });
    mocks.buildEnvironmentGroups.mockReturnValue([group("course-a", "課程 A", 101), group("course-b", "課程 B", 102)]);
    const toggleOf = (title) => rowOf(title).querySelector('button[aria-label="ResourceMgmtPage.toggleGroupAria"]');

    await renderPage();
    // 沒記過的群組照舊展開
    expect(rowOf("machine-101")).toBeTruthy();
    expect(rowOf("machine-102")).toBeTruthy();

    await act(async () => { toggleOf("課程 A").click(); });
    expect(rowOf("machine-101")).toBeUndefined();

    // 離開頁面再回來（重新掛載）：A 維持收起、B 維持展開
    act(() => root.unmount());
    root = createRoot(host);
    await renderPage();
    expect(toggleOf("課程 A").getAttribute("aria-expanded")).toBe("false");
    expect(rowOf("machine-101")).toBeUndefined();
    expect(rowOf("machine-102")).toBeTruthy();

    // 再展開也記得：下次回來是展開的
    await act(async () => { toggleOf("課程 A").click(); });
    act(() => root.unmount());
    root = createRoot(host);
    await renderPage();
    expect(rowOf("machine-101")).toBeTruthy();
  });

  test("refresh deselects machines that disappeared or moved into an environment group", async () => {
    mocks.listAll
      .mockResolvedValueOnce([vm(101), vm(102), vm(103)])
      .mockResolvedValueOnce([vm(101), vm(103)]);
    mocks.buildEnvironmentGroups
      .mockReturnValueOnce([])
      .mockImplementation((resources) => (resources.length === 2 ? [{
        id: "course:1",
        kind: "course",
        title: "課程 A",
        timingLabel: "—",
        nodeLabel: "pve1",
        machines: [{ id: "m3", vmid: 103, requestId: 103, status: "stopped", resource: { vmid: 103 } }],
      }] : []));
    mocks.batchActionInChunks.mockResolvedValue({ total: 1, succeeded: 1, failed: 0, results: [] });

    await renderPage();
    await toggleRow("vm-101");
    await toggleRow("vm-102");
    await toggleRow("vm-103");
    expect(host.textContent).toContain("ResourceMgmtPage.selectedCount:3");

    await act(async () => { await refreshList(); });
    await flush();

    // 102 消失、103 併進環境群組：只剩 101 還勾著
    expect(host.textContent).toContain("ResourceMgmtPage.selectedCount:1");
    await act(async () => { buttonByText("ResourceMgmtPage.actionStart").click(); });
    await flush();
    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([101], "start", expect.any(Object));
  });

  test("a batch confirmed after a refresh only acts on rows still visible and checked", async () => {
    const confirmed = deferred();
    mocks.confirm.mockReturnValue(confirmed.promise);
    const running = (vmid) => vm(vmid, { status: "running" });
    mocks.listAll
      .mockResolvedValueOnce([running(101), running(102)])
      .mockResolvedValueOnce([running(101)]);
    mocks.batchActionInChunks.mockResolvedValue({ total: 1, succeeded: 1, failed: 0, results: [] });

    await renderPage();
    await toggleRow("vm-101");
    await toggleRow("vm-102");
    // 強制停止收在批量列的「更多」選單裡
    await act(async () => { buttonByText("ResourceMgmtPage.batchMore").click(); });
    await act(async () => { host.querySelector('button[data-action="stop"]').click(); });

    // 確認框還開著時清單刷新，102 不見了
    await act(async () => { await refreshList(); });
    await flush();
    await act(async () => { confirmed.resolve(true); });
    await flush();

    expect(mocks.batchActionInChunks).toHaveBeenCalledTimes(1);
    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([101], "stop", expect.any(Object));
  });

  test("an older list response arriving after a newer one is ignored", async () => {
    const older = deferred();
    const newer = deferred();
    mocks.listAll
      .mockResolvedValueOnce([vm(101), vm(102)])
      .mockReturnValueOnce(older.promise)
      .mockReturnValueOnce(newer.promise);

    await renderPage();
    /* 第二次刷新會把還在路上的第一次取消掉（TanStack Query 同一份快取只留最新的請求） */
    let first;
    let second;
    act(() => { first = refreshList(); });
    act(() => { second = refreshList(); });

    await act(async () => { newer.resolve([vm(101)]); await second; });
    await act(async () => { older.resolve([vm(101), vm(102)]); await first; });
    await flush();

    expect(rowOf("vm-101")).toBeTruthy();
    expect(rowOf("vm-102")).toBeUndefined();
  });

  test("a background refresh during the first load joins it instead of firing a second request", async () => {
    const firstLoad = deferred();
    mocks.listAll.mockReturnValueOnce(firstLoad.promise);

    await act(async () => { root.render(withQueryClient(<ResourceMgmtPage />, client)); });
    expect(host.querySelector('[data-testid="loading"]')).toBeTruthy();

    let refresh;
    act(() => { refresh = refreshList(); });
    expect(mocks.listAll).toHaveBeenCalledTimes(1);

    await act(async () => { firstLoad.resolve([vm(101)]); await refresh; });
    await flush();
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
    expect(rowOf("vm-101")).toBeTruthy();
    expect(mocks.listAll).toHaveBeenCalledTimes(1);
  });

  test("a background refresh sent before a row delete does not bring the row back", async () => {
    const stale = deferred();
    mocks.listAll
      .mockResolvedValueOnce([vm(101), vm(102)])
      .mockReturnValueOnce(stale.promise);
    mocks.confirm.mockResolvedValue(true);
    mocks.deleteResource.mockResolvedValue({ trashed: true });

    await renderPage();
    let refresh;
    act(() => { refresh = refreshList(); });

    const menuBtn = rowOf("vm-102").querySelector('button[aria-label="ResourceMgmtPage.powerControlTitle"]');
    await act(async () => { menuBtn.click(); });
    await act(async () => { host.querySelector('button[data-action="delete-row"]').click(); });
    await flush();
    expect(mocks.deleteResource).toHaveBeenCalledWith(102);
    /* 移到資源回收桶：提示上有「復原」 */
    expect(mocks.toast.success).toHaveBeenCalledWith("TrashToast.moved", expect.objectContaining({ action: expect.objectContaining({ label: "TrashToast.undo" }) }));
    expect(rowOf("vm-102")).toBeUndefined();

    await act(async () => { stale.resolve([vm(101), vm(102)]); await refresh; });
    await flush();
    expect(rowOf("vm-102")).toBeUndefined();
  });

  test("a date-only expiry shows that calendar day plus the local cutoff time", async () => {
    const previousTz = process.env.TZ;
    process.env.TZ = "America/New_York";
    try {
      mocks.listAll.mockResolvedValueOnce([vm(101, { expiry_date: "2026-10-15" })]);
      await renderPage();
      const text = rowOf("vm-101").textContent;
      expect(text).toContain("2026/10/15");
      // 到期界線是 10/15 00:00 UTC，紐約是 10/14 20:00
      /* 日期與時間間的空白依 ICU 版本可能是 U+202F，比對前統一成一般空白 */
      expect(text.replace(/\s/g, " ")).toContain("10/14 20:00");
      expect(text).not.toContain("2026/10/14");
    } finally {
      if (previousTz === undefined) delete process.env.TZ;
      else process.env.TZ = previousTz;
    }
  });
});

describe("ResourceMgmtPage 批量操作", () => {
  const machines = [
    { vmid: 101, name: "web", status: "running", type: "qemu", can_control: true },
    { vmid: 102, name: "db", status: "stopped", type: "qemu", can_control: true },
    { vmid: 103, name: "cache", status: "stopped", type: "lxc", can_control: true },
  ];
  const rowBox = (name) => host.querySelector(`input[aria-label="ResourceMgmtPage.selectRowAria"][data-name="${name}"]`)
    ?? [...host.querySelectorAll('tbody input[type="checkbox"]')][machines.findIndex((m) => m.name === name)];

  async function renderWith(list) {
    mocks.listAll.mockResolvedValue(list);
    await act(async () => { root.render(withQueryClient(<ResourceMgmtPage />, client)); });
    await flush();
  }

  async function click(el, init = {}) {
    await act(async () => {
      el.dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true, ...init }));
    });
    await flush();
  }

  test("沒勾選時不顯示操作列；勾選後只對適用的機器送出，略過的台數寫在結果裡", async () => {
    await renderWith(machines);
    expect(buttonByText("ResourceMgmtPage.actionStart")).toBeUndefined();

    await click(rowBox("web"));
    await click(rowBox("db"));
    const start = buttonByText("ResourceMgmtPage.actionStart");
    expect(start.disabled).toBe(false);

    mocks.batchActionInChunks.mockResolvedValue({ total: 1, succeeded: 1, failed: 0, results: [{ vmid: 102, success: true }] });
    await click(start);

    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([102], "start", expect.any(Object));
    expect(mocks.toast.success).toHaveBeenCalledWith("ResourceMgmtPage.batchSuccessSkippedToast:1");
  });

  test("一台都不適用的動作停用", async () => {
    await renderWith(machines);
    await click(rowBox("db"));
    expect(buttonByText("ResourceMgmtPage.actionShutdown").disabled).toBe(true);
    expect(buttonByText("ResourceMgmtPage.actionStart").disabled).toBe(false);
  });

  test("部分失敗：失敗的保留勾選，靜默刷新不閃載入畫面", async () => {
    await renderWith(machines);
    await click(rowBox("db"));
    await click(rowBox("cache"));
    mocks.batchActionInChunks.mockResolvedValue({
      total: 2, succeeded: 1, failed: 1,
      results: [{ vmid: 102, success: false }, { vmid: 103, success: true }],
    });
    await click(buttonByText("ResourceMgmtPage.actionStart"));

    expect(mocks.toast.error).toHaveBeenCalledWith("ResourceMgmtPage.batchFailedKeptToast");
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
    expect(mocks.listAll).toHaveBeenCalledTimes(2);
    expect(rowBox("db").checked).toBe(true);
    expect(rowBox("cache").checked).toBe(false);
  });

  test("全部成功：進行中另外勾選的保留，送出的取消勾選", async () => {
    await renderWith(machines);
    await click(rowBox("db"));
    const pending = deferred();
    mocks.batchActionInChunks.mockReturnValue(pending.promise);
    await click(buttonByText("ResourceMgmtPage.actionStart"));
    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([102], "start", expect.any(Object));

    /* 進行中再勾 web，之後才完成 */
    await click(rowBox("web"));
    await act(async () => {
      pending.resolve({ total: 1, succeeded: 1, failed: 0, results: [{ vmid: 102, success: true }] });
    });
    await flush();

    expect(rowBox("web").checked).toBe(true);
    expect(rowBox("db").checked).toBe(false);
  });

  test("部分失敗：進行中另外勾選的與失敗的都保留，成功的取消勾選", async () => {
    await renderWith(machines);
    await click(rowBox("db"));
    await click(rowBox("cache"));
    const pending = deferred();
    mocks.batchActionInChunks.mockReturnValue(pending.promise);
    await click(buttonByText("ResourceMgmtPage.actionStart"));
    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([102, 103], "start", expect.any(Object));

    /* 進行中再勾 web，之後才完成 */
    await click(rowBox("web"));
    await act(async () => {
      pending.resolve({
        total: 2, succeeded: 1, failed: 1,
        results: [{ vmid: 102, success: false }, { vmid: 103, success: true }],
      });
    });
    await flush();

    expect(rowBox("web").checked).toBe(true);
    expect(rowBox("db").checked).toBe(true);
    expect(rowBox("cache").checked).toBe(false);
  });

  test("Shift＋點選一次勾起一段", async () => {
    await renderWith(machines);
    await click(rowBox("web"));
    await click(rowBox("cache"), { shiftKey: true });
    expect(machines.map((m) => rowBox(m.name).checked)).toEqual([true, true, true]);
  });
});

describe("ResourceMgmtPage 窄版收欄", () => {
  /* happy-dom 沒有版面：表格區（.tableWrap）的寬度由測試指定；ResizeObserver 換成手動觸發 */
  let wrapWidth;
  let resizeCallbacks;
  const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  const originalResizeObserver = globalThis.ResizeObserver;

  beforeEach(() => {
    wrapWidth = 0;
    resizeCallbacks = [];
    Object.defineProperty(HTMLElement.prototype, "clientWidth", {
      configurable: true,
      get() { return this.getAttribute("data-guide") === "resource-mgmt-table" ? wrapWidth : 0; },
    });
    globalThis.ResizeObserver = class {
      constructor(callback) { this.callback = callback; }
      observe() { resizeCallbacks.push(this.callback); }
      unobserve() {}
      disconnect() { resizeCallbacks = resizeCallbacks.filter((callback) => callback !== this.callback); }
    };
    mocks.listAll.mockResolvedValue([vm(101, {
      node: "pve-01",
      environment_type: "Docker",
      os_info: "Ubuntu 24.04",
      ip_address: "10.0.0.5",
      expiry_date: "2026-12-31",
      can_control: true,
    })]);
    mocks.buildEnvironmentGroups.mockReturnValue([{
      id: "course:1",
      kind: "course",
      title: "課程 A",
      timingLabel: "依課程時段管理",
      nodeLabel: "pve-02",
      machines: [{
        id: "m1", vmid: 201, requestId: 201, name: "lab-01", role: "Web", type: "qemu", os: "Debian 12",
        status: "running", ip: "10.0.1.1", node: "pve-02", resource: { vmid: 201, status: "running" },
      }],
    }]);
  });

  afterEach(() => {
    if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
    else delete HTMLElement.prototype.clientWidth;
    globalThis.ResizeObserver = originalResizeObserver;
  });

  const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
  const colWidths = () => [...host.querySelectorAll("colgroup col")].map((col) => col.style.width);
  /* 每一列（不含虛擬化的空白列）的儲存格數都要跟表頭一樣 */
  const cellCounts = () => [...host.querySelectorAll("tbody tr")]
    .filter((tr) => tr.children.length > 0)
    .map((tr) => tr.children.length);
  const cell = (name, index) => rowOf(name).children[index].textContent;

  test("筆電寬度（1366／1440）收掉節點、到期日、環境：節點與環境進名稱欄，到期日進狀態欄", async () => {
    wrapWidth = 929;
    await renderPage();

    const table = host.querySelector("table");
    expect(table.getAttribute("data-folded")).toBe("node expiry env");
    expect(table.hasAttribute("data-layout")).toBe(false);
    expect(table.style.minWidth).toBe("896px");
    expect(headers()).toEqual([
      "",
      "ResourceMgmtPage.columnName",
      "ResourceMgmtPage.columnKind",
      "ResourceMgmtPage.columnStatus",
      "ResourceMgmtPage.columnIp",
      "ResourceMgmtPage.columnActions",
    ]);
    expect(colWidths()).toEqual(["36px", "190px", "190px", "150px", "150px", "180px"]);
    /* 群組列、環境內機器列（自己畫 <td>）與散機列欄數一致 */
    expect(cellCounts()).toEqual([6, 6, 6]);

    expect(cell("vm-101", 1)).toContain("pve-01");
    expect(cell("vm-101", 1)).toContain("Docker · Ubuntu 24.04");
    expect(cell("vm-101", 3)).toContain("ResourceMgmtPage.columnExpiry");
    expect(cell("vm-101", 3)).toContain("2026/12/31");
    /* IP 欄還在，狀態欄不重複寫 */
    expect(cell("vm-101", 3)).not.toContain("10.0.0.5");
    expect(cell("vm-101", 4)).toContain("10.0.0.5");

    expect(cell("課程 A", 1)).toContain("ResourceMgmtPage.courseEnvironment");
    expect(cell("課程 A", 1)).toContain("pve-02");
    expect(cell("課程 A", 3)).toContain("依課程時段管理");
    expect(cell("lab-01", 1)).toContain("pve-02");
    expect(cell("lab-01", 1)).toContain("Debian 12");
  });

  test("1440 開著 AI 助手（567px）收到只剩勾選、名稱、狀態、操作，不橫捲；IP 也收進狀態欄", async () => {
    wrapWidth = 567;
    await renderPage();

    const table = host.querySelector("table");
    expect(table.getAttribute("data-folded")).toBe("node expiry env kind ip");
    expect(table.hasAttribute("data-layout")).toBe(false);
    expect(table.style.minWidth).toBe("556px");
    expect(headers()).toEqual([
      "",
      "ResourceMgmtPage.columnName",
      "ResourceMgmtPage.columnStatus",
      "ResourceMgmtPage.columnActions",
    ]);
    expect(cellCounts()).toEqual([4, 4, 4]);
    expect(cell("vm-101", 2)).toContain("10.0.0.5");
    expect(cell("lab-01", 2)).toContain("10.0.1.1");
    /* 勾選與資料導覽的標記不受收欄影響 */
    expect(rowOf("vm-101").querySelector('input[type="checkbox"]')).not.toBeNull();
    expect(rowOf("vm-101").querySelector('[data-guide="resource-mgmt-row-actions"]')).not.toBeNull();
  });

  test("收到底還放不下（手機、1440 開 AI 助手時的 554px）改成卡片：勾選框左上、名稱＋節點與到期日、狀態、主控台與 ⋮", async () => {
    wrapWidth = 448;
    await renderPage();
    const table = host.querySelector("table");
    expect(table.getAttribute("data-layout")).toBe("cards");
    expect(table.style.minWidth).toBe("");
    expect(host.querySelector("colgroup")).toBeNull();

    /* 散機：勾選格標成卡片左上的位置，其餘依序是名稱、狀態、操作 */
    const row = rowOf("vm-101");
    expect([...row.children].map((td) => td.getAttribute("data-card-part"))).toEqual(["select", null, null, null]);
    expect(row.querySelector('input[type="checkbox"]')).not.toBeNull();
    expect(cell("vm-101", 1)).toContain("pve-01");
    expect(cell("vm-101", 1)).toContain("ResourceMgmtPage.columnExpiry 2026/12/31");
    /* 類型、環境、IP 不擠在卡片上（點卡片進詳情頁看）；狀態欄只剩徽章 */
    expect(cell("vm-101", 1)).not.toContain("Docker");
    expect(cell("vm-101", 2)).not.toContain("10.0.0.5");
    expect(cell("vm-101", 2)).not.toContain("ResourceMgmtPage.columnExpiry");
    expect(row.querySelector('[data-guide="resource-mgmt-row-actions"] button')).not.toBeNull();

    /* 群組列：開合鈕佔勾選框的位置，名稱下面是台數與時限；機器列的空勾選格也標成勾選位置，名稱才不會被排到第二格 */
    expect(rowOf("課程 A").children[0].getAttribute("data-card-part")).toBe("select");
    expect(cell("課程 A", 1)).toContain("依課程時段管理");
    expect(cell("課程 A", 1)).not.toContain("ResourceMgmtPage.courseEnvironment");
    expect(cell("課程 A", 2)).not.toContain("依課程時段管理");
    expect(rowOf("lab-01").children[0].getAttribute("data-card-part")).toBe("select");
    expect(cell("lab-01", 1)).not.toContain("Debian 12");
    expect(cell("lab-01", 2)).not.toContain("10.0.1.1");
    /* 有詳情頁：不加卡片開合鈕，點卡片照舊進詳情 */
    expect(host.querySelector("[data-card-part='toggle']")).toBeNull();
  });

  test("視窗變窄時跟著收欄，自己畫 <td> 的群組列與機器列也一起變", async () => {
    wrapWidth = 1400;
    await renderPage();
    expect(host.querySelector("table").hasAttribute("data-folded")).toBe(false);
    expect(headers()).toHaveLength(9);
    expect(cellCounts()).toEqual([9, 9, 9]);

    wrapWidth = 567;
    await act(async () => { resizeCallbacks.forEach((callback) => callback()); });
    expect(headers()).toHaveLength(4);
    expect(cellCounts()).toEqual([4, 4, 4]);
    expect(cell("vm-101", 2)).toContain("10.0.0.5");
  });
});

describe("ResourceMgmtPage 搜尋與狀態篩選", () => {
  const machines = [
    { vmid: 101, name: "web", status: "running", type: "qemu", can_control: true, owner_name: "王小明" },
    { vmid: 102, name: "db", status: "stopped", type: "qemu", can_control: true, owner_name: "李小華" },
    { vmid: 103, name: "cache", status: "stopped", type: "lxc", can_control: true, owner_name: "王小明" },
  ];
  const rowNames = () => [...host.querySelectorAll("tbody tr")].map((tr) => tr.querySelector("td:nth-child(2)").textContent);

  async function renderWith(list) {
    mocks.listAll.mockResolvedValue(list);
    await act(async () => { root.render(withQueryClient(<ResourceMgmtPage />, client)); });
    await flush();
  }

  async function search(value) {
    const input = host.querySelector('input[aria-label="ResourceMgmtPage.searchPlaceholder"]');
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
    await act(async () => {
      setter.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();
  }

  test("搜尋擁有者只留符合的列", async () => {
    await renderWith(machines);
    await search("王小明");
    expect(rowNames().map((name) => name.startsWith("web") || name.startsWith("cache"))).toEqual([true, true]);
    expect(rowNames()).toHaveLength(2);
  });

  test("狀態切換後全選只勾得到看得見的機器", async () => {
    await renderWith(machines);
    await act(async () => { buttonByText("ResourceMgmtPage.statusStopped").click(); });
    await flush();
    expect(rowNames()).toHaveLength(2);

    const selectAll = host.querySelector('input[aria-label="ResourceMgmtPage.selectAllAria"]');
    await act(async () => { selectAll.click(); });
    await flush();

    mocks.confirm.mockResolvedValue(true);
    mocks.batchActionInChunks.mockResolvedValue({
      total: 2, succeeded: 2, failed: 0,
      results: [{ vmid: 102, success: true, trashed: true }, { vmid: 103, success: true, trashed: true }],
    });
    await act(async () => { buttonByText("ResourceMgmtPage.delete").click(); });
    await flush();
    /* 執行中的 web 被篩掉了，刪除只送已關機的兩台 */
    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([102, 103], "delete", expect.any(Object));
    /* 刪除不是「送出」：講機器移到資源回收桶，提示上可以復原 */
    expect(mocks.toast.success).toHaveBeenCalledWith("TrashToast.movedCount:2", expect.objectContaining({ action: expect.objectContaining({ label: "TrashToast.undo" }) }));
  });

  test("篩不到東西時顯示清除鈕，按了回到全部", async () => {
    await renderWith(machines);
    await search("不存在的機器");
    expect(host.querySelector("tbody")).toBeNull();

    await act(async () => { buttonByText("EmptyState.clearSearch").click(); });
    await flush();
    expect(rowNames()).toHaveLength(3);
  });

  test("超過 60 台時散機列只渲染視窗附近的列，其餘用空白列撐高度", async () => {
    /* happy-dom 沒有版面：列高 48、視窗高 480；virtualizer 讀 window.ResizeObserver，換成不回呼的替身 */
    Object.defineProperty(HTMLElement.prototype, "offsetHeight", { configurable: true, get: () => 48 });
    Object.defineProperty(window, "innerHeight", { configurable: true, value: 480 });
    Object.defineProperty(window, "scrollY", { configurable: true, value: 0 });
    class ResizeObserverStub { observe() {} unobserve() {} disconnect() {} }
    const originalResizeObserver = window.ResizeObserver;
    Object.defineProperty(window, "ResizeObserver", { configurable: true, value: ResizeObserverStub });
    try {
      mocks.buildEnvironmentGroups.mockReturnValue([]);
      mocks.listAll.mockResolvedValue(Array.from({ length: 300 }, (_, i) => vm(1000 + i)));
      await renderPage();

      const rows = host.querySelectorAll("tr[data-guide='resource-mgmt-row']");
      expect(rows.length).toBeGreaterThan(0);
      expect(rows.length).toBeLessThan(300);
      expect(rows[0].textContent).toContain("vm-1000");
      expect(host.querySelector("tbody[data-virtualized]")).not.toBeNull();
      const spacer = [...host.querySelectorAll("tr[aria-hidden='true']")].pop();
      expect(parseInt(spacer.style.height, 10)).toBeGreaterThan(0);
    } finally {
      delete HTMLElement.prototype.offsetHeight;
      Object.defineProperty(window, "ResizeObserver", { configurable: true, value: originalResizeObserver });
    }
  });
});
