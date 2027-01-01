// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import RecycleBinPage, { ADMIN_FIT_COLUMNS, FIT_COLUMNS } from "./RecycleBinPage";
import zhTW from "../../../locales/zh-TW/personal.json";
import en from "../../../locales/en/personal.json";
import ja from "../../../locales/ja/personal.json";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  restore: vi.fn(),
  purge: vi.fn(),
  confirm: vi.fn(),
  /* 帶參數時把參數接在 key 後面，斷言看得到筆數、原因這些值 */
  t: (key, options) => {
    if (!options) return key;
    const { ns: _ns, defaultValue: _defaultValue, ...rest } = options;
    return Object.keys(rest).length ? `${key} ${JSON.stringify(rest)}` : key;
  },
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../services/recycleBin", () => ({
  RecycleBinService: { list: mocks.list, restore: mocks.restore, purge: mocks.purge },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
/* 帶顯示時間的警告直接走 sonner（見 useRestoreNoticeToast）；跟其他通知記在同一組替身，順序才比得出來 */
vi.mock("sonner", () => ({ toast: mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));

const DAY = 24 * 60 * 60 * 1000;

function entry(kind, id, name, { detail = null, daysLeft = 20, by = null } = {}) {
  const expires = Date.now() + daysLeft * DAY;
  return {
    kind,
    id,
    name,
    detail,
    trashed_at: new Date(expires - 30 * DAY).toISOString(),
    expires_at: new Date(expires).toISOString(),
    trashed_by_name: by?.name ?? null,
    trashed_by_email: by?.email ?? null,
  };
}

const ITEMS = [
  entry("resource", "132", "web-lab-01", { detail: "VMID 132", daysLeft: 2.5 }),
  entry("template", "t-1", "ubuntu-24", { daysLeft: 0.4 }),
  entry("user_group", "g-1", "資管三甲", { daysLeft: 12.5 }),
];

const bin = (items, extra = {}) => ({ items, retention_days: 30, can_see_all: false, ...extra });

let root;
let host;

async function settle() {
  for (let round = 0; round < 3; round += 1) {
    for (let i = 0; i < 8; i += 1) await Promise.resolve();
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<RecycleBinPage />, createTestQueryClient())); });
  await act(settle);
}

const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
const rows = () => [...host.querySelectorAll("tbody tr")];
const rowFor = (name) => rows().find((row) => row.textContent.includes(name));
const buttonIn = (scope, text) => [...scope.querySelectorAll("button")].find((button) => button.textContent === text);
const batchButton = (text) => [...host.querySelectorAll('[role="region"] button')].find((button) => button.textContent.includes(text));
/* 來源篩選是 SegmentedControl：每段＝來源名稱＋數量徽章（happy-dom 沒有版面，不會收成下拉） */
const sourceFilter = () => host.querySelector('[role="group"][aria-label="RecycleBinPage.sourceLabel"]');
const sourceLabelKey = (value) => (value === "all" ? "RecycleBinPage.sourceAll" : `RecycleBinPage.kind.${value}`);
const segmentText = (button) => [...button.childNodes].filter((node) => node.nodeType === 3).map((node) => node.textContent).join("");
const sourceSegments = () => [...sourceFilter().querySelectorAll("button")]
  .map((button) => ({ label: segmentText(button), count: button.querySelector("span")?.textContent, pressed: button.getAttribute("aria-pressed") }));

