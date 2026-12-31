// @vitest-environment happy-dom
/**
 * 快照分頁的挖礦存證快照（mining-*）：標上「存證」，非管理員看不到刪除鈕；
 * 一般快照與管理員的操作維持原樣。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import SnapshotsTab from "./SnapshotsTab";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";
import { resourceDetailKeys } from "../../../../queries/resourceDetail";

const mocks = vi.hoisted(() => ({
  getResource: vi.fn(),
  listSnapshots: vi.fn(),
  deleteSnapshot: vi.fn(),
  rollbackSnapshot: vi.fn(),
  resetToInit: vi.fn(),
  createSnapshot: vi.fn(),
  confirm: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  user: { id: "u1", role: "student" },
  jobs: { items: [] },
  /* 含 pending 的任務清單與送出後追蹤的任務詳情（queries/jobs 的模擬） */
  activeJobItems: [],
  jobDetailData: undefined,
  t: (key) => key,
}));
vi.mock("../../../../services/resources", () => ({
  ResourcesService: {
    get: mocks.getResource,
    listSnapshots: mocks.listSnapshots,
    deleteSnapshot: mocks.deleteSnapshot,
    rollbackSnapshot: mocks.rollbackSnapshot,
    resetToInit: mocks.resetToInit,
    createSnapshot: mocks.createSnapshot,
  },
}));
vi.mock("../../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: mocks.user }) }));
vi.mock("../../../../components/Jobs/JobsProvider", () => ({ useJobs: () => mocks.jobs }));
vi.mock("../../../../queries/jobs", () => ({
  ACTIVE_JOB_STATUSES: new Set(["pending", "running", "blocked"]),
  useJobsQuery: () => ({ data: { items: mocks.activeJobItems } }),
  useJobDetailQuery: (jobId) => ({ data: jobId ? mocks.jobDetailData : undefined }),
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const EVIDENCE = { name: "mining-202610120900", description: "Mining evidence (auto)", snaptime: 1791000000 };
const OWN = { name: "before-upgrade", description: "升級前", snaptime: 1790000000 };
const INIT = { name: "skylab-init", description: null, snaptime: 1789000000 };

let host;
let toolbar;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.user = { id: "u1", role: "student" };
  mocks.jobs = { items: [] };
  mocks.activeJobItems = [];
  mocks.jobDetailData = undefined;
  mocks.getResource.mockResolvedValue({ access_role: "owner", can_manage: true });
  mocks.listSnapshots.mockResolvedValue([EVIDENCE, OWN, INIT]);
  mocks.confirm.mockResolvedValue(true);
  mocks.deleteSnapshot.mockResolvedValue({ message: "ok", task_id: "t1" });
  mocks.resetToInit.mockResolvedValue({ message: "ok", task_id: "reset-1" });
  mocks.createSnapshot.mockResolvedValue({ message: "ok", task_id: "snap-1" });
  host = document.createElement("div");
  toolbar = document.createElement("div");
  document.body.append(host, toolbar);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  toolbar.remove();
  vi.restoreAllMocks();
});

/* TanStack Query 的通知排在 setTimeout(0)：先等一個 timer tick，再把 microtask 清掉 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderTab(onOperationFailed = vi.fn(), client = createTestQueryClient()) {
  await act(async () => {
    root.render(withQueryClient(<SnapshotsTab vmid={105} toolbar={toolbar} onOperationFailed={onOperationFailed} />, client));
  });
  await flush();
}

const rowFor = (name) =>
  [...host.querySelectorAll("tbody tr")].find((tr) => tr.textContent.includes(name));
const buttonsByText = (scope, text) =>
  [...scope.querySelectorAll("button")].filter((b) => b.textContent.includes(text));

describe("SnapshotsTab 挖礦存證快照", () => {
  test("存證快照標上「存證」，其他快照沒有", async () => {
    await renderTab();

    expect(rowFor(EVIDENCE.name).textContent).toContain("SnapshotsTab.evidence");
    expect(rowFor(OWN.name).textContent).not.toContain("SnapshotsTab.evidence");
    expect(rowFor(INIT.name).textContent).not.toContain("SnapshotsTab.evidence");
  });

  test.each([
    ["學生", { id: "u1", role: "student" }],
    ["老師", { id: "u2", role: "teacher" }],
  ])("%s看不到存證快照的刪除鈕，自己的快照照常可刪", async (_label, user) => {
    mocks.user = user;
    await renderTab();

    expect(buttonsByText(rowFor(EVIDENCE.name), "SnapshotsTab.delete")).toHaveLength(0);
    expect(buttonsByText(rowFor(EVIDENCE.name), "SnapshotsTab.restore")).toHaveLength(1);
    expect(buttonsByText(rowFor(OWN.name), "SnapshotsTab.delete")).toHaveLength(1);
  });

  test("管理員可以刪除存證快照", async () => {
    mocks.user = { id: "a1", role: "admin" };
    await renderTab();

    const [deleteButton] = buttonsByText(rowFor(EVIDENCE.name), "SnapshotsTab.delete");
    expect(deleteButton).toBeDefined();
    await act(async () => deleteButton.click());

    expect(mocks.deleteSnapshot).toHaveBeenCalledWith(105, EVIDENCE.name);
  });

  test("刪除後重抓清單，畫面換成新的清單", async () => {
    await renderTab();
    mocks.listSnapshots.mockResolvedValue([EVIDENCE, INIT]);
    const [deleteButton] = buttonsByText(rowFor(OWN.name), "SnapshotsTab.delete");
    await act(async () => deleteButton.click());
    await flush();

    expect(mocks.deleteSnapshot).toHaveBeenCalledWith(105, OWN.name);
    expect(mocks.listSnapshots).toHaveBeenCalledTimes(2);
    expect(rowFor(OWN.name)).toBeUndefined();
  });

  test("清單載入失敗時顯示錯誤畫面與重試，不當成空清單", async () => {
    mocks.listSnapshots.mockRejectedValue(new Error("boom"));
    const onOperationFailed = vi.fn();
    await renderTab(onOperationFailed);

    expect(mocks.toast.error).toHaveBeenCalledWith("boom");
    expect(onOperationFailed).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("Error.title");
    expect(buttonsByText(host, "Error.retry")).toHaveLength(1);
    expect(host.textContent).not.toContain("SnapshotsTab.emptyTitle");
    /* 錯誤畫面不畫依初始快照判斷的工具列按鈕 */
    expect(toolbar.textContent).not.toContain("SnapshotsTab.oneClickReset");
    expect(toolbar.textContent).not.toContain("SnapshotsTab.createInitSnapshot");
  });

  test("錯誤畫面按重試後成功載入清單", async () => {
    mocks.listSnapshots
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValue([OWN, INIT]);
    await renderTab();

    const [retryButton] = buttonsByText(host, "Error.retry");
    await act(async () => retryButton.click());
    await flush();

    expect(rowFor(OWN.name)).toBeDefined();
    expect(host.textContent).not.toContain("Error.title");
  });

  test("名稱中間帶 mining 的一般快照不算存證", async () => {
    mocks.listSnapshots.mockResolvedValue([{ name: "pre-mining-check", description: null, snaptime: 1 }]);
    await renderTab();

    const row = rowFor("pre-mining-check");
    expect(row.textContent).not.toContain("SnapshotsTab.evidence");
    expect(buttonsByText(row, "SnapshotsTab.delete")).toHaveLength(1);
  });
});

