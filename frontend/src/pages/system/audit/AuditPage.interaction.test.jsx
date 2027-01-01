// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import AuditPage, { todayDateStr } from "./AuditPage";
import { createQueryClient } from "../../../queries/queryClient";
import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  stats: vi.fn(),
  actions: vi.fn(),
  users: vi.fn(),
  exportCsv: vi.fn(),
  confirm: vi.fn(),
  downloadBlob: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/auditLogs", () => ({
  AuditLogsService: {
    list: mocks.list,
    stats: mocks.stats,
    actions: mocks.actions,
    users: mocks.users,
    exportCsv: mocks.exportCsv,
  },
}));
vi.mock("../../../services/api", () => ({ downloadBlob: mocks.downloadBlob }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <div>{children}</div> }));
vi.mock("../../../components/ErrorState/ErrorState", () => ({
  default: ({ onRetry }) => <button type="button" data-testid="load-error" onClick={onRetry}>retry</button>,
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

function deferred() {
  let resolve;
  const promise = new Promise((r) => { resolve = r; });
  return { promise, resolve };
}

function statsWith(total) {
  return { total, danger: 0, login_failed: 0, active_users: 0 };
}

let host;
let root;
const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");

/* happy-dom 沒有版面：指定表格區（data-guide="audit-table"）的寬度，useTableFit 才會收欄 */
function setTableWidth(width) {
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.getAttribute("data-guide") === "audit-table" ? width : 0; },
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue({ data: [], count: 0 });
  mocks.actions.mockResolvedValue([]);
  mocks.users.mockResolvedValue([]);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
  else delete HTMLElement.prototype.clientWidth;
});

/* TanStack Query 以 macrotask 批次通知，先等一個 timer tick 再看畫面 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
  });
}

async function setDate(input, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function dateInputs() {
  return [...host.querySelectorAll('input[type="date"]')];
}

/* 日期欄要先 focus 才能開始一次編輯：onFocus 時才會記住起訖原值 */
async function focusDate(input) {
  await act(async () => {
    input.focus();
    input.dispatchEvent(new Event("focus", { bubbles: true }));
  });
}

async function pickAction(value) {
  const actionSelect = host.querySelector("select");
  await act(async () => {
    actionSelect.value = value;
    actionSelect.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await flush();
}

async function clickExport() {
  await act(async () => {
    host.querySelector('[data-guide="audit-export"]').click();
  });
  await flush();
}

function shownTotal() {
  const label = [...host.querySelectorAll("span")].find((el) => el.textContent === "AuditPage.statTotal");
  return label?.nextElementSibling?.textContent;
}

test("連續改日期時，較晚回來的舊區間摘要不會蓋掉新區間的", async () => {
  const older = deferred();
  const newer = deferred();
  mocks.stats
    .mockResolvedValueOnce(statsWith(1))
    .mockReturnValueOnce(older.promise)
    .mockReturnValueOnce(newer.promise);

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  expect(shownTotal()).toBe("1");

  const startInput = host.querySelector('input[type="date"]');
  await setDate(startInput, "2025-01-01");
  await setDate(startInput, "2025-02-01");
  expect(mocks.stats).toHaveBeenCalledTimes(3);
  /* 新區間還沒回來前先留著上一個區間的數字，不閃掉 */
  await flush();
  expect(shownTotal()).toBe("1");

  await act(async () => newer.resolve(statsWith(30)));
  await flush();
  await act(async () => older.resolve(statsWith(999)));
  await flush();

  expect(shownTotal()).toBe("30");
});

test("結束欄逐位輸入日的中間值把起始拖走後，打完合法的值會把起始還原", async () => {
  mocks.stats.mockResolvedValue(statsWith(1));
  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();

  await focusDate(dateInputs()[0]);
  await setDate(dateInputs()[0], "2026-12-10");
  await flush();
  await focusDate(dateInputs()[1]);
  await setDate(dateInputs()[1], "2026-12-20");
  await flush();

  /* 同一次編輯：先打到中間值 2026-12-01（起始被連動），再打完 2026-12-15 */
  await focusDate(dateInputs()[1]);
  await setDate(dateInputs()[1], "2026-12-01");
  await flush();
  expect(dateInputs()[0].value).toBe("2026-12-01");
  await setDate(dateInputs()[1], "2026-12-15");
  await flush();
  expect(dateInputs()[0].value).toBe("2026-12-10");
  expect(dateInputs()[1].value).toBe("2026-12-15");
});

test("起始欄逐位輸入的中間值把結束拖走後，打完合法的值會把結束還原", async () => {
  mocks.stats.mockResolvedValue(statsWith(1));
  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();

  await focusDate(dateInputs()[0]);
  await setDate(dateInputs()[0], "2026-09-01");
  await flush();
  await focusDate(dateInputs()[1]);
  await setDate(dateInputs()[1], "2026-10-05");
  await flush();

  await focusDate(dateInputs()[0]);
  await setDate(dateInputs()[0], "2026-11-01");
  await flush();
  expect(dateInputs()[1].value).toBe("2026-11-01");
  await setDate(dateInputs()[0], "2026-09-20");
  await flush();
  expect(dateInputs()[0].value).toBe("2026-09-20");
  expect(dateInputs()[1].value).toBe("2026-10-05");
});

test("日期欄的上限是今天", async () => {
  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();

  const inputs = [...host.querySelectorAll('input[type="date"]')];
  expect(inputs).toHaveLength(2);
  for (const input of inputs) expect(input.getAttribute("max")).toBe(todayDateStr());
});

test("切回視窗背景重抓失敗一次，同一區間的摘要卡保留", async () => {
  const client = createQueryClient({
    queries: { retry: false, staleTime: 0, gcTime: 0, refetchInterval: false, refetchOnWindowFocus: true },
  });
  mocks.stats.mockResolvedValueOnce(statsWith(1)).mockRejectedValueOnce(new Error("502"));

  await act(async () => root.render(withQueryClient(<AuditPage />, client)));
  await flush();
  expect(shownTotal()).toBe("1");

  /* TanStack Query 的 focusManager 只監聽 visibilitychange，focus 事件不會觸發重抓 */
  await act(async () => { window.dispatchEvent(new Event("visibilitychange")); });
  await flush();
  expect(mocks.stats).toHaveBeenCalledTimes(2);
  expect(shownTotal()).toBe("1");
});

test("摘要抓不到就把卡片收掉", async () => {
  mocks.stats
    .mockResolvedValueOnce(statsWith(1))
    .mockRejectedValueOnce(new Error("503"));

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  expect(shownTotal()).toBe("1");

  await setDate(host.querySelector('input[type="date"]'), "2025-01-01");
  await flush();
  expect(shownTotal()).toBeUndefined();
});

test("換篩選時保留上一組清單（半透明）直到新資料回來，較晚回來的舊條件結果不會蓋掉", async () => {
  const older = deferred();
  const newer = deferred();
  const row = (id) => ({ id, created_at: "2026-09-01T00:00:00Z", action: `act-${id}`, details: `detail-${id}` });
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.actions.mockResolvedValue([{ value: "a1" }, { value: "a2" }]);
  mocks.list
    .mockResolvedValueOnce({ data: [row("first")], count: 1 })
    .mockReturnValueOnce(older.promise)
    .mockReturnValueOnce(newer.promise);

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  expect(host.textContent).toContain("detail-first");

  const actionSelect = host.querySelector("select");
  await act(async () => {
    actionSelect.value = "a1";
    actionSelect.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await flush();
  expect(host.textContent).toContain("detail-first");
  expect(host.querySelector('[aria-busy="true"]')).toBeTruthy();

  await act(async () => {
    actionSelect.value = "a2";
    actionSelect.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await act(async () => newer.resolve({ data: [row("newer")], count: 1 }));
  await flush();
  await act(async () => older.resolve({ data: [row("older")], count: 1 }));
  await flush();

  expect(host.textContent).toContain("detail-newer");
  expect(host.textContent).not.toContain("detail-older");
  expect(host.querySelector('[aria-busy="true"]')).toBeNull();
});

test("清單載入失敗時顯示錯誤狀態並可重試，而不是空狀態", async () => {
  const row = { id: "l1", created_at: "2026-09-01T00:00:00Z", action: "act-1", details: "detail-1" };
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.list
    .mockRejectedValueOnce(new Error("500"))
    .mockResolvedValue({ data: [row], count: 1 });

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();

  expect(host.querySelector('[data-testid="load-error"]')).toBeTruthy();
  expect(host.textContent).not.toContain("AuditPage.emptyNone");
  expect(host.textContent).not.toContain("AuditPage.emptyNoResult");

  await act(async () => {
    host.querySelector('[data-testid="load-error"]').click();
  });
  await flush();

  expect(host.querySelector('[data-testid="load-error"]')).toBeNull();
  expect(host.textContent).toContain("detail-1");
});

test("有篩選且符合筆數超過上限時，匯出前提示只取最新 10000 筆，取消就不匯出", async () => {
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.actions.mockResolvedValue([{ value: "a1" }]);
  mocks.list.mockResolvedValue({
    data: [{ id: "l1", created_at: "2026-09-01T00:00:00Z", action: "a1", details: "detail-1" }],
    count: 18000,
  });
  mocks.confirm.mockResolvedValue(false);

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  await pickAction("a1");
  await clickExport();

  expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
    title: "AuditPage.exportTruncatedConfirmTitle",
    message: "AuditPage.exportTruncatedConfirmMessage",
    confirmText: "AuditPage.exportCsv",
  }));
  expect(mocks.exportCsv).not.toHaveBeenCalled();
});

test("確認後照上限匯出篩選結果", async () => {
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.actions.mockResolvedValue([{ value: "a1" }]);
  mocks.list.mockResolvedValue({
    data: [{ id: "l1", created_at: "2026-09-01T00:00:00Z", action: "a1", details: "detail-1" }],
    count: 18000,
  });
  mocks.confirm.mockResolvedValue(true);
  mocks.exportCsv.mockResolvedValue(new Blob(["id,action"]));

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  await pickAction("a1");
  await clickExport();

  expect(mocks.exportCsv).toHaveBeenCalledWith(expect.objectContaining({ action: "a1", limit: 10000 }));
  expect(mocks.toast.success).toHaveBeenCalledWith("AuditPage.toastExported");
});

test("沒有篩選但符合筆數超過上限時也提示截斷", async () => {
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.list.mockResolvedValue({
    data: [{ id: "l1", created_at: "2026-09-01T00:00:00Z", action: "a1", details: "detail-1" }],
    count: 18000,
  });
  mocks.confirm.mockResolvedValue(false);

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  await clickExport();

  expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
    title: "AuditPage.exportTruncatedConfirmTitle",
  }));
  expect(mocks.exportCsv).not.toHaveBeenCalled();
});

test("有篩選但筆數未超過上限時不跳確認，直接匯出", async () => {
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.actions.mockResolvedValue([{ value: "a1" }]);
  mocks.list.mockResolvedValue({
    data: [{ id: "l1", created_at: "2026-09-01T00:00:00Z", action: "a1", details: "detail-1" }],
    count: 3,
  });
  mocks.exportCsv.mockResolvedValue(new Blob(["id,action"]));

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  await pickAction("a1");
  await clickExport();

  expect(mocks.confirm).not.toHaveBeenCalled();
  expect(mocks.exportCsv).toHaveBeenCalledWith(expect.objectContaining({ action: "a1", limit: 10000 }));
});

test("換篩選的新清單還沒回來時匯出鈕停用，不可用上一組 count 3 直接匯出", async () => {
  const pending = deferred();
  const row = { id: "l1", created_at: "2026-09-01T00:00:00Z", action: "a1", details: "detail-1" };
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.actions.mockResolvedValue([{ value: "a1" }]);
  mocks.list
    .mockResolvedValueOnce({ data: [row], count: 3 })
    .mockReturnValueOnce(pending.promise);
  mocks.confirm.mockResolvedValue(false);
  mocks.exportCsv.mockResolvedValue(new Blob(["id,action"]));

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  await pickAction("a1");

  /* 新條件還沒回來，畫面還是上一組 count 3 的佔位資料：不能直接匯出 */
  expect(host.querySelector('[data-guide="audit-export"]').disabled).toBe(true);
  await clickExport();
  expect(mocks.confirm).not.toHaveBeenCalled();
  expect(mocks.exportCsv).not.toHaveBeenCalled();

  /* 新資料回來後實際有 18000 筆，要依新筆數提示截斷 */
  await act(async () => { pending.resolve({ data: [row], count: 18000 }); });
  await flush();
  expect(host.querySelector('[data-guide="audit-export"]').disabled).toBe(false);
  await clickExport();
  expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
    title: "AuditPage.exportTruncatedConfirmTitle",
  }));
  expect(mocks.exportCsv).not.toHaveBeenCalled();
});