async function chooseSource(value) {
  const button = [...sourceFilter().querySelectorAll("button")].find((segment) => segmentText(segment) === sourceLabelKey(value));
  await act(async () => { button.click(); });
  await act(settle);
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.list.mockResolvedValue(bin(ITEMS));
  mocks.restore.mockResolvedValue({ message: "ok" });
  mocks.purge.mockResolvedValue({ message: "ok" });
  mocks.confirm.mockResolvedValue(true);
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("RecycleBinPage", () => {
  test("lists each item with its detail line, a neutral source badge and the days left", async () => {
    await renderPage();

    expect(rows()).toHaveLength(3);
    const machine = rowFor("web-lab-01");
    expect(machine.textContent).toContain("VMID 132");
    const badge = [...machine.querySelectorAll("span")].find((span) => span.textContent === "RecycleBinPage.kind.resource");
    /* 來源是分類不是狀態：每種來源都是同一個中性灰 */
    expect(badge.className).toMatch(/muted/);
    const templateBadge = [...rowFor("ubuntu-24").querySelectorAll("span")].find((span) => span.textContent === "RecycleBinPage.kind.template");
    expect(templateBadge.className).toBe(badge.className);
    /* 操作欄一律靠右（樣式規範「表格」）：表頭與按鈕都標 data-align="end" */
    expect(host.querySelector("thead th:last-child").getAttribute("data-align")).toBe("end");
    expect(machine.querySelector("td:last-child").getAttribute("data-align")).toBe("end");

    /* 剩 2 天半算 2 天（只算完整的天數），3 天以內用警示色；不到一天另外寫 */
    const machineLeft = [...machine.querySelectorAll("span")].find((span) => span.textContent.startsWith("RecycleBinPage.daysLeft"));
    expect(machineLeft.textContent).toBe('RecycleBinPage.daysLeft {"count":2}');
    expect(machineLeft.className).toMatch(/remainingWarn/);
    expect(rowFor("ubuntu-24").textContent).toContain("RecycleBinPage.lessThanADay");
    const groupLeft = [...rowFor("資管三甲").querySelectorAll("span")].find((span) => span.textContent.startsWith("RecycleBinPage.daysLeft"));
    expect(groupLeft.textContent).toBe('RecycleBinPage.daysLeft {"count":12}');
    expect(groupLeft.className).not.toMatch(/remainingWarn/);
  });

  test("only admins (can_see_all) get the deleted-by column, showing the name, else the email, else a dash", async () => {
    await renderPage();
    expect(headers()).not.toContain("RecycleBinPage.colTrashedBy");

    act(() => root.unmount());
    root = createRoot(host);
    mocks.list.mockResolvedValue(bin([
      entry("resource", "132", "web-lab-01", { by: { name: "王小明", email: "a@example.com" } }),
      entry("feedback", "f-1", "畫面跑版", { by: { email: "b@example.com" } }),
      entry("user", "u-1", "c@example.com"),
    ], { can_see_all: true }));
    await renderPage();

    const column = headers().indexOf("RecycleBinPage.colTrashedBy");
    expect(column).toBeGreaterThan(-1);
    const deleters = rows().map((row) => row.children[column].textContent);
    expect(deleters).toEqual(["王小明", "b@example.com", "—"]);
  });

  test("the source filter lists All plus the sources present, in the fixed order, and narrows the list", async () => {
    await renderPage();

    expect(sourceSegments()).toEqual([
      { label: "RecycleBinPage.sourceAll", count: "3", pressed: "true" },
      { label: "RecycleBinPage.kind.resource", count: "1", pressed: "false" },
      { label: "RecycleBinPage.kind.template", count: "1", pressed: "false" },
      { label: "RecycleBinPage.kind.user_group", count: "1", pressed: "false" },
    ]);

    await chooseSource("template");
    expect(rows()).toHaveLength(1);
    expect(rows()[0].textContent).toContain("ubuntu-24");

    await chooseSource("all");
    expect(rows()).toHaveLength(3);
  });

  test("restoring a row calls the restore endpoint, toasts and refetches the list", async () => {
    await renderPage();
    expect(mocks.list).toHaveBeenCalledTimes(1);
    mocks.list.mockResolvedValue(bin(ITEMS.slice(1)));

    await act(async () => { buttonIn(rowFor("web-lab-01"), "RecycleBinPage.restore").click(); });
    await act(settle);

    expect(mocks.confirm).not.toHaveBeenCalled();
    expect(mocks.restore).toHaveBeenCalledWith("resource", "132");
    expect(mocks.toast.success).toHaveBeenCalledWith("RecycleBinPage.restored");
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(rowFor("web-lab-01")).toBeUndefined();
  });

  test("restoring an expired machine shows the server's notice as a long warning instead of plain success", async () => {
    const notice = "已還原，但這台機器已於 2026-12-10 到期，最快 7 天後會被永久刪除。要繼續使用，請儘快申請延期。";
    mocks.restore.mockResolvedValue({ message: "已還原", notice });
    await renderPage();

    await act(async () => { buttonIn(rowFor("web-lab-01"), "RecycleBinPage.restore").click(); });
    await act(settle);

    const [[message, options]] = mocks.toast.warning.mock.calls;
    expect(message).toBe(notice);
    /* 比一般通知（4 秒）久，也不可以把關閉鈕關掉 */
    expect(options.duration).toBeGreaterThanOrEqual(10000);
    expect(options.closeButton).not.toBe(false);
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.list).toHaveBeenCalledTimes(2);
  });

  test("batch restore also names the machines that need an extension, underneath the result", async () => {
    const machines = Array.from({ length: 7 }, (_, i) => entry("resource", String(200 + i), `lab-${i}`));
    mocks.list.mockResolvedValue(bin([...machines, entry("template", "t-1", "ubuntu-24")]));
    /* lab-0 沒事，其他六台已到期或快到期 */
    mocks.restore.mockImplementation(async (kind, id) => (
      { message: "ok", notice: kind === "resource" && id !== "200" ? "要申請延期" : null }
    ));
    await renderPage();

    await act(async () => { host.querySelector('thead input[type="checkbox"]').click(); });
    await act(async () => { batchButton("RecycleBinPage.restore").click(); });
    await act(settle);

    expect(mocks.toast.success).toHaveBeenCalledWith('RecycleBinPage.batchRestoredToast {"count":8}');
    expect(mocks.toast.warning).toHaveBeenCalledTimes(1);
    const [message, options] = mocks.toast.warning.mock.calls[0];
    expect(message).toContain('TrashToast.needsExtension {"count":6');
    /* 最多列五台，其餘寫台數；沒事的那台與範本不列 */
    expect(message).toContain('lab-1、lab-2、lab-3、lab-4、lab-5 TrashToast.needsExtensionMore');
    expect(message).not.toContain("lab-6");
    expect(message).not.toContain("lab-0");
    expect(message).not.toContain("ubuntu-24");
    expect(options.duration).toBeGreaterThanOrEqual(10000);
    /* 後跳的疊在上面：結果 4 秒後收起，警告還留著 */
    expect(mocks.toast.warning.mock.invocationCallOrder[0]).toBeLessThan(mocks.toast.success.mock.invocationCallOrder[0]);
  });

  test("a partly failed batch restore still warns about the machines that did come back", async () => {
    mocks.restore.mockImplementation(async (kind) => {
      if (kind === "template") throw { status: 409, message: "名稱已被使用" };
      return { message: "ok", notice: kind === "resource" ? "要申請延期" : null };
    });
    await renderPage();

    await act(async () => { host.querySelector('thead input[type="checkbox"]').click(); });
    await act(async () => { batchButton("RecycleBinPage.restore").click(); });
    await act(settle);

    expect(mocks.toast.warning.mock.calls[0][0]).toContain('TrashToast.needsExtension {"count":1,"names":"web-lab-01"}');
    expect(mocks.toast.error).toHaveBeenCalledWith(
      'RecycleBinPage.batchRestorePartialToast {"succeeded":2,"failed":1,"reason":"名稱已被使用"}',
    );
    expect(mocks.toast.warning.mock.invocationCallOrder[0]).toBeLessThan(mocks.toast.error.mock.invocationCallOrder[0]);
  });

  test("a refused restore shows the server's message", async () => {
    mocks.restore.mockRejectedValue({ status: 409, message: "名稱已被新的範本使用" });
    await renderPage();

    await act(async () => { buttonIn(rowFor("ubuntu-24"), "RecycleBinPage.restore").click(); });
    await act(settle);

    expect(mocks.restore).toHaveBeenCalledWith("template", "t-1");
    expect(mocks.toast.error).toHaveBeenCalledWith("名稱已被新的範本使用");
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });

  test("purging asks first; machines get the PVE warning, other items the generic one", async () => {
    await renderPage();

    await act(async () => { buttonIn(rowFor("web-lab-01"), "RecycleBinPage.purge").click(); });
    await act(settle);
    expect(mocks.confirm).toHaveBeenLastCalledWith(expect.objectContaining({
      message: "RecycleBinPage.purgeMessageResource",
      danger: true,
    }));
    expect(mocks.purge).toHaveBeenCalledWith("resource", "132");
    expect(mocks.toast.success).toHaveBeenCalledWith("RecycleBinPage.purged");

    await act(async () => { buttonIn(rowFor("資管三甲"), "RecycleBinPage.purge").click(); });
    await act(settle);
    expect(mocks.confirm).toHaveBeenLastCalledWith(expect.objectContaining({ message: "RecycleBinPage.purgeMessage" }));
    expect(mocks.purge).toHaveBeenLastCalledWith("user_group", "g-1");
  });

  test("cancelling the purge confirmation sends nothing", async () => {
    mocks.confirm.mockResolvedValue(false);
    await renderPage();

    await act(async () => { buttonIn(rowFor("ubuntu-24"), "RecycleBinPage.purge").click(); });
    await act(settle);

    expect(mocks.confirm).toHaveBeenCalledTimes(1);
    expect(mocks.purge).not.toHaveBeenCalled();
  });

  test("batch restore goes one request at a time, then toasts and clears the selection", async () => {
    let inFlight = 0;
    let maxInFlight = 0;
    mocks.restore.mockImplementation(async () => {
      inFlight += 1;
      maxInFlight = Math.max(maxInFlight, inFlight);
      await new Promise((resolve) => setTimeout(resolve, 0));
      inFlight -= 1;
      return { message: "ok" };
    });
    await renderPage();

    await act(async () => { host.querySelector('thead input[type="checkbox"]').click(); });
    expect(host.textContent).toContain('RecycleBinPage.selectedCount {"count":3}');

    await act(async () => { batchButton("RecycleBinPage.restore").click(); });
    await act(settle);

    expect(mocks.restore.mock.calls).toEqual([["resource", "132"], ["template", "t-1"], ["user_group", "g-1"]]);
    expect(maxInFlight).toBe(1);
    expect(mocks.toast.success).toHaveBeenCalledWith('RecycleBinPage.batchRestoredToast {"count":3}');
    expect(mocks.toast.warning).not.toHaveBeenCalled();
    expect(host.querySelector('[role="region"]')).toBeNull();
    expect(mocks.list).toHaveBeenCalledTimes(2);
  });

  test("batch purge confirms with the count and machine note, reports partial failures with the first reason", async () => {
    mocks.purge.mockImplementation(async (kind) => {
      if (kind === "template") throw { status: 409, message: "範本仍在使用中" };
      return { message: "ok" };
    });
    await renderPage();

    const checkboxes = [...host.querySelectorAll('tbody input[type="checkbox"]')];
    await act(async () => { checkboxes[0].click(); });
    await act(async () => { checkboxes[1].click(); });
    await act(async () => { batchButton("RecycleBinPage.purge").click(); });
    await act(settle);

    const options = mocks.confirm.mock.calls[0][0];
    expect(options.title).toBe('RecycleBinPage.batchPurgeTitle {"count":2}');
    expect(options.message).toContain('RecycleBinPage.batchPurgeMessage {"count":2}');
    expect(options.message).toContain("RecycleBinPage.batchPurgeResourceNote");
    expect(options.message).toContain("web-lab-01");
    expect(options.danger).toBe(true);

    expect(mocks.purge.mock.calls).toEqual([["resource", "132"], ["template", "t-1"]]);
    expect(mocks.toast.error).toHaveBeenCalledWith(
      'RecycleBinPage.batchPurgePartialToast {"succeeded":1,"failed":1,"reason":"範本仍在使用中"}',
    );
    expect(host.querySelector('[role="region"]')).toBeNull();
    expect(mocks.list).toHaveBeenCalledTimes(2);
  });

  test("batch purge counts a child already removed with its parent (404) as done, not as a failure", async () => {
    mocks.list.mockResolvedValue(bin([
      entry("course_environment", "env-1", "教學環境"),
      entry("course_environment_file", "file-1", "講義.pdf"),
      entry("judge_session", "session-1", "檢查對話"),
      entry("judge_script", "script-1", "檢查腳本"),
    ]));
    /* 上層先送出時，附屬項目被連帶刪除，後續送出回 404 */
    mocks.purge.mockImplementation(async (kind) => {
      if (kind === "course_environment_file" || kind === "judge_script") {
        throw { status: 404, message: "找不到項目" };
      }
      return { message: "ok" };
    });
    await renderPage();

    await act(async () => { host.querySelector('thead input[type="checkbox"]').click(); });
    await act(async () => { batchButton("RecycleBinPage.purge").click(); });
    await act(settle);

    expect(mocks.purge.mock.calls).toEqual([
      ["course_environment", "env-1"],
      ["course_environment_file", "file-1"],
      ["judge_session", "session-1"],
      ["judge_script", "script-1"],
    ]);
    expect(mocks.toast.success).toHaveBeenCalledWith('RecycleBinPage.batchPurgedToast {"count":4}');
    expect(mocks.toast.error).not.toHaveBeenCalled();
  });

  test("batch purge counts only cascade-purged children (404) as done; a 404 for other kinds is a failure", async () => {
    mocks.list.mockResolvedValue(bin([
      entry("backup", "132", "備份檔"),
      entry("course_environment_file", "file-1", "講義.pdf"),
    ]));
    /* 兩筆都回 404：附屬文件是被上層連帶刪除（算成功），備份的 404 可能是
       PVE 連線斷線、備份仍留在回收桶（算失敗） */
    mocks.purge.mockRejectedValue({ status: 404, message: "Resource 132 not found" });
    await renderPage();

    await act(async () => { host.querySelector('thead input[type="checkbox"]').click(); });
    await act(async () => { batchButton("RecycleBinPage.purge").click(); });
    await act(settle);

    expect(mocks.purge.mock.calls).toEqual([
      ["backup", "132"],
      ["course_environment_file", "file-1"],
    ]);
    expect(mocks.toast.error).toHaveBeenCalledWith(
      'RecycleBinPage.batchPurgePartialToast {"succeeded":1,"failed":1,"reason":"Resource 132 not found"}',
    );
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });

  test("while a batch purge is running, the progress stays, selection and paging are locked, and the batch keeps going", async () => {
    mocks.list.mockResolvedValue(bin(
      Array.from({ length: 120 }, (_, index) => entry("resource", String(7000 + index), `lab-vm-${index}`)),
      { can_see_all: true },
    ));
    /* 第一筆卡住，讓批量停在進行中；其餘放行 */
    let release;
    const gate = new Promise((resolve) => { release = resolve; });
    let first = true;
    mocks.purge.mockImplementation(async () => {
      if (first) {
        first = false;
        await gate;
      }
      return { message: "ok" };
    });
    await renderPage();

    await act(async () => { host.querySelector('thead input[type="checkbox"]').click(); });
    await act(async () => { batchButton("RecycleBinPage.purge").click(); });
    await act(settle);

    /* 進度列還在（不是換回篩選與搜尋），分頁列拿掉，勾選框停用 */
    expect(host.textContent).toContain('RecycleBinPage.batchPurging {"action":"purge","done":0,"total":50}');
    expect(host.querySelector('nav[aria-label="Pagination.navLabel"]')).toBeNull();
    expect(host.querySelector('thead input[type="checkbox"]').disabled).toBe(true);
    expect([...host.querySelectorAll('tbody input[type="checkbox"]')].every((checkbox) => checkbox.disabled)).toBe(true);
    /* 點整列也不能取消勾選 */
    await act(async () => { rows()[0].click(); });
    await act(settle);
    expect(host.querySelector('tbody input[type="checkbox"]').checked).toBe(true);
    expect(rows()).toHaveLength(50);
    expect(rows()[0].textContent).toContain("lab-vm-0");

    await act(async () => { release(); });
    await act(settle);

    expect(mocks.purge).toHaveBeenCalledTimes(50);
    expect(mocks.toast.success).toHaveBeenCalledWith('RecycleBinPage.batchPurgedToast {"count":50}');
    expect(mocks.toast.error).not.toHaveBeenCalled();
    expect(host.querySelector('[role="region"]')).toBeNull();
    expect(host.querySelector('nav[aria-label="Pagination.navLabel"]')).not.toBeNull();
  });

  test("the header says how long deleted items are kept (server's retention); an empty bin only says it is empty", async () => {
    mocks.list.mockResolvedValue(bin([], { retention_days: 14 }));
    await renderPage();

    expect(host.querySelector("table")).toBeNull();
    expect(host.textContent).toContain('RecycleBinPage.subtitle {"days":14}');
    expect(host.textContent).toContain("RecycleBinPage.emptyTitle");
    /* 空的時候沒有東西可篩：不出現來源篩選與搜尋 */
    expect(host.querySelector("select")).toBeNull();
    expect(host.querySelector("input[aria-label^='RecycleBinPage.search']")).toBeNull();
  });

  test("a failed first load shows a retry and toasts once", async () => {
    mocks.list.mockRejectedValue(new Error("gateway down"));
    await renderPage();

    expect(host.textContent).toContain("Error.retry");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error).toHaveBeenCalledWith("gateway down");
  });

  test("search matches name and detail; admins can also search by who deleted it", async () => {
    mocks.list.mockResolvedValue(bin([
      entry("resource", "132", "web-lab-01", { detail: "VMID 132", by: { name: "王小明", email: "wang@campus.edu.tw" } }),
      entry("template", "t-1", "ubuntu-24", { by: { name: "陳美玲", email: "chen@campus.edu.tw" } }),
    ], { can_see_all: true }));
    await renderPage();
    const search = host.querySelector("input[aria-label^='RecycleBinPage.search']");
    expect(search.placeholder).toBe("RecycleBinPage.searchPlaceholderAdmin");

    const type = async (value) => {
      await act(async () => {
        const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
        setter.call(search, value);
        search.dispatchEvent(new Event("input", { bubbles: true }));
      });
      await act(settle);
    };
    await type("132");
    expect(rows().map((row) => row.textContent.includes("web-lab-01"))).toEqual([true]);
    await type("chen@");
    expect(rows().map((row) => row.textContent.includes("ubuntu-24"))).toEqual([true]);
    await type("沒有這個");
    expect(rows()).toHaveLength(0);
    expect(host.textContent).toContain("RecycleBinPage.noMatch");
    await act(async () => { buttonIn(host, "search_offEmptyState.clearFilters").click(); });
    await act(settle);
    expect(rows()).toHaveLength(2);
    expect(search.value).toBe("");
  });

  test("the source filter only appears when there are at least two sources", async () => {
    mocks.list.mockResolvedValue(bin([
      entry("resource", "132", "web-lab-01"),
      entry("resource", "133", "web-lab-02"),
    ]));
    await renderPage();
    expect(sourceFilter()).toBeNull();
    expect(host.querySelector("input[aria-label^='RecycleBinPage.search']").placeholder).toBe("RecycleBinPage.searchPlaceholder");
  });

  test("long bins are paged 50 at a time; select-all only takes the page on screen", async () => {
    mocks.list.mockResolvedValue(bin(
      Array.from({ length: 120 }, (_, index) => entry("resource", String(7000 + index), `lab-vm-${index}`)),
      { can_see_all: true },
    ));
    await renderPage();
    expect(rows()).toHaveLength(50);
    expect(host.textContent).toContain('RecycleBinPage.paginationInfo {"count":120}');

    const selectAll = host.querySelector('thead [role="checkbox"], thead input[type="checkbox"]');
    await act(async () => { selectAll.click(); });
    await act(settle);
    expect(host.textContent).toContain('RecycleBinPage.selectedCount {"count":50}');
  });
});