describe("還原快照", () => {
  /* 後端 SnapshotResponse：還原成功、但顯卡沒有恢復成最近一次調整的樣子時，warning 是在地化好的句子 */
  const restore = async (client) => {
    await renderTab(vi.fn(), client);
    const [button] = buttonsByText(rowFor(OWN.name), "SnapshotsTab.restore");
    await act(async () => button.click());
    await flush();
  };

  test("回滾回應帶 warning 時顯示警告", async () => {
    mocks.rollbackSnapshot.mockResolvedValue({
      message: "ok", task_id: "UPID:pve:1", trash_id: null, warning: "快照已還原，但顯卡沒有恢復",
    });
    await restore();

    expect(mocks.rollbackSnapshot).toHaveBeenCalledWith(105, OWN.name);
    expect(mocks.toast.success).toHaveBeenCalledWith("SnapshotsTab.rollbackStarted");
    expect(mocks.toast.warning).toHaveBeenCalledTimes(1);
    expect(mocks.toast.warning).toHaveBeenCalledWith("快照已還原，但顯卡沒有恢復");
  });

  test("回滾逾時時警告並重抓清單，不當成失敗", async () => {
    mocks.rollbackSnapshot.mockRejectedValue({ timeout: true, status: 408, message: "Request timed out" });
    await renderTab();
    const [button] = buttonsByText(rowFor(OWN.name), "SnapshotsTab.restore");
    await act(async () => button.click());
    await flush();

    expect(mocks.toast.warning).toHaveBeenCalledWith("SnapshotsTab.operationTimeout");
    expect(mocks.toast.error).not.toHaveBeenCalled();
    /* 逾時後重抓清單，看後端做完後的狀態 */
    expect(mocks.listSnapshots).toHaveBeenCalledTimes(2);
  });

  test("回滾成功時使資源詳情的 GPU 快取失效", async () => {
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    mocks.rollbackSnapshot.mockResolvedValue({ message: "ok", task_id: "UPID:pve:1" });
    await restore(client);

    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(105));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(105));
  });

  test("回滾失敗時也使資源詳情的 GPU 快取失效", async () => {
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    mocks.rollbackSnapshot.mockRejectedValue(new Error("rollback failed"));
    await restore(client);

    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(105));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(105));
  });

  test.each([
    ["warning 是 null", { message: "ok", task_id: "UPID:pve:1", trash_id: null, warning: null }],
    ["沒有 warning 這個鍵", { message: "ok", task_id: "UPID:pve:1" }],
  ])("回滾回應沒有警告時只跳成功通知（%s）", async (_label, response) => {
    mocks.rollbackSnapshot.mockResolvedValue(response);
    await restore();

    expect(mocks.toast.success).toHaveBeenCalledWith("SnapshotsTab.rollbackStarted");
    expect(mocks.toast.warning).not.toHaveBeenCalled();
  });
});