test("換篩選前上一組 count 超過上限、新清單還沒回來時，不可先跳出舊筆數的截斷提示", async () => {
  const pending = deferred();
  const row = { id: "l1", created_at: "2026-09-01T00:00:00Z", action: "a1", details: "detail-1" };
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.actions.mockResolvedValue([{ value: "a1" }]);
  mocks.list
    .mockResolvedValueOnce({ data: [row], count: 18000 })
    .mockReturnValueOnce(pending.promise);
  mocks.exportCsv.mockResolvedValue(new Blob(["id,action"]));

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  await pickAction("a1");

  expect(host.querySelector('[data-guide="audit-export"]').disabled).toBe(true);
  await clickExport();
  expect(mocks.confirm).not.toHaveBeenCalled();
  expect(mocks.exportCsv).not.toHaveBeenCalled();

  /* 新條件只有 3 筆：回來後直接匯出，不提示截斷 */
  await act(async () => { pending.resolve({ data: [row], count: 3 }); });
  await flush();
  await clickExport();
  expect(mocks.confirm).not.toHaveBeenCalled();
  expect(mocks.exportCsv).toHaveBeenCalledWith(expect.objectContaining({ action: "a1", limit: 10000 }));
});

test("換篩選後清單讀取失敗時匯出鈕停用，不可用退回 0 的 count 直接匯出", async () => {
  const row = { id: "l1", created_at: "2026-09-01T00:00:00Z", action: "a1", details: "detail-1" };
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.actions.mockResolvedValue([{ value: "a1" }]);
  mocks.list
    .mockResolvedValueOnce({ data: [row], count: 3 })
    .mockRejectedValue(new Error("500"));
  mocks.exportCsv.mockResolvedValue(new Blob(["id,action"]));

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();
  await pickAction("a1");

  /* 新條件失敗後沒有資料可依賴：顯示錯誤狀態，匯出鈕停用 */
  expect(host.querySelector('[data-testid="load-error"]')).toBeTruthy();
  expect(host.querySelector('[data-guide="audit-export"]').disabled).toBe(true);
  await clickExport();
  expect(mocks.confirm).not.toHaveBeenCalled();
  expect(mocks.exportCsv).not.toHaveBeenCalled();
});

