// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import RequestReviewPage from "./RequestReviewPage";
import i18n from "../../../i18n";
import { vmRequestKeys } from "../../../queries/vmRequests";
import { specChangeRequestKeys } from "../../../queries/specChangeRequests";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  vmListAll: vi.fn(),
  getReviewContext: vi.fn(),
  vmReview: vi.fn(),
  specListAll: vi.fn(),
  specReview: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/vmRequests", () => ({
  VmRequestsService: {
    listAll: mocks.vmListAll,
    getReviewContext: mocks.getReviewContext,
    review: mocks.vmReview,
  },
}));
/* 只換掉 API；顯示用的 helper（isDirectSpecRequest、gpuListLabel…）用真的 */
vi.mock("../../../services/specChangeRequests", async (importOriginal) => ({
  ...await importOriginal(),
  SpecChangeRequestsService: { listAll: mocks.specListAll, review: mocks.specReview },
}));
vi.mock("../../../services/pendingResources", () => ({ CONSUMED_REQUEST_MARKERS: [] }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../../components/SegmentedControl/SegmentedControl", () => ({
  default: ({ options = [], value, onChange }) => (
    <div>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          data-tab={option.value}
          data-badge={option.badge}
          aria-pressed={option.value === value}
          onClick={() => onChange(option.value)}
        >
          {option.label}
        </button>
      ))}
    </div>
  ),
}));

function vmRequest(id, status, createdAt = "2026-09-01T00:00:00Z") {
  return {
    id,
    status,
    hostname: `host-${id}`,
    user_email: `${id}@example.edu`,
    resource_type: "lxc",
    cores: 1,
    memory: 1024,
    rootfs_size: 8,
    reason: `reason-${id}`,
    created_at: createdAt,
  };
}

let root;
let host;
/* 每個測試自己的 QueryClient；背景刷新在測試裡用 refreshLists() 觸發（原本是 useAutoRefresh 的回呼） */
let client;

function refreshLists() {
  return Promise.all([
    client.refetchQueries({ queryKey: vmRequestKeys.all }),
    client.refetchQueries({ queryKey: specChangeRequestKeys.all }),
  ]);
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<RequestReviewPage />, client)); });
}

async function flush() {
  await act(async () => {
    /* TanStack Query 以 macrotask 批次通知，先等一個 timer tick */
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 8; i += 1) await Promise.resolve();
  });
}

function rowButtons() {
  return [...host.querySelectorAll("button")].filter((b) => b.textContent.includes("host-"));
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((b) => b.textContent === text);
}

function deferred() {
  let resolve;
  const promise = new Promise((r) => { resolve = r; });
  return { promise, resolve };
}