describe("RecycleBinPage source column width", () => {
  /* 不量 DOM：依徽章的實際樣式估算來源文字需要的欄寬。徽章字級約 13px，
     CJK 字（含平假名、片假名）一字約 13px，拉丁大寫 8px、小寫與數字 7px、空白 4px；
     徽章左右內距各 10px，再加儲存格左內距 16px。 */
  function estimatedKindWidth(text) {
    let textWidth = 0;
    for (const ch of text) {
      const cp = ch.codePointAt(0);
      /* 平假名、片假名（含長音符 ー）與漢字、韓文一律按全形寬算 */
      const isCjk = (cp >= 0x3040 && cp <= 0x30ff) || (cp >= 0x31f0 && cp <= 0x31ff)
        || (cp >= 0x4e00 && cp <= 0x9fff) || (cp >= 0xac00 && cp <= 0xd7a3)
        || (cp >= 0xf900 && cp <= 0xfaff) || cp >= 0xff00;
      if (isCjk) {
        textWidth += 13;
      } else if (ch === " ") {
        textWidth += 4;
      } else if (ch >= "A" && ch <= "Z") {
        textWidth += 8;
      } else {
        textWidth += 7;
      }
    }
    return textWidth + 20 + 16;
  }

  test("the kind column fits the longest source label in every locale", () => {
    const labels = [zhTW, en, ja].flatMap((locale) => Object.entries(locale)
      .filter(([key]) => key.startsWith("RecycleBinPage.kind."))
      .map(([, value]) => value));
    expect(labels.length).toBeGreaterThan(0);
    const widest = Math.max(...labels.map(estimatedKindWidth));
    /* 舊的 140px 放不下最長的來源文字，徽章會蓋到右邊的刪除者 */
    expect(widest).toBeGreaterThan(140);
    for (const columns of [FIT_COLUMNS, ADMIN_FIT_COLUMNS]) {
      expect(columns.find((column) => column.id === "kind").width).toBeGreaterThanOrEqual(widest);
    }
  });
});