test("匯出檔名用本地日期，台灣早上 7 點不標成前一天", async () => {
  mocks.stats.mockResolvedValue(statsWith(0));
  mocks.list.mockResolvedValue({
    data: [{ id: "l1", created_at: "2026-09-01T00:00:00Z", action: "a1", details: "detail-1" }],
    count: 1,
  });
  mocks.confirm.mockResolvedValue(true);
  mocks.exportCsv.mockResolvedValue(new Blob(["id,action"]));

  await act(async () => root.render(withQueryClient(<AuditPage />)));
  await flush();

  const RealDate = globalThis.Date;
  globalThis.Date = class extends RealDate {
    constructor(...args) {
      super(...(args.length ? args : [2026, 11, 26, 7, 0]));
    }
    static now() {
      return new RealDate(2026, 11, 26, 7, 0).getTime();
    }
  };
  try {
    await clickExport();
  } finally {
    globalThis.Date = RealDate;
  }

  expect(mocks.downloadBlob).toHaveBeenCalledWith(expect.anything(), "audit-logs-2026-12-26.csv");
});

describe("窄版收欄", () => {
  const log = {
    id: "l1",
    created_at: "2026-09-01T00:00:00Z",
    user_full_name: "王小明",
    user_email: "a@campus.edu.tw",
    action: "resource_start",
    details: "Started VM",
    vmid: 101,
    ip_address: "10.0.0.8",
  };
  const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
  const cells = () => [...host.querySelectorAll("tbody td")].map((td) => td.textContent);

  async function renderAt(width) {
    mocks.stats.mockResolvedValue(statsWith(1));
    mocks.list.mockResolvedValue({ data: [log], count: 1 });
    setTableWidth(width);
    await act(async () => root.render(withQueryClient(<AuditPage />)));
    await flush();
  }

  test("約 800px：VMID 收進內容欄（加欄名），IP 收到使用者底下", async () => {
    await renderAt(800);

    expect(headers()).toEqual(["AuditPage.colTime", "AuditPage.colUser", "AuditPage.colAction", "AuditPage.colContent"]);
    const [, user, , details] = cells();
    expect(user).toContain("10.0.0.8");
    expect(details).toContain("VMID 101");
  });

  test("約 400px：只剩時間、內容；操作徽章在內容上方，使用者連同 IP 接在時間底下", async () => {
    await renderAt(400);

    expect(headers()).toEqual(["AuditPage.colTime", "AuditPage.colContent"]);
    const [time, details] = cells();
    expect(time).toContain("王小明");
    expect(time).toContain("a@campus.edu.tw");
    expect(time).toContain("10.0.0.8");
    expect(details.indexOf("resource_start")).toBe(0);
    expect(details).toContain("Started VM");
    expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
  });

  test("手機（約 325px）：一筆一張卡片，時間＋操作徽章、使用者、內容；email、VMID、IP 點卡片展開", async () => {
    await renderAt(325);

    expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
    const cardCells = [...host.querySelectorAll("tbody tr > td:not([data-card-part])")];
    expect(cardCells).toHaveLength(2);
    const [time, content] = cardCells;
    /* 時間欄佔滿卡片：時間＋操作徽章、使用者、內容都在這一格；內容欄空著（table-cards 藏起來） */
    expect(time.textContent).toContain("resource_start");
    expect(time.textContent).toContain("王小明");
    expect(time.textContent).toContain("Started VM");
    expect(time.textContent).not.toContain("a@campus.edu.tw");
    expect(time.textContent).not.toContain("10.0.0.8");
    expect(content.childNodes).toHaveLength(0);

    await act(async () => { time.click(); });
    const details = host.querySelector("[data-card-part='details']");
    expect([...details.querySelectorAll("dt")].map((dt) => dt.textContent)).toEqual(["AuditPage.colUser", "VMID", "IP"]);
    const values = [...details.querySelectorAll("dd")].map((dd) => dd.textContent);
    expect(values[0]).toContain("a@campus.edu.tw");
    /* IP 在自己那一行，使用者底下不重複 */
    expect(values[0]).not.toContain("10.0.0.8");
    expect(values.slice(1)).toEqual(["101", "10.0.0.8"]);
  });
});