describe("重設到初始快照", () => {
  test("重設送出後使 GPU 快取失效", async () => {
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    await renderTab(vi.fn(), client);
    await act(async () => buttonsByText(toolbar, "SnapshotsTab.oneClickReset")[0].click());
    await flush();

    expect(mocks.resetToInit).toHaveBeenCalledWith(105);
    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(105));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(105));
  });

  test("重設失敗時也使 GPU 快取失效", async () => {
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    mocks.resetToInit.mockRejectedValue(new Error("reset failed"));
    await renderTab(vi.fn(), client);
    await act(async () => buttonsByText(toolbar, "SnapshotsTab.oneClickReset")[0].click());
    await flush();

    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(105));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(105));
  });

  test("重設背景任務結束時再次使 GPU 快取失效", async () => {
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    mocks.jobs = { items: [{ id: "reset-1", kind: "resource_reset", meta: { vmid: 105 } }] };
    await renderTab(vi.fn(), client);

    mocks.jobs = { items: [] };
    await renderTab(vi.fn(), client);

    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(105));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(105));
  });

  test("排隊中的重設任務（pending）不在執行中清單裡也算進行中，進入終態後才使 GPU 快取失效", async () => {
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    mocks.activeJobItems = [
      { id: "resource_reset:reset-1", kind: "resource_reset", status: "pending", meta: { vmid: 105 } },
    ];
    await renderTab(vi.fn(), client);

    expect(invalidate).not.toHaveBeenCalled();

    mocks.activeJobItems = [];
    await renderTab(vi.fn(), client);
    await flush();

    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(105));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(105));
  });

  test("送出的重設任務查到 pending 時不失效，進入終態後才使 GPU 快取失效", async () => {
    const client = createTestQueryClient();
    const invalidate = vi.spyOn(client, "invalidateQueries");
    mocks.jobDetailData = { item: { id: "resource_reset:reset-1", status: "pending" } };
    await renderTab(vi.fn(), client);
    await act(async () => buttonsByText(toolbar, "SnapshotsTab.oneClickReset")[0].click());
    await flush();

    expect(mocks.resetToInit).toHaveBeenCalledWith(105);
    /* 送出時的失效已經做過；任務還在排隊時不要因為時間到了就再失效 */
    invalidate.mockClear();

    mocks.jobDetailData = { item: { id: "resource_reset:reset-1", status: "completed" } };
    await renderTab(vi.fn(), client);
    await flush();

    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(105));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(105));
  });
});

