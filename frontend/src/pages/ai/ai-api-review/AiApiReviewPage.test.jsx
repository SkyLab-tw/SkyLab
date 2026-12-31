// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import AiApiReviewPage from "./AiApiReviewPage";

const mocks = vi.hoisted(() => ({
  listAllRequests: vi.fn(),
  reviewRequest: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/aiApi", () => ({
  AiApiService: {
    listAllRequests: mocks.listAllRequests,
    reviewRequest: mocks.reviewRequest,
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../hooks/useDialogPresence", () => ({
  default: (open) => ({ open, closing: false }),
}));
vi.mock("../../../components/Modal/Modal", () => ({
  default: ({ as: Tag = "div", onSubmit, title, description, children, actions }) => (
    <Tag role="dialog" onSubmit={onSubmit}>
      <h2>{title}</h2>
      {description && <p>{description}</p>}
      {children}
      <div>{actions}</div>
    </Tag>
  ),
}));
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

function request(id, status, createdAt, duration = "30d") {
  return {
    id,
    status,
    user_email: `${id}@example.edu`,
    api_key_name: `key-${id}`,
    purpose: "課堂作業",
    duration,
    created_at: createdAt,
    reviewed_at: null,
  };
}

let root;
let host;

/* TanStack Query 的通知排在 setTimeout(0)：先讓回應的 microtask 跑完（通知的 timer 才會先排進去），
   再等 timer tick 與 microtask；跑兩輪，涵蓋「回應 → 通知 → 重繪 → 下一個查詢」 */
async function settle() {
  for (let round = 0; round < 2; round += 1) {
    for (let i = 0; i < 8; i += 1) await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

const renderPage = () => root.render(withQueryClient(<AiApiReviewPage />));

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("AiApiReviewPage", () => {
  test("pending tab loads pending requests with a server-side status filter", async () => {
    const newest = Array.from({ length: 100 }, (_, i) => request(`a${i}`, "approved", "2026-09-20T00:00:00Z"));
    const oldPending = request("old", "pending", "2026-01-01T00:00:00Z");
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => {
      if (status === "pending") return { data: [oldPending], count: 1 };
      if (status === "approved") return { data: newest.slice(0, 1), count: 100 };
      if (status === "rejected") return { data: [], count: 0 };
      return { data: newest, count: 101 };
    });

    await act(async () => { renderPage(); });
    await act(settle);

    expect(mocks.listAllRequests).toHaveBeenCalledWith({ status: "pending", skip: 0, limit: 100 });
    expect(host.textContent).toContain("key-old");
    expect(host.querySelector('[data-tab="pending"]').dataset.badge).toBe("1");
    expect(host.querySelector('[data-tab="approved"]').dataset.badge).toBe("100");
    expect(host.querySelector('[data-tab="all"]').dataset.badge).toBe("101");
  });

  test("a late response from the previous tab does not overwrite the current tab", async () => {
    const pendingRow = request("p1", "pending", "2026-09-01T00:00:00Z");
    const approvedRow = request("ok1", "approved", "2026-09-02T00:00:00Z");
    const calls = [];
    mocks.listAllRequests.mockImplementation((params) => new Promise((resolve) => {
      calls.push({ params, resolve });
    }));
    const respond = (batch) => batch.forEach(({ params, resolve }) => {
      if (params?.status === "pending") resolve({ data: [pendingRow], count: 1 });
      else if (params?.status === "approved") resolve({ data: [approvedRow], count: 1 });
      else if (params?.status === "rejected") resolve({ data: [], count: 0 });
      else resolve({ data: [approvedRow, pendingRow], count: 2 });
    });

    await act(async () => { renderPage(); });
    const pendingBatch = calls.splice(0);
    expect(pendingBatch).toHaveLength(4);

    await act(async () => { host.querySelector('[data-tab="approved"]').click(); });
    const approvedBatch = calls.splice(0);
    /* 只有筆數上限變了的兩個分頁換 key 重抓（待審 100→1、已核准 1→100）；其餘兩個沿用原查詢 */
    expect(approvedBatch).toHaveLength(2);
    expect(approvedBatch.find(({ params }) => params?.status === "approved").params.limit).toBe(100);

    await act(async () => { respond(approvedBatch); });
    await act(settle);
    expect(host.textContent).toContain("key-ok1");

    await act(async () => { respond(pendingBatch); });
    await act(settle);

    expect(host.textContent).toContain("key-ok1");
    expect(host.textContent).not.toContain("key-p1");
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
  });

  test("a stale response from the previous tab does not clear the loading state of the current tab", async () => {
    const approvedRow = request("ok1", "approved", "2026-09-02T00:00:00Z");
    const calls = [];
    mocks.listAllRequests.mockImplementation((params) => new Promise((resolve) => {
      calls.push({ params, resolve });
    }));
    const respond = (batch) => batch.forEach(({ params, resolve }) => {
      if (params?.status === "approved") resolve({ data: [approvedRow], count: 1 });
      else resolve({ data: [], count: 0 });
    });

    await act(async () => { renderPage(); });
    const pendingBatch = calls.splice(0);

    await act(async () => { host.querySelector('[data-tab="approved"]').click(); });
    const approvedBatch = calls.splice(0);

    await act(async () => { respond(pendingBatch); });
    await act(settle);
    expect(host.querySelector('[data-testid="loading"]')).not.toBeNull();

    await act(async () => { respond(approvedBatch); });
    await act(settle);
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
    expect(host.textContent).toContain("key-ok1");
  });

  /* 批量列的按鈕（每列自己也有同名的通過／拒絕鈕，所以限定在批量列裡找） */
  const batchButton = (key) => [...host.querySelectorAll('[role="region"] button')]
    .find((button) => button.textContent.includes(key));
  const rowCheckboxes = () => [...host.querySelectorAll('tbody input[type="checkbox"]')];
  const submitDialog = async (comment) => {
    const dialog = host.querySelector('form[role="dialog"]');
    if (comment !== undefined) {
      const textarea = dialog.querySelector("textarea");
      const setValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
      await act(async () => {
        setValue.call(textarea, comment);
        textarea.dispatchEvent(new Event("input", { bubbles: true }));
      });
    }
    await act(async () => {
      dialog.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await act(settle);
  };

  test("pending rows can be checked and approved in bulk through the single-review endpoint", async () => {
    const pendingRows = [
      request("p1", "pending", "2026-09-02T00:00:00Z"),
      request("p2", "pending", "2026-09-01T00:00:00Z"),
    ];
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => {
      if (status === "pending") return { data: pendingRows, count: pendingRows.length };
      return { data: [], count: 0 };
    });
    mocks.reviewRequest.mockResolvedValue({});

    await act(async () => { renderPage(); });
    await act(settle);

    /* 兩列各一個勾選框＋表頭全選；還沒勾選時沒有批量列 */
    expect(rowCheckboxes()).toHaveLength(2);
    expect(host.querySelector('[role="region"]')).toBeNull();

    await act(async () => { host.querySelector('thead input[type="checkbox"]').click(); });
    expect(host.textContent).toContain("AiApiReviewPage.selectedCount");

    await act(async () => { batchButton("AiApiReviewPage.actionApprove").click(); });
    expect(host.textContent).toContain("AiApiReviewPage.batchApproveTitle");
    await submitDialog("同一門課");

    expect(mocks.reviewRequest).toHaveBeenCalledTimes(2);
    expect(mocks.reviewRequest).toHaveBeenCalledWith("p1", { status: "approved", review_comment: "同一門課" });
    expect(mocks.reviewRequest).toHaveBeenCalledWith("p2", { status: "approved", review_comment: "同一門課" });
    expect(mocks.toast.success).toHaveBeenCalledWith("AiApiReviewPage.batchApprovedToast");
    /* 做完取消勾選，批量列收起來 */
    expect(host.querySelector('[role="region"]')).toBeNull();
  });

  test("bulk reject keeps the failed request checked so it can be retried", async () => {
    const pendingRows = [
      request("p1", "pending", "2026-09-02T00:00:00Z"),
      request("p2", "pending", "2026-09-01T00:00:00Z"),
    ];
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => {
      if (status === "pending") return { data: pendingRows, count: pendingRows.length };
      return { data: [], count: 0 };
    });
    mocks.reviewRequest.mockImplementation(async (id) => {
      if (id === "p2") throw new Error("boom");
      return {};
    });

    await act(async () => { renderPage(); });
    await act(settle);
    await act(async () => { rowCheckboxes()[0].click(); });
    await act(async () => { rowCheckboxes()[1].click(); });
    await act(async () => { batchButton("AiApiReviewPage.actionReject").click(); });
    expect(host.textContent).toContain("AiApiReviewPage.batchRejectTitle");
    await submitDialog();

    expect(mocks.reviewRequest).toHaveBeenCalledWith("p1", { status: "rejected", review_comment: null });
    expect(mocks.toast.error).toHaveBeenCalledWith("AiApiReviewPage.batchRejectFailedKeptToast");
    expect(rowCheckboxes().map((box) => box.checked)).toEqual([false, true]);
    /* 失敗原因標在那一筆的列上 */
    const rows = [...host.querySelectorAll("tbody tr")];
    expect(rows[0].textContent).not.toContain("AiApiReviewPage.batchFailedReason");
    expect(rows[1].textContent).toContain("AiApiReviewPage.batchFailedReason");
  });

  /* 單筆審核對話框（Modal 替身渲染成 role="dialog" 的 div）：開列內按鈕、按確認鈕送出 */
  const openRowDialog = async (rowIndex, actionKey) => {
    const row = host.querySelectorAll("tbody tr")[rowIndex];
    const button = [...row.querySelectorAll("button")].find((candidate) => candidate.textContent.includes(actionKey));
    await act(async () => { button.click(); });
    await act(settle);
  };
  const submitReviewDialog = async () => {
    const dialog = host.querySelector('[role="dialog"]');
    const confirm = [...dialog.querySelectorAll("button")].find((candidate) => candidate.textContent.includes("AiApiReviewPage.confirmApprove") || candidate.textContent.includes("AiApiReviewPage.confirmReject"));
    await act(async () => { confirm.click(); });
    await act(settle);
  };

  test("duration is shown under the key name and in the single-review dialog", async () => {
    const pendingRow = { ...request("p1", "pending", "2026-09-02T00:00:00Z"), duration: "never" };
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => (
      status === "pending" ? { data: [pendingRow], count: 1 } : { data: [], count: 0 }
    ));
    /* 預設 mock 的 t 只回 key、不用參數；這個測試換成會把 value 帶進去的版本，才看得到期限映射結果 */
    const originalT = mocks.t;
    mocks.t = (key, params) => (params?.value !== undefined ? `${key}(${params.value})` : key);

    await act(async () => { renderPage(); });
    await act(settle);

    expect(host.textContent).toContain("AiApiReviewPage.colDuration(AiApiPage.durationOptionNever)");

    await openRowDialog(0, "AiApiReviewPage.actionApprove");
    expect(host.querySelector('[role="dialog"]').textContent).toContain("AiApiReviewPage.dialogDuration(AiApiPage.durationOptionNever)");
    mocks.t = originalT;
  });

  test("a pending request from a deleted applicant is marked and cannot be approved, but can still be rejected", async () => {
    const deletedRow = { ...request("p1", "pending", "2026-09-02T00:00:00Z"), applicant_deleted: true };
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => (
      status === "pending" ? { data: [deletedRow], count: 1 } : { data: [], count: 0 }
    ));

    await act(async () => { renderPage(); });
    await act(settle);

    expect(host.textContent).toContain("AiApiReviewPage.applicantDeleted");
    const row = host.querySelector("tbody tr");
    const approve = [...row.querySelectorAll("button")].find((candidate) => candidate.textContent.includes("AiApiReviewPage.actionApprove"));
    const reject = [...row.querySelectorAll("button")].find((candidate) => candidate.textContent.includes("AiApiReviewPage.actionReject"));
    expect(approve.disabled).toBe(true);
    expect(reject.disabled).toBe(false);
  });

  test("batch dialog lists each request with its duration", async () => {
    const pendingRow = { ...request("p1", "pending", "2026-09-02T00:00:00Z"), duration: "1d" };
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => (
      status === "pending" ? { data: [pendingRow], count: 1 } : { data: [], count: 0 }
    ));
    mocks.reviewRequest.mockResolvedValue({});

    await act(async () => { renderPage(); });
    await act(settle);
    await act(async () => { rowCheckboxes()[0].click(); });
    await act(async () => { batchButton("AiApiReviewPage.actionApprove").click(); });

    expect(host.textContent).toContain("AiApiPage.durationOption1d");
  });

  test("single review that fails because another admin already reviewed closes the dialog and refreshes", async () => {
    const pendingRow = request("p1", "pending", "2026-09-02T00:00:00Z");
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => {
      if (status === "pending") return { data: [pendingRow], count: 1 };
      if (status === undefined) return { data: [{ ...pendingRow, status: "approved" }], count: 1 };
      return { data: [], count: 0 };
    });
    mocks.reviewRequest.mockRejectedValue(new Error("already reviewed"));

    await act(async () => { renderPage(); });
    await act(settle);
    await openRowDialog(0, "AiApiReviewPage.actionApprove");
    await submitReviewDialog();

    expect(mocks.toast.error).toHaveBeenCalledWith("already reviewed");
    expect(mocks.listAllRequests).toHaveBeenCalledWith({ skip: 0, limit: 100 });
    expect(host.querySelector('[role="dialog"]')).toBeNull();
  });

  test("single review that fails while still pending keeps the dialog open for retry", async () => {
    const pendingRow = request("p1", "pending", "2026-09-02T00:00:00Z");
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => (
      status === "pending" || status === undefined ? { data: [pendingRow], count: 1 } : { data: [], count: 0 }
    ));
    mocks.reviewRequest.mockRejectedValue(new Error("network down"));

    await act(async () => { renderPage(); });
    await act(settle);
    await openRowDialog(0, "AiApiReviewPage.actionApprove");
    await submitReviewDialog();

    expect(mocks.toast.error).toHaveBeenCalledWith("network down");
    expect(host.querySelector('[role="dialog"]')).not.toBeNull();
  });

  test("bulk failure for a request already reviewed elsewhere drops its selection and reports it separately", async () => {
    const pendingRows = [
      request("p1", "pending", "2026-09-02T00:00:00Z"),
      request("p2", "pending", "2026-09-01T00:00:00Z"),
    ];
    /* p2 被其他管理員審完後就不在待審清單裡了：確認用的待審清單只剩 p1 */
    let p2Reviewed = false;
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => {
      if (status === "pending") {
        const data = p2Reviewed ? pendingRows.slice(0, 1) : pendingRows;
        return { data, count: data.length };
      }
      return { data: [], count: 0 };
    });
    mocks.reviewRequest.mockImplementation(async (id) => {
      if (id === "p2") {
        p2Reviewed = true;
        throw new Error("already reviewed");
      }
      return {};
    });

    await act(async () => { renderPage(); });
    await act(settle);
    await act(async () => { rowCheckboxes()[0].click(); });
    await act(async () => { rowCheckboxes()[1].click(); });
    await act(async () => { batchButton("AiApiReviewPage.actionReject").click(); });
    await submitDialog();

    expect(mocks.toast.error).toHaveBeenCalledWith("AiApiReviewPage.batchRejectFailedReviewedToast");
    /* p2 已經不在待審清單裡，重抓後只剩 p1、且沒有勾選 */
    expect(host.textContent).not.toContain("key-p2");
    expect(rowCheckboxes().map((box) => box.checked)).toEqual([false]);
    expect(host.textContent).not.toContain("AiApiReviewPage.batchFailedReason");
  });

  test("bulk failure with both reviewed-elsewhere and still-pending failures reports the kept ones too", async () => {
    const pendingRows = [
      request("p1", "pending", "2026-09-03T00:00:00Z"),
      request("p2", "pending", "2026-09-02T00:00:00Z"),
      request("p3", "pending", "2026-09-01T00:00:00Z"),
    ];
    /* p1 成功、p3 被其他管理員審完後都不在待審清單裡；p2 失敗但仍待審 */
    const removed = new Set();
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => {
      if (status === "pending") {
        const data = pendingRows.filter((row) => !removed.has(row.id));
        return { data, count: data.length };
      }
      return { data: [], count: 0 };
    });
    mocks.reviewRequest.mockImplementation(async (id) => {
      if (id === "p1") {
        removed.add(id);
        return {};
      }
      if (id === "p3") {
        removed.add(id);
        throw new Error("already reviewed");
      }
      throw new Error("boom");
    });

    await act(async () => { renderPage(); });
    await act(settle);
    await act(async () => { rowCheckboxes()[0].click(); });
    await act(async () => { rowCheckboxes()[1].click(); });
    await act(async () => { rowCheckboxes()[2].click(); });
    await act(async () => { batchButton("AiApiReviewPage.actionReject").click(); });
    await submitDialog();

    expect(mocks.toast.error).toHaveBeenCalledWith("AiApiReviewPage.batchRejectFailedReviewedKeptToast");
    /* 仍待審的 p2 保留勾選與原因標示；已被審核的 p3 消失 */
    expect(host.textContent).not.toContain("key-p3");
    expect(rowCheckboxes().map((box) => box.checked)).toEqual([true]);
    expect([...host.querySelectorAll("tbody tr")][0].textContent).toContain("AiApiReviewPage.batchFailedReason");
  });

  test("a batch failure reason is cleared when the same request is then reviewed singly", async () => {
    const pendingRows = [
      request("p1", "pending", "2026-09-02T00:00:00Z"),
      request("p2", "pending", "2026-09-01T00:00:00Z"),
    ];
    let failP2 = true;
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => (
      status === "pending" || status === undefined ? { data: pendingRows, count: pendingRows.length } : { data: [], count: 0 }
    ));
    mocks.reviewRequest.mockImplementation(async (id) => {
      if (id === "p2" && failP2) throw new Error("boom");
      return {};
    });

    await act(async () => { renderPage(); });
    await act(settle);
    await act(async () => { host.querySelector('[data-tab="all"]').click(); });
    await act(settle);
    await act(async () => { rowCheckboxes()[0].click(); });
    await act(async () => { rowCheckboxes()[1].click(); });
    await act(async () => { batchButton("AiApiReviewPage.actionApprove").click(); });
    await submitDialog();

    expect([...host.querySelectorAll("tbody tr")][1].textContent).toContain("AiApiReviewPage.batchFailedReason");

    failP2 = false;
    await openRowDialog(1, "AiApiReviewPage.actionApprove");
    await submitReviewDialog();

    expect(mocks.toast.success).toHaveBeenCalledWith("AiApiReviewPage.approveSuccess");
    expect([...host.querySelectorAll("tbody tr")][1].textContent).not.toContain("AiApiReviewPage.batchFailedReason");
  });

  test("more than one page of requests shows pagination and loads the next page with skip", async () => {
    const firstPage = request("p1", "pending", "2026-09-02T00:00:00Z");
    const secondPage = request("p2", "pending", "2026-09-01T00:00:00Z");
    mocks.listAllRequests.mockImplementation(async ({ status, skip } = {}) => {
      if (status === "pending") return skip === 100 ? { data: [secondPage], count: 250 } : { data: [firstPage], count: 250 };
      return { data: [], count: 0 };
    });

    await act(async () => { renderPage(); });
    await act(settle);

    expect(host.textContent).toContain("key-p1");
    expect(host.textContent).toContain("1 / 3");

    await act(async () => { host.querySelector('button[aria-label="Pagination.next"]').click(); });
    await act(settle);

    expect(mocks.listAllRequests).toHaveBeenCalledWith({ status: "pending", skip: 100, limit: 100 });
    expect(host.textContent).toContain("key-p2");
    expect(host.textContent).not.toContain("key-p1");
  });

  test("going to a page that fails to load shows the retry instead of resetting to the first page", async () => {
    const firstPage = request("p1", "pending", "2026-09-02T00:00:00Z");
    const pendingSkips = [];
    mocks.listAllRequests.mockImplementation(async ({ status, skip } = {}) => {
      if (status === "pending") {
        pendingSkips.push(skip);
        if (skip === 100) throw new Error("page 2 down");
        return { data: [firstPage], count: 250 };
      }
      return { data: [], count: 0 };
    });

    await act(async () => { root.render(withQueryClient(<AiApiReviewPage />, createTestQueryClient())); });
    await act(settle);
    expect(host.textContent).toContain("key-p1");

    await act(async () => { host.querySelector('button[aria-label="Pagination.next"]').click(); });
    await act(settle);

    expect(host.textContent).toContain("Error.retry");
    /* 只抓過 0 與 100：失敗時不能被推回第一頁再抓一次 0 */
    expect(pendingSkips).toEqual([0, 100]);
  });

  test("when the total shrinks from 101 to 100 on the second page, it returns to the first page", async () => {
    const firstPage = request("p1", "pending", "2026-09-02T00:00:00Z");
    const secondPage = request("p2", "pending", "2026-09-01T00:00:00Z");
    let pendingCount = 101;
    mocks.listAllRequests.mockImplementation(async ({ status, skip } = {}) => {
      if (status === "pending") {
        if (skip === 100) {
          return pendingCount > 100 ? { data: [secondPage], count: pendingCount } : { data: [], count: pendingCount };
        }
        return { data: [firstPage], count: pendingCount };
      }
      return { data: [], count: 0 };
    });
    const client = createTestQueryClient();

    await act(async () => { root.render(withQueryClient(<AiApiReviewPage />, client)); });
    await act(settle);
    await act(async () => { host.querySelector('button[aria-label="Pagination.next"]').click(); });
    await act(settle);
    expect(host.textContent).toContain("key-p2");
    expect(host.textContent).toContain("2 / 2");

    pendingCount = 100;
    await act(async () => { client.refetchQueries({ queryKey: ["aiApi", "allRequests"] }); });
    await act(settle);

    expect(host.textContent).toContain("key-p1");
    expect(host.textContent).not.toContain("key-p2");
  });

  test("when every batch review fails, the pending list is fetched once to confirm instead of once per failure", async () => {
    const pendingRows = [
      request("p1", "pending", "2026-09-03T00:00:00Z"),
      request("p2", "pending", "2026-09-02T00:00:00Z"),
      request("p3", "pending", "2026-09-01T00:00:00Z"),
    ];
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => (
      status === "pending" ? { data: pendingRows, count: pendingRows.length } : { data: [], count: 0 }
    ));
    mocks.reviewRequest.mockRejectedValue(new Error("public base url not set"));

    await act(async () => { renderPage(); });
    await act(settle);
    await act(async () => { host.querySelector('thead input[type="checkbox"]').click(); });
    await act(async () => { batchButton("AiApiReviewPage.actionReject").click(); });
    mocks.listAllRequests.mockClear();
    await submitDialog();

    /* 送出後待審清單的抓取只有兩次：一是確認失敗筆是否仍待審，一是批量結束後的重抓。
       若逐筆確認，三筆失敗就會多出三次待審清單抓取 */
    const pendingCalls = mocks.listAllRequests.mock.calls.filter(([params]) => params?.status === "pending" && params?.limit === 100);
    expect(pendingCalls).toHaveLength(2);
    expect(rowCheckboxes().map((box) => box.checked)).toEqual([true, true, true]);
    expect(mocks.toast.error).toHaveBeenCalledWith("AiApiReviewPage.batchRejectFailedKeptToast");
  });

  test("tabs without pending requests have no checkbox column", async () => {
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => {
      if (status === "approved") return { data: [request("a1", "approved", "2026-09-01T00:00:00Z")], count: 1 };
      return { data: [], count: 0 };
    });

    await act(async () => { renderPage(); });
    await act(settle);
    await act(async () => { host.querySelector('[data-tab="approved"]').click(); });
    await act(settle);

    expect(host.textContent).toContain("key-a1");
    expect(host.querySelectorAll('input[type="checkbox"]')).toHaveLength(0);
  });

  test("a failed first load shows a retry instead of an empty list and toasts once", async () => {
    const pendingRow = request("p1", "pending", "2026-09-01T00:00:00Z");
    let failing = true;
    mocks.listAllRequests.mockImplementation(async ({ status } = {}) => {
      if (failing) throw new Error("gateway down");
      return status === "pending" ? { data: [pendingRow], count: 1 } : { data: [], count: 0 };
    });

    await act(async () => { renderPage(); });
    await act(settle);
    expect(host.textContent).toContain("Error.retry");
    expect(host.textContent).not.toContain("AiApiReviewPage.emptyTitle");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error).toHaveBeenCalledWith("gateway down");

    failing = false;
    const retry = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("Error.retry"));
    await act(async () => { retry.click(); });
    await act(settle);
    expect(host.textContent).toContain("key-p1");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
  });

  describe("narrow table (useTableFit)", () => {
    const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
    let tableWidth;

    beforeEach(() => {
      /* happy-dom 沒有版面：表格區（data-guide="ai-review-table"）的寬度由測試指定 */
      Object.defineProperty(HTMLElement.prototype, "clientWidth", {
        configurable: true,
        get() { return this.getAttribute("data-guide") === "ai-review-table" ? tableWidth : 0; },
      });
    });

    afterEach(() => {
      if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
    });

    const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
    const firstRowCells = () => [...host.querySelector("tbody tr").children];

    async function renderAt(width, rows, tab = "pending") {
      tableWidth = width;
      mocks.listAllRequests.mockImplementation(async ({ status } = {}) => {
        const data = rows.filter((r) => !status || r.status === status);
        return { data, count: data.length };
      });
      await act(async () => { renderPage(); });
      await act(settle);
      if (tab !== "pending") {
        await act(async () => { host.querySelector(`[data-tab="${tab}"]`).click(); });
        await act(settle);
      }
    }

    test("at 1440 with the AI assistant open (567px) only key, status and actions stay; the rest folds into them", async () => {
      const pending = { ...request("p1", "pending", "2026-09-02T00:00:00Z"), user_full_name: "王小明" };
      await renderAt(567, [pending]);

      expect(headers()).toEqual(["", "AiApiReviewPage.colKeyName", "AiApiReviewPage.colStatus", "AiApiReviewPage.colActions"]);
      expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
      const [selectCell, keyCell, statusCell, actionsCell] = firstRowCells();
      expect(selectCell.querySelector('input[type="checkbox"]')).not.toBeNull();
      /* 申請者、用途收進金鑰名稱底下，用途的導覽錨點跟著搬 */
      expect(keyCell.textContent).toContain("key-p1");
      expect(keyCell.textContent).toContain("王小明 · p1@example.edu");
      expect(keyCell.querySelector('[data-guide="ai-review-purpose"]').textContent).toBe("課堂作業");
      /* 時間收進狀態底下；還沒審核就不寫審核時間 */
      expect(statusCell.textContent).toContain("AiApiReviewPage.colAppliedAt");
      expect(statusCell.textContent).not.toContain("AiApiReviewPage.colReviewedAt");
      expect(actionsCell.querySelector('[data-guide="ai-review-actions"]')).not.toBeNull();
    });

    test("times stay together: reviewed time goes under the applied time first, then both under the status", async () => {
      const approved = { ...request("a1", "approved", "2026-09-01T00:00:00Z"), reviewed_at: "2026-09-03T00:00:00Z" };

      /* 沒有待審的分頁不畫勾選欄：全部 1210px，只收審核時間剩 1040px */
      await renderAt(1100, [approved], "approved");
      expect(headers()).not.toContain("AiApiReviewPage.colReviewedAt");
      expect(headers()).toContain("AiApiReviewPage.colAppliedAt");
      const createdCell = firstRowCells()[headers().indexOf("AiApiReviewPage.colAppliedAt")];
      expect(createdCell.textContent).toContain("AiApiReviewPage.colReviewedAt");

      act(() => root.unmount());
      root = createRoot(host);
      await renderAt(1000, [approved], "approved");
      expect(headers()).not.toContain("AiApiReviewPage.colAppliedAt");
      const statusText = firstRowCells()[headers().indexOf("AiApiReviewPage.colStatus")].textContent;
      expect(statusText.indexOf("AiApiReviewPage.colAppliedAt")).toBeGreaterThan(-1);
      expect(statusText.indexOf("AiApiReviewPage.colReviewedAt")).toBeGreaterThan(statusText.indexOf("AiApiReviewPage.colAppliedAt"));
    });

    test("on a ~500px phone (448px) the fully folded table still does not fit, so rows become cards instead of scrolling", async () => {
      await renderAt(448, [request("p1", "pending", "2026-09-02T00:00:00Z")]);
      expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
    });

    describe("phone cards (325px)", () => {
      const regularCells = () => firstRowCells().filter((cell) => !cell.hasAttribute("data-card-part"));
      const detailLabels = () => [...host.querySelectorAll("[data-card-part='details'] dt")].map((dt) => dt.textContent);
      const detailValues = () => [...host.querySelectorAll("[data-card-part='details'] dd")].map((dd) => dd.textContent);
      const toggle = () => host.querySelector("[data-card-part='toggle'] button");

      test("a pending card: checkbox top-left, key name + 'applicant · applied date', status badge, approve/reject; purpose, reviewed time and comment expand in place", async () => {
        const pending = { ...request("p1", "pending", "2026-09-02T00:00:00Z"), user_full_name: "王小明" };
        await renderAt(325, [pending]);

        expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
        expect(host.querySelector("[data-card-part='select'] input[type='checkbox']")).not.toBeNull();
        const [keyCell, statusCell, actionsCell, ...rest] = regularCells();
        expect(rest).toHaveLength(0);
        expect(keyCell.textContent).toContain("key-p1");
        expect(keyCell.textContent).toContain("王小明");
        expect(keyCell.textContent).toContain("AiApiReviewPage.colAppliedAt");
        expect(keyCell.textContent).not.toContain("p1@example.edu");
        expect(keyCell.textContent).not.toContain("課堂作業");
        expect(statusCell.textContent).toBe("AiApiReviewPage.statusPending");
        expect(actionsCell.querySelectorAll('[data-guide="ai-review-actions"] button')).toHaveLength(2);

        /* 勾選框不算點卡片 */
        await act(async () => { host.querySelector("[data-card-part='select'] input").click(); });
        expect(toggle().getAttribute("aria-expanded")).toBe("false");

        await act(async () => { toggle().click(); });
        expect(detailLabels()).toEqual([
          "AiApiReviewPage.colPurpose", "AiApiReviewPage.colReviewedAt", "AiApiReviewPage.colComment",
        ]);
        expect(detailValues()).toEqual(["課堂作業", "AiApiReviewPage.notReviewed", "—"]);
      });

      test("a reviewed card has no buttons; its review comment is in the expanded details in full", async () => {
        const approved = {
          ...request("a1", "approved", "2026-09-01T00:00:00Z"),
          reviewed_at: "2026-09-03T00:00:00Z",
          review_comment: "已核准，請於期末前使用完畢",
        };
        await renderAt(325, [approved], "approved");

        expect(host.querySelector("[data-card-part='select']")).toBeNull();
        const [keyCell, statusCell, actionsCell] = regularCells();
        expect(statusCell.textContent).toBe("AiApiReviewPage.statusApproved");
        expect(actionsCell.textContent).toBe("");
        expect(host.querySelector("tbody").textContent).not.toContain("已核准");

        await act(async () => { keyCell.click(); });
        expect(detailValues().at(-1)).toBe("已核准，請於期末前使用完畢");
      });
    });
  });

  test("after a tab switch fails, a background retry keeps the error instead of flashing back to loading", async () => {
    /* 換分頁後新 key 失敗：TanStack v5 沒資料時重抓會把 status 改回 pending，還會把上一個 key 的
       佔位資料放回來；錯誤畫面要維持到這次的結果，不能閃成載入中，也不重複提醒 */
    const pendingRow = request("p1", "pending", "2026-09-01T00:00:00Z");
    const okResponse = (status) => (status === "pending" ? { data: [pendingRow], count: 1 } : { data: [], count: 0 });
    mocks.listAllRequests.mockImplementation(async ({ status, limit } = {}) => {
      if (status === "approved" && limit === 100) throw new Error("approved down");
      return okResponse(status);
    });
    const client = createTestQueryClient();

    await act(async () => { root.render(withQueryClient(<AiApiReviewPage />, client)); });
    await act(settle);
    expect(host.textContent).toContain("key-p1");

    await act(async () => { host.querySelector('[data-tab="approved"]').click(); });
    await act(settle);
    expect(host.textContent).toContain("Error.retry");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);

    let reject;
    mocks.listAllRequests.mockImplementation(({ status, limit } = {}) => {
      if (status === "approved" && limit === 100) return new Promise((_resolve, fail) => { reject = fail; });
      return Promise.resolve(okResponse(status));
    });
    act(() => { client.refetchQueries({ queryKey: ["aiApi", "allRequests"] }); });
    await act(settle);
    /* 重抓還在途中：錯誤畫面照樣在 */
    expect(reject).toBeTypeOf("function");
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
    expect(host.textContent).toContain("Error.retry");

    await act(async () => reject(new Error("approved down")));
    await act(settle);
    expect(host.textContent).toContain("Error.retry");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
  });
});
