// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeAll, beforeEach, describe, expect, test, vi } from "vitest";

import BatchReviewPage from "./BatchReviewPage";
import { batchProvisionKeys } from "../../../queries/batchProvision";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import i18n from "../../../i18n";

// en／ja 語系檔用到才載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* 班級的每週時段（後端 schedule_slots）：每週一 09:00–12:00 */
const MONDAY_MORNING = { id: "s-mon", weekday: 0, start_time: "09:00:00", end_time: "12:00:00" };

const mocks = vi.hoisted(() => ({
  listAll: vi.fn(),
  reviewClass: vi.fn(),
  getRecurrencePreview: vi.fn(),
  confirm: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/batchProvision", () => ({
  BatchProvisionService: {
    listAll: mocks.listAll,
    reviewClass: mocks.reviewClass,
    getRecurrencePreview: mocks.getRecurrencePreview,
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../../components/SegmentedControl/SegmentedControl", () => ({
  default: ({ options = [] }) => (
    <div>
      {options.map((option) => (
        <span key={option.value} data-tab={option.value} data-badge={option.badge} />
      ))}
    </div>
  ),
}));

/* 批次一定屬於某個班級（後端 teaching_class_id 必填）；沒指定時每筆各自一個班級 */
function job(id, status, createdAt, classId = `class-${id}`) {
  return {
    id,
    status,
    teaching_class_id: classId,
    teaching_class_name: `name-${classId}`,
    hostname_prefix: `prefix-${id}`,
    initiated_by_email: "teacher@example.edu",
    resource_type: "lxc",
    spec: { cores: 1, memory: 1024, rootfs_size: 8 },
    total: 1,
    done: 0,
    failed_count: 0,
    tasks: [],
    created_at: createdAt,
  };
}

let root;
let host;
/* 每個測試自己的 QueryClient；背景刷新在測試裡用 refreshList() 觸發（原本是 useAutoRefresh 的回呼） */
let client;

function refreshList() {
  return client.refetchQueries({ queryKey: batchProvisionKeys.all });
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<BatchReviewPage />, client)); });
}

async function flush() {
  await act(async () => {
    /* TanStack Query 以 macrotask 批次通知，先等一個 timer tick */
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 8; i += 1) await Promise.resolve();
  });
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

