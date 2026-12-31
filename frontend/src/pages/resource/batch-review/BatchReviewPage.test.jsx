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
  default: ({ options = [], onChange }) => (
    <div>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          data-tab={option.value}
          data-badge={option.badge}
          onClick={() => onChange?.(option.value)}
        >
          {option.label}
        </button>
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
    /* 送出畫面看到的 job id，清單外的 job 不該被一起審掉 */
    expect(mocks.reviewClass).toHaveBeenCalledWith("class-db", expect.objectContaining({ decision: "rejected", job_ids: ["solo"] }));
  });

  test("a review of several nodes sends every job id shown on the row", async () => {
    mocks.listAll.mockResolvedValue([
      job("n1", "pending_review", "2026-09-20T00:00:00Z", "class-web"),
      job("n2", "pending_review", "2026-09-20T00:01:00Z", "class-web"),
    ]);
    mocks.confirm.mockResolvedValue(true);
    mocks.reviewClass.mockResolvedValue([]);

    await renderPage();
    await flush();
    await act(async () => { host.querySelector('[data-guide="batch-review-row"]').click(); });
    await act(async () => { buttonByText("BatchReviewPage.approve").click(); });
    await flush();

    expect(mocks.reviewClass).toHaveBeenCalledWith("class-web", expect.objectContaining({
      decision: "approved",
      job_ids: ["n1", "n2"],
    }));
  });

  test("a 409 from review refreshes the list and keeps the selection", async () => {
    mocks.listAll.mockResolvedValue([job("j1", "pending_review", "2026-09-20T00:00:00Z", "class-j1")]);
    mocks.confirm.mockResolvedValue(true);
    mocks.reviewClass.mockRejectedValue({ status: 409, message: "stale" });

    await renderPage();
    await flush();
    expect(mocks.listAll).toHaveBeenCalledTimes(2);
    await act(async () => { buttonByText("prefix-j1").click(); });
    await act(async () => { buttonByText("BatchReviewPage.approve").click(); });
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledWith("stale");
    /* 409 後重新抓清單（兩份查詢各重抓一次），選取不被清掉 */
    expect(mocks.listAll).toHaveBeenCalledTimes(4);
    expect(host.querySelector('[data-guide="batch-review-detail"]').textContent).toContain("prefix-j1");
  });

  test("switching rows while a review is in flight keeps the new selection", async () => {
    const inFlight = deferred();
    mocks.listAll.mockResolvedValue([
      job("a1", "pending_review", "2026-09-20T00:00:00Z", "class-a"),
      job("b1", "pending_review", "2026-09-20T00:01:00Z", "class-b"),
    ]);
    mocks.confirm.mockResolvedValue(true);
    mocks.reviewClass.mockReturnValue(inFlight.promise);

    await renderPage();
    await flush();
    await act(async () => { buttonByText("prefix-a1").click(); });
    await act(async () => { buttonByText("BatchReviewPage.approve").click(); });
    await flush();
    expect(mocks.reviewClass).toHaveBeenCalledTimes(1);

    /* A 班的回應還沒到，先點 B 班看內容 */
    await act(async () => { buttonByText("prefix-b1").click(); });
    await act(async () => { inFlight.resolve([]); });
    await flush();

    expect(host.querySelector('[data-guide="batch-review-detail"]').textContent).toContain("prefix-b1");
    expect(host.querySelector('[data-guide="batch-review-detail"]').textContent).not.toContain("BatchReviewPage.selectABatch");
  });

  test("rejected rounds of the same class stay separate rows with their own review notes", async () => {
    mocks.listAll.mockResolvedValue([
      {
        ...job("r2", "rejected", "2026-09-22T00:00:00Z", "class-web"),
        total: 30,
        reviewed_at: "2026-09-22T01:00:00Z",
        reviewer_id: "rev-2",
        reviewer_email: "b@example.edu",
        review_comment: "時段衝突",
      },
      {
        ...job("r1", "rejected", "2026-09-20T00:00:00Z", "class-web"),
        total: 30,
        reviewed_at: "2026-09-20T01:00:00Z",
        reviewer_id: "rev-1",
        reviewer_email: "a@example.edu",
        review_comment: "規格太大",
      },
    ]);

    await renderPage();
    await flush();
    await act(async () => { host.querySelector('[data-tab="rejected"]').click(); });
    await flush();

    const rows = [...host.querySelectorAll('[data-guide="batch-review-row"]')];
    expect(rows).toHaveLength(2);
    /* 新的一輪排在前面，台數是這一輪的 30 台，不是兩輪加起來的 60 台 */
    await act(async () => { rows[0].click(); });
    await flush();
    const detail = host.querySelector('[data-guide="batch-review-detail"]');
    expect(detail.textContent).toContain("時段衝突");
    expect(detail.textContent).not.toContain("規格太大");
    expect(detail.textContent).toContain("30");

    await act(async () => { rows[1].click(); });
    await flush();
    expect(host.querySelector('[data-guide="batch-review-detail"]').textContent).toContain("規格太大");
  });

  test("the OS / template row shows the source, not the teacher-given machine name", async () => {
    mocks.listAll.mockResolvedValue([
      {
        ...job("n1", "pending_review", "2026-09-20T00:00:00Z", "class-web"),
        spec: {
          cores: 1, memory: 1024, rootfs_size: 8,
          os_info: "n8n",
          ostemplate: "local:vztmpl/ubuntu-24.04-standard_24.04-1_amd64.tar.zst",
        },
      },
      {
        ...job("n2", "pending_review", "2026-09-20T00:01:00Z", "class-web"),
        spec: { cores: 2, memory: 2048, disk_size: 20, os_info: "資料庫", template_id: 9001 },
      },
    ]);

    await renderPage();
    await flush();
    await act(async () => { host.querySelector('[data-guide="batch-review-row"]').click(); });
    await flush();

    const detail = host.querySelector('[data-guide="batch-review-detail"]').textContent;
    /* 作業系統／範本列顯示來源，機器名另外一列顯示 */
    expect(detail).toContain("local:vztmpl/ubuntu-24.04-standard_24.04-1_amd64.tar.zst");
    expect(detail).toContain("Template #9001");
    expect(detail).toContain("BatchReviewPage.infoLabelMachineName");
    expect(detail).toContain("n8n ・ 資料庫");
  });

  test("the OS / template row prefers template_name over other source fallbacks", async () => {
    mocks.listAll.mockResolvedValue([
      {
        ...job("n1", "pending_review", "2026-09-20T00:00:00Z", "class-web"),
        spec: {
          cores: 2, memory: 2048, disk_size: 20,
          os_info: "n8n",
          template_name: "Ubuntu 24.04 教學範本",
          template_id: 9001,
        },
      },
    ]);

    await renderPage();
    await flush();
    await act(async () => { host.querySelector('[data-guide="batch-review-row"]').click(); });
    await flush();

    const detail = host.querySelector('[data-guide="batch-review-detail"]').textContent;
    /* 有範本名稱時顯示名稱，不退回 Template #9001；機器名仍在自己的列 */
    expect(detail).toContain("Ubuntu 24.04 教學範本");
    expect(detail).not.toContain("Template #9001");
    expect(detail).toContain("n8n");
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

  test("manual retry returns to the loading state while refetching instead of keeping the error screen", async () => {
    mocks.listAll.mockRejectedValue(new Error("boom"));

    await renderPage();
    await flush();
    expect(host.textContent).toContain("boom");
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();

    const retryLoad = deferred();
    mocks.listAll.mockReturnValue(retryLoad.promise);
    await act(async () => { buttonByText("BatchReviewPage.retry").click(); });
    await flush();
    /* 重試進行中要回到載入中，錯誤與重試鈕都不該還留在畫面上；兩份查詢都要重抓 */
    expect(mocks.listAll).toHaveBeenCalledTimes(4);
    expect(host.querySelector('[data-testid="loading"]')).toBeTruthy();
    expect(host.textContent).not.toContain("boom");
    expect(buttonByText("BatchReviewPage.retry")).toBeUndefined();

    await act(async () => { retryLoad.resolve([job("j1", "pending_review", "2026-09-20T00:00:00Z")]); });
    await flush();
    expect(host.textContent).toContain("prefix-j1");
  });

  test("selecting a row on a narrow viewport scrolls the detail pane into view", async () => {
    const originalMatchMedia = window.matchMedia;
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    const scrollIntoView = vi.fn();
    window.matchMedia = (query) => ({
      matches: query.includes("991.98"),
      media: query,
      addEventListener() {},
      removeEventListener() {},
    });
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      mocks.listAll.mockResolvedValue([job("j1", "pending_review", "2026-09-20T00:00:00Z")]);
      await renderPage();
      await flush();
      expect(scrollIntoView).not.toHaveBeenCalled();

      await act(async () => { buttonByText("prefix-j1").click(); });
      await flush();
      expect(scrollIntoView).toHaveBeenCalledTimes(1);
      expect(scrollIntoView).toHaveBeenCalledWith({ behavior: "smooth", block: "start" });
    } finally {
      if (originalMatchMedia) window.matchMedia = originalMatchMedia;
      else delete window.matchMedia;
      if (originalScrollIntoView) Element.prototype.scrollIntoView = originalScrollIntoView;
      else delete Element.prototype.scrollIntoView;
    }
  });

  test("clicking the already selected row on a narrow viewport scrolls the detail pane again", async () => {
    const originalMatchMedia = window.matchMedia;
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    const scrollIntoView = vi.fn();
    window.matchMedia = (query) => ({
      matches: query.includes("991.98"),
      media: query,
      addEventListener() {},
      removeEventListener() {},
    });
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      mocks.listAll.mockResolvedValue([job("j1", "pending_review", "2026-09-20T00:00:00Z")]);
      await renderPage();
      await flush();

      await act(async () => { buttonByText("prefix-j1").click(); });
      await flush();
      expect(scrollIntoView).toHaveBeenCalledTimes(1);

      /* 看完詳情捲回清單後再點同一列：選取沒變，仍要再捲回詳情 */
      await act(async () => { buttonByText("prefix-j1").click(); });
      await flush();
      expect(scrollIntoView).toHaveBeenCalledTimes(2);
      expect(scrollIntoView).toHaveBeenLastCalledWith({ behavior: "smooth", block: "start" });
    } finally {
      if (originalMatchMedia) window.matchMedia = originalMatchMedia;
      else delete window.matchMedia;
      if (originalScrollIntoView) Element.prototype.scrollIntoView = originalScrollIntoView;
      else delete Element.prototype.scrollIntoView;
    }
  });

  test("selecting a row on a wide viewport does not scroll the page", async () => {
    const originalMatchMedia = window.matchMedia;
    const originalScrollIntoView = Element.prototype.scrollIntoView;
    const scrollIntoView = vi.fn();
    window.matchMedia = (query) => ({
      matches: false,
      media: query,
      addEventListener() {},
      removeEventListener() {},
    });
    Element.prototype.scrollIntoView = scrollIntoView;
    try {
      mocks.listAll.mockResolvedValue([job("j1", "pending_review", "2026-09-20T00:00:00Z")]);
      await renderPage();
      await flush();
      await act(async () => { buttonByText("prefix-j1").click(); });
      await flush();
      expect(scrollIntoView).not.toHaveBeenCalled();
    } finally {
      if (originalMatchMedia) window.matchMedia = originalMatchMedia;
      else delete window.matchMedia;
      if (originalScrollIntoView) Element.prototype.scrollIntoView = originalScrollIntoView;
      else delete Element.prototype.scrollIntoView;
    }
  });

  test("clicking the already selected row keeps the review comment; switching rows clears it", async () => {
    mocks.listAll.mockResolvedValue([
      job("a1", "pending_review", "2026-09-20T00:00:00Z", "class-a"),
      job("b1", "pending_review", "2026-09-20T00:01:00Z", "class-b"),
    ]);

    await renderPage();
    await flush();
    await act(async () => { buttonByText("prefix-a1").click(); });
    await flush();

    const decisionTextarea = () => host.querySelector('[data-guide="batch-review-decision"] textarea');
    const type = async (text) => {
      const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
      await act(async () => {
        setter.call(decisionTextarea(), text);
        decisionTextarea().dispatchEvent(new Event("input", { bubbles: true }));
      });
    };

    await type("駁回原因：時段衝突");
    expect(decisionTextarea().value).toBe("駁回原因：時段衝突");

    /* 再點同一列：選取沒變，備註不能被清空 */
    await act(async () => { buttonByText("prefix-a1").click(); });
    await flush();
    expect(decisionTextarea().value).toBe("駁回原因：時段衝突");

    /* 換到別列才清空 */
    await act(async () => { buttonByText("prefix-b1").click(); });
    await flush();
    expect(decisionTextarea().value).toBe("");
  });
});