async function typeSearch(text) {
  const input = host.querySelector('input[placeholder="RequestReviewPage.searchPlaceholder"]');
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
  await act(async () => {
    setter.call(input, text);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.specListAll.mockResolvedValue({ data: [], count: 0 });
  mocks.getReviewContext.mockResolvedValue({ feasible: true });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("RequestReviewPage", () => {
  test("pending tab asks the server for pending requests instead of filtering the newest 100", async () => {
    const newest = Array.from({ length: 100 }, (_, i) => vmRequest(`a${i}`, "approved", "2026-09-20T00:00:00Z"));
    const oldPending = vmRequest("old", "pending", "2026-01-01T00:00:00Z");
    mocks.vmListAll.mockImplementation(async (status) => {
      if (status === "pending") return { data: [oldPending], count: 1 };
      if (status === undefined) return { data: newest, count: 101 };
      return { data: [], count: status === "approved" ? 100 : 0 };
    });

    await renderPage();
    await flush();

    /* 待審是審核工作佇列，用較大的上限；其他分頁只取筆數給角標 */
    expect(mocks.vmListAll).toHaveBeenCalledWith("pending", { limit: 1000 });
    expect(mocks.specListAll).toHaveBeenCalledWith({ status: "pending", limit: 1000 });
    expect(mocks.vmListAll).toHaveBeenCalledWith("approved", { limit: 1 });
    expect(mocks.vmListAll).toHaveBeenCalledWith(undefined, { limit: 1 });
    expect(mocks.specListAll).toHaveBeenCalledWith({ status: "approved", limit: 1 });
    /* spec-change 沒有 expired 狀態，不能把 expired 傳給後端 */
    expect(mocks.specListAll.mock.calls.some(([params]) => params?.status === "expired")).toBe(false);
    expect(rowButtons().map((b) => b.textContent)).toEqual([expect.stringContaining("host-old")]);
    expect(host.querySelector('[data-tab="pending"]').dataset.badge).toBe("1");
    expect(host.querySelector('[data-tab="all"]').dataset.badge).toBe("101");
  });

  test("history tabs keep the smaller list limit when active", async () => {
    mocks.vmListAll.mockResolvedValue({ data: [], count: 0 });

    await renderPage();
    await flush();
    mocks.vmListAll.mockClear();
    mocks.specListAll.mockClear();

    await act(async () => { host.querySelector('[data-tab="approved"]').click(); });
    await flush();

    expect(mocks.vmListAll).toHaveBeenCalledWith("approved", { limit: 100 });
    expect(mocks.specListAll).toHaveBeenCalledWith({ status: "approved", limit: 100 });
    expect(mocks.vmListAll).toHaveBeenCalledWith("pending", { limit: 1 });
    expect(mocks.vmListAll).not.toHaveBeenCalledWith("pending", { limit: 1000 });
  });

  test("background refresh does not silently switch the detail pane to another request", async () => {
    const a = vmRequest("A", "pending", "2026-09-02T00:00:00Z");
    const b = vmRequest("B", "pending", "2026-09-01T00:00:00Z");
    let pending = [a, b];
    mocks.vmListAll.mockImplementation(async (status) => (
      status === "pending" ? { data: pending, count: pending.length } : { data: [], count: 0 }
    ));

    await renderPage();
    await flush();
    expect(host.textContent).toContain("RequestReviewPage.selectARequest");

    await act(async () => { rowButtons()[0].click(); });
    await flush();
    expect(host.querySelector("h2").textContent).toBe("host-A");

    pending = [b];
    await act(async () => { await refreshLists(); });
    await flush();

    expect(host.querySelector("h2")).toBeNull();
    expect(host.textContent).toContain("RequestReviewPage.selectARequest");
  });

  test("a slow response for the previous tab does not overwrite the newly selected tab", async () => {
    let releasePending;
    const pendingGate = new Promise((resolve) => { releasePending = resolve; });
    let firstPendingCall = true;
    mocks.vmListAll.mockImplementation(async (status, { limit }) => {
      if (status === "pending" && limit === 1000 && firstPendingCall) {
        firstPendingCall = false;
        await pendingGate;
        return { data: [vmRequest("P", "pending")], count: 1 };
      }
      if (status === "approved" && limit === 100) return { data: [vmRequest("A", "approved")], count: 1 };
      return { data: [], count: 0 };
    });

    await renderPage();
    await act(async () => { host.querySelector('[data-tab="approved"]').click(); });
    await flush();
    expect(rowButtons().map((b) => b.textContent)).toEqual([expect.stringContaining("host-A")]);

    /* 待審分頁的請求較晚才回來：不能把核准分頁的清單換成待審 */
    await act(async () => { releasePending(); });
    await flush();
    expect(rowButtons().map((b) => b.textContent)).toEqual([expect.stringContaining("host-A")]);
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
  });

  test("approve stays disabled while the VM review context is still loading", async () => {
    mocks.vmListAll.mockImplementation(async (status) => (
      status === "pending" ? { data: [vmRequest("A", "pending")], count: 1 } : { data: [], count: 0 }
    ));
    mocks.getReviewContext.mockReturnValue(new Promise(() => {}));

    await renderPage();
    await flush();
    await act(async () => { rowButtons()[0].click(); });
    await flush();

    expect(buttonByText("RequestReviewPage.approve").disabled).toBe(true);
  });

  test("when the assessment says the request does not fit, the reason is shown next to the disabled approve button", async () => {
    mocks.vmListAll.mockImplementation(async (status) => (
      status === "pending" ? { data: [vmRequest("A", "pending")], count: 1 } : { data: [], count: 0 }
    ));
    mocks.getReviewContext.mockResolvedValue({
      feasible: false,
      summary: "no node can host it",
      reasons: ["checked cpu and memory", "reject or wait"],
    });

    await renderPage();
    await flush();
    await act(async () => { rowButtons()[0].click(); });
    await flush();

    expect(buttonByText("RequestReviewPage.approve").disabled).toBe(true);
    /* 原因寫在審核列（按鈕旁），不是只在上方的詳情裡 */
    const decision = host.querySelector('[data-guide="request-review-decision"]');
    expect(decision.textContent).toContain("no node can host it");
    expect([...decision.querySelectorAll("li")].map((li) => li.textContent))
      .toEqual(["checked cpu and memory", "reject or wait"]);
    /* 拒絕不受影響 */
    expect(buttonByText("RequestReviewPage.reject").disabled).toBe(false);
  });

  test("when the assessment cannot be loaded, the review bar says that is why approve is disabled", async () => {
    mocks.vmListAll.mockImplementation(async (status) => (
      status === "pending" ? { data: [vmRequest("A", "pending")], count: 1 } : { data: [], count: 0 }
    ));
    mocks.getReviewContext.mockRejectedValue(new Error("assessment down"));

    await renderPage();
    await flush();
    await act(async () => { rowButtons()[0].click(); });
    await flush();

    expect(buttonByText("RequestReviewPage.approve").disabled).toBe(true);
    const decision = host.querySelector('[data-guide="request-review-decision"]');
    expect(decision.textContent).toContain("RequestReviewPage.approveBlockedByContextError");
    /* 錯誤訊息本身照舊顯示在詳情裡 */
    expect(host.textContent).toContain("assessment down");
  });

  test("a request that fits shows no blocked reason", async () => {
    mocks.vmListAll.mockImplementation(async (status) => (
      status === "pending" ? { data: [vmRequest("A", "pending")], count: 1 } : { data: [], count: 0 }
    ));

    await renderPage();
    await flush();
    await act(async () => { rowButtons()[0].click(); });
    await flush();

    expect(buttonByText("RequestReviewPage.approve").disabled).toBe(false);
    const decision = host.querySelector('[data-guide="request-review-decision"]');
    expect(decision.querySelector('[role="status"]')).toBeNull();
  });

  test("search matches the status text shown on screen, not the backend status code", async () => {
    mocks.vmListAll.mockImplementation(async (status, { limit }) => (
      status === undefined && limit === 100
        ? { data: [vmRequest("P", "pending", "2026-09-02T00:00:00Z"), vmRequest("X", "expired", "2026-09-01T00:00:00Z")], count: 2 }
        : { data: [], count: 0 }
    ));
    /* 這個測試的 t 把狀態換成中文，才分得出「畫面上的字」與「後端代碼」 */
    const labels = {
      "RequestReviewPage.statusPending": "待審核",
      "RequestReviewPage.statusExpired": "已過期",
    };
    const identity = mocks.t;
    mocks.t = (key) => labels[key] ?? key;
    try {
      await renderPage();
      await flush();
      await act(async () => { host.querySelector('[data-tab="all"]').click(); });
      await flush();
      expect(rowButtons()).toHaveLength(2);

      await typeSearch("已過期");
      expect(rowButtons().map((b) => b.textContent)).toEqual([expect.stringContaining("host-X")]);

      /* 後端的英文代碼不是畫面上的字，搜不到 */
      await typeSearch("expired");
      expect(rowButtons()).toHaveLength(0);
    } finally {
      mocks.t = identity;
    }
  });

  test("approving refreshes the lists in place: no loading screen and buttons stay locked until the refresh lands", async () => {
    let pending = [vmRequest("A", "pending"), vmRequest("B", "pending", "2026-08-01T00:00:00Z")];
    const refreshGate = deferred();
    let gateNextPending = false;
    mocks.vmListAll.mockImplementation(async (status, { limit }) => {
      if (status === "pending" && limit === 1000) {
        if (gateNextPending) { gateNextPending = false; await refreshGate.promise; }
        return { data: pending, count: pending.length };
      }
      return { data: [], count: 0 };
    });
    mocks.vmReview.mockResolvedValue({});

    await renderPage();
    await flush();
    await act(async () => { rowButtons()[0].click(); });
    await flush();
    expect(buttonByText("RequestReviewPage.approve").disabled).toBe(false);

    pending = [pending[1]];
    gateNextPending = true;
    await act(async () => { buttonByText("RequestReviewPage.approve").click(); });
    await flush();

    expect(mocks.vmReview).toHaveBeenCalledWith("A", { status: "approved", review_comment: null });
    /* 重抓還沒回來：舊清單留在畫面上（不閃載入畫面），點舊列也不能再按核准 */
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
    expect(rowButtons()).toHaveLength(2);
    await act(async () => { rowButtons()[0].click(); });
    await flush();
    expect(buttonByText("RequestReviewPage.approve").disabled).toBe(true);

    await act(async () => { refreshGate.resolve(); });
    await flush();
    expect(rowButtons().map((b) => b.textContent)).toEqual([expect.stringContaining("host-B")]);
    expect(host.querySelector('[data-tab="pending"]').dataset.badge).toBe("1");
  });

  test("a failed background refresh keeps the current list instead of showing the error", async () => {
    mocks.vmListAll
      .mockImplementation(async (status) => (
        status === "pending" ? { data: [vmRequest("A", "pending")], count: 1 } : { data: [], count: 0 }
      ));

    await renderPage();
    await flush();
    expect(rowButtons()).toHaveLength(1);

    mocks.vmListAll.mockRejectedValue(new Error("pve down"));
    await act(async () => { await refreshLists(); });
    await flush();

    expect(rowButtons()).toHaveLength(1);
    expect(host.textContent).not.toContain("pve down");
  });

  test("a failed first load shows the error and Retry reloads the list", async () => {
    mocks.vmListAll.mockRejectedValue(new Error("boom"));

    await renderPage();
    await flush();
    expect(host.textContent).toContain("boom");

    mocks.vmListAll.mockImplementation(async (status) => (
      status === "pending" ? { data: [vmRequest("A", "pending")], count: 1 } : { data: [], count: 0 }
    ));
    await act(async () => { buttonByText("RequestReviewPage.retry").click(); });
    await flush();

    expect(host.textContent).not.toContain("boom");
    expect(rowButtons()).toHaveLength(1);
  });

  test("checked pending requests are approved one at a time; the failed one stays checked and its reason is shown", async () => {
    const pending = [
      vmRequest("p1", "pending", "2026-09-03T00:00:00Z"),
      vmRequest("p2", "pending", "2026-09-02T00:00:00Z"),
    ];
    mocks.vmListAll.mockImplementation(async (status) => (
      status === "pending" ? { data: pending, count: pending.length } : { data: [], count: 0 }
    ));
    /* 核准由後端挑節點並預留資源：同時只能有一筆在路上 */
    let inFlight = 0;
    let maxInFlight = 0;
    mocks.vmReview.mockImplementation(async (id) => {
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      await new Promise((resolve) => setTimeout(resolve, 0));
      inFlight -= 1;
      if (id === "p2") throw new Error("沒有可用節點");
      return {};
    });
    const rowBoxes = () => [...host.querySelectorAll('[data-guide="request-review-row-select"] input')];

    await renderPage();
    await flush();
    await act(async () => { rowBoxes()[0].click(); });
    await act(async () => { rowBoxes()[1].click(); });
    /* 批量列上的核准（按鈕文字前面有圖示，所以用 includes 找） */
    const batchApprove = [...host.querySelectorAll('[role="region"] button')]
      .find((button) => button.textContent.includes("RequestReviewPage.approve"));
    await act(async () => { batchApprove.click(); });

    /* 共用的批量審核對話框（portal 到 body）：列出兩筆，送出後逐筆核准 */
    const dialog = document.body.querySelector('form[role="dialog"]');
    expect(dialog.textContent).toContain("RequestReviewPage.batchApproveTitle");
    expect(dialog.textContent).toContain("host-p1");
    expect(dialog.textContent).toContain("host-p2");
    await act(async () => {
      dialog.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();
    await flush();

    /* 清單是新到舊（p1 比 p2 晚送），核准照申請時間先後送：先申請的 p2 先拿資源 */
    expect(mocks.vmReview.mock.calls).toEqual([
      ["p2", { status: "approved", review_comment: null }],
      ["p1", { status: "approved", review_comment: null }],
    ]);
    expect(maxInFlight).toBe(1);
    expect(mocks.toast.error).toHaveBeenCalledWith("RequestReviewPage.batchApproveFailedKeptToast");
    expect(rowBoxes().map((box) => box.checked)).toEqual([false, true]);
    /* 失敗原因標在那一筆的列上，成功的那筆沒有 */
    const rowText = (id) => rowButtons().find((b) => b.textContent.includes(`host-${id}`)).textContent;
    expect(rowText("p2")).toContain("RequestReviewPage.batchFailedReason");
    expect(rowText("p1")).not.toContain("RequestReviewPage.batchFailedReason");
  });

  test("approving an extension sends the reviewer's time zone, alone or in a batch", async () => {
    /* 核准延期時，申請的日期以核准者當地的那一天計（後端存當地那天的最後一刻） */
    const previousTz = process.env.TZ;
    process.env.TZ = "Asia/Taipei";
    try {
      const extension = {
        id: "s1", vmid: 105, status: "pending", change_type: "expiry", requested_expiry_date: "2099-12-20",
        user_email: "t@example.edu", reason: "延長研究用機器", created_at: "2026-09-02T00:00:00Z",
      };
      mocks.vmListAll.mockImplementation(async (status) => (
        status === "pending" ? { data: [vmRequest("v1", "pending")], count: 1 } : { data: [], count: 0 }
      ));
      mocks.specListAll.mockImplementation(async (params) => (
        params?.status === "pending" ? { data: [extension], count: 1 } : { data: [], count: 0 }
      ));
      mocks.specReview.mockResolvedValue({});
      mocks.vmReview.mockResolvedValue({});
      const approved = { status: "approved", review_comment: null };

      await renderPage();
      await flush();
      const extensionRow = [...host.querySelectorAll("button")]
        .find((button) => button.textContent.includes("RequestReviewPage.expiryChangeTitle"));
      await act(async () => { extensionRow.click(); });
      await flush();
      await act(async () => { buttonByText("RequestReviewPage.approve").click(); });
      await flush();
      expect(mocks.specReview).toHaveBeenCalledWith("s1", { ...approved, timezone: "Asia/Taipei" });

      mocks.specReview.mockClear();
      for (const box of host.querySelectorAll('[data-guide="request-review-row-select"] input')) {
        await act(async () => { box.click(); });
      }
      const batchApprove = [...host.querySelectorAll('[role="region"] button')]
        .find((button) => button.textContent.includes("RequestReviewPage.approve"));
      await act(async () => { batchApprove.click(); });
      const dialog = document.body.querySelector('form[role="dialog"]');
      await act(async () => {
        dialog.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      });
      await flush();
      await flush();

      expect(mocks.specReview).toHaveBeenCalledWith("s1", { ...approved, timezone: "Asia/Taipei" });
      /* 建機申請沒有到期日要換算，照舊不帶 */
      expect(mocks.vmReview).toHaveBeenCalledWith("v1", approved);
    } finally {
      if (previousTz === undefined) delete process.env.TZ;
      else process.env.TZ = previousTz;
    }
  });

  test("a direct GPU change shows the machine owner and which administrator made it, not the fixed English reason", async () => {
    /* 這支用真的 zh-TW 文字（其他測試的 t 只回 key），才看得到插入名字之後的句子 */
    const keyT = mocks.t;
    const zhT = i18n.getFixedT("zh-TW", "resource");
    mocks.t = zhT;
    try {
      const direct = {
        id: "g1",
        vmid: 150,
        resource_name: "gpu-vm",
        resource_exists: true,
        user_id: "owner-id",
        user_email: "owner@example.com",
        user_full_name: "Owner O",
        change_type: "gpu",
        reason: "Direct GPU change by admin",
        status: "approved",
        apply_status: "applying",
        reviewer_name: "Admin A",
        reviewed_at: "2026-12-17T04:01:29Z",
        created_at: "2026-12-17T04:01:29Z",
        current_gpus: [{ mapping_id: "gpu0", mdev_profile: null, label: "RTX 4090" }],
        requested_gpus: [
          { mapping_id: "gpu0", mdev_profile: null, label: "RTX 4090" },
          { mapping_id: "gpu1", mdev_profile: "nvidia-4", label: "NVIDIA A100 80GB · A100-4C" },
        ],
        current_node: "pve-a",
        target_node: null,
        direct: true,
      };
      mocks.vmListAll.mockResolvedValue({ data: [], count: 0 });
      mocks.specListAll.mockImplementation(async ({ status }) => (
        status === "approved" ? { data: [direct], count: 1 } : { data: [], count: 0 }
      ));

      await renderPage();
      await act(async () => { host.querySelector('[data-tab="approved"]').click(); });
      await flush();

      const row = () => [...host.querySelectorAll("button")].find((b) => b.textContent.includes("gpu-vm"));
      const directText = "管理員直接調整（執行者：Admin A）";
      expect(row().textContent).toContain("Owner O");
      expect(row().textContent).toContain(directText);

      await act(async () => { row().click(); });
      await flush();
      const header = host.querySelector("h2").parentElement;
      expect(header.textContent).toContain("Owner O");
      /* 詳情裡只寫一次（在理由框），後端固定的英文理由不出現在畫面上 */
      const detail = host.querySelector('[data-guide="request-review-detail"]');
      expect(detail.textContent.split(directText)).toHaveLength(2);
      expect(header.textContent).not.toContain(directText);
      expect(host.textContent).not.toContain("Direct GPU change by admin");
      /* 沒有審核過程：不顯示「審核備註（…審核）」那一塊 */
      expect(detail.textContent).not.toContain(zhT("RequestReviewPage.commentLabel"));
      expect(detail.textContent).not.toContain(zhT("RequestReviewPage.noReviewNote"));

      /* 擁有者的全名與執行的管理員都搜得到；搜不相干的字時這列會消失 */
      const input = host.querySelector(`input[placeholder="${zhT("RequestReviewPage.searchPlaceholder")}"]`);
      const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
      const search = async (text) => {
        await act(async () => {
          setter.call(input, text);
          input.dispatchEvent(new Event("input", { bubbles: true }));
        });
      };
      await search("nobody-matches-this");
      expect(row()).toBeUndefined();
      for (const text of ["Owner O", "Admin A"]) {
        await search(text);
        expect(row(), text).toBeDefined();
      }
    } finally {
      mocks.t = keyT;
    }
  });
});