describe("窄版收欄與卡片（樣式規範表格規則四）", () => {
  /* happy-dom 沒有版面：表格區（.tableFit）的寬度由測試指定 */
  let tableWidth;
  const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  beforeEach(() => {
    tableWidth = 0;
    Object.defineProperty(HTMLElement.prototype, "clientWidth", {
      configurable: true,
      get() { return String(this.className).includes("tableFit") ? tableWidth : 0; },
    });
  });
  afterEach(() => {
    if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
  });

  const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
  const foldedLines = (row) => [...row.cells[0].querySelectorAll('[class*="foldedLine"]')].map((el) => el.textContent);

  test("筆電寬度四欄都在；開著 AI 助手時描述與建立時間收到名稱底下，不橫捲", async () => {
    tableWidth = 900;
    await renderTab();
    expect(headers()).toEqual([
      "SnapshotsTab.colName", "SnapshotsTab.colDesc", "SnapshotsTab.colCreatedAt", "SnapshotsTab.colActions",
    ]);
    expect(foldedLines(rowFor("before-upgrade"))).toEqual([]);

    await act(async () => root.unmount());
    root = createRoot(host);
    tableWidth = 552;
    await renderTab();
    expect(headers()).toEqual(["SnapshotsTab.colName", "SnapshotsTab.colActions"]);
    expect(host.querySelector("table").dataset.layout).toBeUndefined();
    /* 先時間、再描述；沒寫描述的快照只有時間一行 */
    expect(foldedLines(rowFor("before-upgrade"))).toHaveLength(2);
    expect(foldedLines(rowFor("before-upgrade"))[1]).toBe("升級前");
    expect(foldedLines(rowFor("skylab-init"))).toHaveLength(1);
  });

  test("手機寬度改成卡片：名稱、建立時間、描述，還原與刪除照樣在卡片上", async () => {
    tableWidth = 310;
    await renderTab();
    expect(host.querySelector("table").dataset.layout).toBe("cards");
    const row = rowFor("before-upgrade");
    expect(row.cells).toHaveLength(2);
    expect(foldedLines(row)[1]).toBe("升級前");
    const actions = row.querySelector('td[data-align="end"]');
    expect(buttonsByText(actions, "SnapshotsTab.restore")).toHaveLength(1);
    expect(buttonsByText(actions, "SnapshotsTab.delete")).toHaveLength(1);
    /* 卡片上已經寫完全部資訊，不需要開合鈕 */
    expect(row.querySelector('[data-card-part="toggle"]')).toBeNull();
  });
});