beforeEach(() => {
  vi.resetAllMocks();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("BatchReviewPage", () => {
  test("pending batches older than the newest list window still show up", async () => {
    const recent = Array.from({ length: 200 }, (_, i) => job(`c${i}`, "completed", "2026-09-20T00:00:00Z"));
    const oldPending = job("old", "pending_review", "2026-01-01T00:00:00Z");
    mocks.listAll.mockImplementation(async (params = {}) => (
      params.status === "pending_review" ? [oldPending] : recent
    ));

    await renderPage();
    await flush();

    expect(mocks.listAll).toHaveBeenCalledWith(expect.objectContaining({ status: "pending_review" }));
    expect(host.textContent).toContain("prefix-old");
    expect(host.querySelector('[data-tab="pending"]').dataset.badge).toBe("1");
  });

  test("a background refresh sent before a review does not bring back the reviewed batch", async () => {
    const pendingJob = job("j1", "pending_review", "2026-09-20T00:00:00Z");
    const approvedJob = { ...pendingJob, status: "queued" };
    const stale = deferred();
    mocks.listAll
      .mockResolvedValueOnce([pendingJob])
      .mockResolvedValueOnce([pendingJob])
      // 審核前送出的背景刷新（兩個請求共用同一份慢回應）
      .mockReturnValueOnce(stale.promise)
      .mockReturnValueOnce(stale.promise)
      .mockResolvedValue([approvedJob]);
    mocks.confirm.mockResolvedValue(true);
    mocks.reviewClass.mockResolvedValue([]);

    await renderPage();
    await flush();
    expect(host.textContent).toContain("prefix-j1");

    let refresh;
    act(() => { refresh = refreshList(); });

    await act(async () => { buttonByText("prefix-j1").click(); });
    await act(async () => { buttonByText("BatchReviewPage.approve").click(); });
    await flush();
    /* 審核一律以班級為單位：送的是班級 id，不是單一批次的 id */
    expect(mocks.reviewClass).toHaveBeenCalledWith("class-j1", expect.objectContaining({ decision: "approved" }));
    expect(host.textContent).not.toContain("prefix-j1");

    await act(async () => { stale.resolve([pendingJob]); await refresh; });
    await flush();
    expect(host.textContent).not.toContain("prefix-j1");
  });

  test("a background refresh during the first load joins it instead of firing a second request", async () => {
    const firstLoad = deferred();
    mocks.listAll.mockReturnValue(firstLoad.promise);

    await renderPage();
    expect(host.querySelector('[data-testid="loading"]')).toBeTruthy();
    expect(mocks.listAll).toHaveBeenCalledTimes(2);

    let refresh;
    act(() => { refresh = refreshList(); });
    expect(mocks.listAll).toHaveBeenCalledTimes(2);

    await act(async () => { firstLoad.resolve([job("late", "pending_review", "2026-09-20T00:00:00Z")]); await refresh; });
    await flush();
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
    expect(host.textContent).toContain("prefix-late");
  });

  test("a failed first load shows the error; a failed background refresh keeps the list", async () => {
    mocks.listAll.mockRejectedValue(new Error("boom"));

    await renderPage();
    await flush();
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
    expect(host.textContent).toContain("boom");

    mocks.listAll.mockResolvedValue([job("j1", "pending_review", "2026-09-20T00:00:00Z")]);
    await act(async () => { buttonByText("BatchReviewPage.retry").click(); });
    await flush();
    expect(host.textContent).not.toContain("boom");
    expect(host.textContent).toContain("prefix-j1");

    mocks.listAll.mockRejectedValue(new Error("pve down"));
    await act(async () => { await refreshList(); });
    await flush();
    expect(host.textContent).not.toContain("pve down");
    expect(host.textContent).toContain("prefix-j1");
  });

  test("machine nodes of one class are reviewed as one row, and every row is a class batch", async () => {
    mocks.listAll.mockResolvedValue([
      job("n1", "pending_review", "2026-09-20T00:00:00Z", "class-web"),
      job("n2", "pending_review", "2026-09-20T00:01:00Z", "class-web"),
      job("solo", "pending_review", "2026-09-19T00:00:00Z", "class-db"),
    ]);
    mocks.confirm.mockResolvedValue(true);
    mocks.reviewClass.mockResolvedValue([]);

    await renderPage();
    await flush();

    const rows = [...host.querySelectorAll('[data-guide="batch-review-row"]')];
    expect(rows).toHaveLength(2);
    /* 兩個節點併成一列，標題用班級名稱；只有一個節點的班級用主機名稱前綴 */
    expect(rows[0].textContent).toContain("BatchReviewPage.classGroupLabel");
    expect(rows[1].textContent).toContain("prefix-solo");

    await act(async () => { rows[1].click(); });
    await flush();
    const detail = host.querySelector('[data-guide="batch-review-detail"]');
    expect(detail.textContent).toContain("BatchReviewPage.typeClassBatch");

    await act(async () => { buttonByText("BatchReviewPage.reject").click(); });
    await flush();
    expect(mocks.reviewClass).toHaveBeenCalledWith("class-db", expect.objectContaining({ decision: "rejected" }));
  });

  test("the review comment shows its length only near the 500-character limit", async () => {
    mocks.listAll.mockResolvedValue([job("solo", "pending_review", "2026-09-19T00:00:00Z", "class-db")]);
    await renderPage();
    await flush();
    await act(async () => { host.querySelector('[data-guide="batch-review-row"]').click(); });
    await flush();

    const textarea = host.querySelector('[data-guide="batch-review-decision"] textarea');
    expect(textarea.maxLength).toBe(500);
    const type = async (text) => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
      await act(async () => {
        setter.call(textarea, text);
        textarea.dispatchEvent(new Event("input", { bubbles: true }));
      });
    };
    const counter = () => host.querySelector('[data-guide="batch-review-decision"] small');

    await type("x".repeat(450));
    expect(counter()).toBeNull();
    await type("x".repeat(451));
    expect(counter().textContent).toBe("451 / 500");
  });

  test("a class batch lists every weekly slot of the class and when its machines power on and off", async () => {
    const t = vi.spyOn(mocks, "t");
    mocks.listAll.mockResolvedValue([{
      ...job("r1", "pending_review", "2026-09-20T00:00:00Z"),
      // 一週兩次，時間不同；故意不照順序給
      schedule_slots: [
        { id: "s-thu", weekday: 3, start_time: "09:10:00", end_time: "12:00:00" },
        { id: "s-tue", weekday: 1, start_time: "13:10:00", end_time: "16:00:00" },
      ],
      boot_lead_minutes: 10,
      shutdown_grace_minutes: 30,
    }]);

    await renderPage();
    await flush();
    await act(async () => { buttonByText("prefix-r1").click(); });
    await flush();

    const detail = host.querySelector('[data-guide="batch-review-detail"]');
    expect(detail.textContent).toContain("每週二 13:10–16:00、週四 09:10–12:00");
    expect(t).toHaveBeenCalledWith("BatchReviewPage.recurBootWindow", { lead: 10, grace: 30 });
    t.mockRestore();
    expect(detail.textContent).toContain("BatchReviewPage.recurBootWindow");
    // 三個語系都有這句
    for (const lng of ["zh-TW", "en", "ja"]) {
      expect(i18n.getResource(lng, "resource", "BatchReviewPage.recurBootWindow"), lng).toBeTypeOf("string");
    }
    expect(i18n.t("BatchReviewPage.recurBootWindow", { ns: "resource", lead: 10, grace: 30 }))
      .toBe("上課前 10 分鐘開機，下課後 30 分鐘關機");
  });

  test("a batch without weekly slots has no schedule section", async () => {
    mocks.listAll.mockResolvedValue([job("r1", "pending_review", "2026-09-20T00:00:00Z")]);

    await renderPage();
    await flush();
    await act(async () => { buttonByText("prefix-r1").click(); });
    await flush();

    const detail = host.querySelector('[data-guide="batch-review-detail"]');
    expect(detail.textContent).not.toContain("BatchReviewPage.recurChipLabel");
    expect(detail.textContent).not.toContain("BatchReviewPage.recurPreviewToggle");
  });

  test("recurrence preview loads on demand once and re-expanding reuses it", async () => {
    mocks.listAll.mockResolvedValue([{
      ...job("r1", "pending_review", "2026-09-20T00:00:00Z"),
      schedule_slots: [MONDAY_MORNING],
    }]);
    const preview = deferred();
    mocks.getRecurrencePreview.mockReturnValue(preview.promise);

    await renderPage();
    await flush();
    await act(async () => { buttonByText("prefix-r1").click(); });
    await flush();
    expect(mocks.getRecurrencePreview).not.toHaveBeenCalled();

    await act(async () => { buttonByText("BatchReviewPage.recurPreviewToggle").click(); });
    await flush();
    expect(mocks.getRecurrencePreview).toHaveBeenCalledWith("r1", 5);
    expect(host.textContent).toContain("BatchReviewPage.previewLoading");

    await act(async () => {
      preview.resolve({ windows: [["2026-09-21T01:00:00Z", "2026-09-21T03:00:00Z"]] });
      await new Promise((resolve) => setTimeout(resolve, 30));
    });
    await flush();
    expect(host.textContent).not.toContain("BatchReviewPage.previewLoading");
    expect(host.querySelectorAll("ul li").length).toBeGreaterThan(0);

    // 收合再展開：沿用快取，不重抓
    await act(async () => { buttonByText("BatchReviewPage.recurPreviewToggle").click(); });
    await act(async () => { buttonByText("BatchReviewPage.recurPreviewToggle").click(); });
    await flush();
    expect(mocks.getRecurrencePreview).toHaveBeenCalledTimes(1);
  });

  test("a failed recurrence preview shows a toast and can be retried", async () => {
    mocks.listAll.mockResolvedValue([{
      ...job("r1", "pending_review", "2026-09-20T00:00:00Z"),
      schedule_slots: [MONDAY_MORNING],
    }]);
    mocks.getRecurrencePreview.mockRejectedValueOnce(new Error("preview down"));

    await renderPage();
    await flush();
    await act(async () => { buttonByText("prefix-r1").click(); });
    await act(async () => { buttonByText("BatchReviewPage.recurPreviewToggle").click(); });
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledWith("preview down");
    expect(host.textContent).not.toContain("BatchReviewPage.previewLoading");

    mocks.getRecurrencePreview.mockResolvedValue({ windows: [] });
    await act(async () => { buttonByText("BatchReviewPage.recurPreviewToggle").click(); });
    await flush();
    expect(mocks.getRecurrencePreview).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("BatchReviewPage.noScheduledWindows");
  });
});