describe("沒有管理權的課堂成員", () => {
  test("只看清單與一鍵重置，隱藏建立、還原與刪除", async () => {
    mocks.getResource.mockResolvedValue({ access_role: "class_member", can_manage: false });
    mocks.listSnapshots.mockResolvedValue([OWN, INIT]);
    await renderTab();

    expect(rowFor(OWN.name)).toBeDefined();
    expect(buttonsByText(rowFor(OWN.name), "SnapshotsTab.restore")).toHaveLength(0);
    expect(buttonsByText(rowFor(OWN.name), "SnapshotsTab.delete")).toHaveLength(0);
    expect(buttonsByText(toolbar, "SnapshotsTab.createSnapshot")).toHaveLength(0);
    expect(buttonsByText(toolbar, "SnapshotsTab.oneClickReset")).toHaveLength(1);
  });

  test("沒有快照時空狀態也不放建立按鈕", async () => {
    mocks.getResource.mockResolvedValue({ access_role: "class_member", can_manage: false });
    mocks.listSnapshots.mockResolvedValue([]);
    await renderTab();

    expect(host.textContent).toContain("SnapshotsTab.emptyTitle");
    expect(buttonsByText(host, "SnapshotsTab.createSnapshot")).toHaveLength(0);
    expect(buttonsByText(toolbar, "SnapshotsTab.createSnapshot")).toHaveLength(0);
  });
});

describe("建立初始快照按鈕", () => {
  test("學生沒有初始快照時看不到按鈕", async () => {
    mocks.user = { id: "u1", role: "student" };
    mocks.listSnapshots.mockResolvedValue([OWN]);
    await renderTab();

    expect(buttonsByText(toolbar, "SnapshotsTab.createInitSnapshot")).toHaveLength(0);
  });

  test("老師對沒有管理權的機器也看不到按鈕", async () => {
    mocks.user = { id: "t1", role: "teacher" };
    mocks.getResource.mockResolvedValue({ access_role: "class_member", can_manage: false });
    mocks.listSnapshots.mockResolvedValue([OWN]);
    await renderTab();

    expect(buttonsByText(toolbar, "SnapshotsTab.createInitSnapshot")).toHaveLength(0);
  });

  test("老師對有管理權且沒有初始快照的機器看得到按鈕", async () => {
    mocks.user = { id: "t1", role: "teacher" };
    mocks.listSnapshots.mockResolvedValue([OWN]);
    await renderTab();

    expect(buttonsByText(toolbar, "SnapshotsTab.createInitSnapshot")).toHaveLength(1);
  });
});

describe("建立快照的名稱驗證", () => {
  const originalScrollIntoView = Element.prototype.scrollIntoView;
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
  });
  afterEach(() => {
    if (originalScrollIntoView) Element.prototype.scrollIntoView = originalScrollIntoView;
    else delete Element.prototype.scrollIntoView;
  });

  const openCreateDialog = async () => {
    await renderTab();
    await act(async () => buttonsByText(toolbar, "SnapshotsTab.createSnapshot")[0].click());
  };

  const setFieldValue = async (element, value) => {
    const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), "value").set;
    await act(async () => {
      setter.call(element, value);
      element.dispatchEvent(new Event("input", { bubbles: true }));
    });
  };

  const submitDialog = async () => {
    await act(async () => {
      document.querySelector("#snap-name").closest("form")
        .dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
  };

  test.each(["升級前", "2026-12-23", "a", "snap name", "snap!"])(
    "不符合格式的名稱「%s」標紅並擋下送出", async (name) => {
      await openCreateDialog();
      const input = document.querySelector("#snap-name");
      expect(document.querySelector("#snap-desc").maxLength).toBe(255);
      expect(input.maxLength).toBe(40);
      expect(document.body.textContent).toContain("SnapshotsTab.nameHint");
      await setFieldValue(input, name);
      await submitDialog();

      expect(mocks.createSnapshot).not.toHaveBeenCalled();
      expect(input.getAttribute("aria-invalid")).toBe("true");
      expect(input.closest('[class*="fieldInvalid"]')).not.toBeNull();
      expect(document.body.textContent).toContain("SnapshotsTab.nameInvalid");
    },
  );

  test("符合格式的名稱送出建立", async () => {
    await openCreateDialog();
    await setFieldValue(document.querySelector("#snap-name"), "snap-2026-07-04");
    await submitDialog();
    await flush();

    expect(mocks.createSnapshot).toHaveBeenCalledWith(105, {
      snapname: "snap-2026-07-04",
      description: undefined,
      vmstate: false,
    });
    expect(mocks.toast.success).toHaveBeenCalledWith("SnapshotsTab.snapshotCreating");
  });
});
