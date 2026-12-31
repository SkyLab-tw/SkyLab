// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { formatDate, formatDateTime } from "../../../utils/formatDate";
import AiApiKeysPage from "./AiApiKeysPage";

const mocks = vi.hoisted(() => ({
  listAllCredentials: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/aiApi", () => ({
  AiApiService: { listAllCredentials: mocks.listAllCredentials, deleteCredential: vi.fn() },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../../components/SegmentedControl/SegmentedControl", () => ({
  default: ({ options = [], onChange, ariaLabel }) => (
    <div data-group={ariaLabel}>
      {options.map((option) => (
        <button key={option.value} type="button" data-value={option.value} onClick={() => onChange(option.value)}>
          {option.label}
        </button>
      ))}
    </div>
  ),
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

function page(name, status) {
  return { data: [{ id: name, api_key_name: name, status }], count: 1 };
}

let host;
let root;
const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");

/* happy-dom 沒有版面：指定表格區（data-guide="ai-keys-admin-table"）的寬度，useTableFit 才會收欄 */
function setTableWidth(width) {
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.getAttribute("data-guide") === "ai-keys-admin-table" ? width : 0; },
  });
}

const plainT = mocks.t;

beforeEach(() => {
  vi.resetAllMocks();
  mocks.t = plainT;
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
  else delete HTMLElement.prototype.clientWidth;
});

/* setTimeout 是假的（搜尋框 debounce）：TanStack Query 的通知排在 setTimeout(0)，要推進假時鐘 0ms 才會送出 */
async function flush() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function pickStatus(status) {
  await act(async () => host.querySelector(`[data-group="AiApiKeysPage.statusTabsLabel"] [data-value="${status}"]`).click());
}

test("快速切換狀態分頁時，較晚回來的舊分頁結果不會蓋掉目前分頁的清單", async () => {
  const older = deferred();
  const newer = deferred();
  mocks.listAllCredentials
    .mockResolvedValueOnce(page("key-active", "active"))
    .mockReturnValueOnce(older.promise)
    .mockReturnValueOnce(newer.promise);

  await act(async () => root.render(withQueryClient(<AiApiKeysPage />, createTestQueryClient())));
  await flush();
  expect(host.textContent).toContain("key-active");

  await pickStatus("inactive");
  await pickStatus("all");
  expect(mocks.listAllCredentials).toHaveBeenLastCalledWith(expect.objectContaining({ status: undefined }));

  await act(async () => newer.resolve(page("key-all", "active")));
  await flush();
  await act(async () => older.resolve(page("key-inactive", "inactive")));
  await flush();

  expect(host.textContent).toContain("key-all");
  expect(host.textContent).not.toContain("key-inactive");
  expect(host.querySelector('[data-testid="loading"]')).toBeNull();
});

test("換分頁後這組條件載入失敗，背景重抓期間維持錯誤畫面，不閃回載入中或上一組條件的清單", async () => {
  /* TanStack v5 沒有資料時重抓會把 status 改回 pending，還會把上一組條件的清單放回來當佔位資料；
     錯誤畫面要維持到這次重抓的結果，同一個錯誤也不重複提示 */
  mocks.listAllCredentials
    .mockResolvedValueOnce(page("key-active", "active"))
    .mockRejectedValueOnce(new Error("inactive down"));
  const client = createTestQueryClient();

  await act(async () => root.render(withQueryClient(<AiApiKeysPage />, client)));
  await flush();
  expect(host.textContent).toContain("key-active");

  await pickStatus("inactive");
  await flush();
  expect(host.textContent).toContain("Error.retry");
  expect(host.textContent).not.toContain("key-active");
  expect(mocks.toast.error).toHaveBeenCalledTimes(1);

  let reject;
  mocks.listAllCredentials.mockReturnValueOnce(new Promise((_resolve, fail) => { reject = fail; }));
  act(() => { client.refetchQueries({ queryKey: ["aiApi", "allCredentials"], type: "active" }); });
  await flush();
  /* 重抓還在途中：錯誤畫面照樣在 */
  expect(reject).toBeTypeOf("function");
  expect(host.querySelector('[data-testid="loading"]')).toBeNull();
  expect(host.textContent).not.toContain("key-active");
  expect(host.textContent).toContain("Error.retry");

  await act(async () => reject(new Error("inactive down")));
  await flush();
  expect(host.textContent).toContain("Error.retry");
  expect(mocks.toast.error).toHaveBeenCalledTimes(1);
});

test("非第一頁換頁失敗時不會被夾回第一頁，維持錯誤畫面且不再重抓第一頁", async () => {
  mocks.listAllCredentials
    .mockResolvedValueOnce({ data: [{ id: "key-page-1", api_key_name: "key-page-1", status: "active" }], count: 101 })
    .mockRejectedValueOnce(new Error("page 2 down"));

  await act(async () => root.render(withQueryClient(<AiApiKeysPage />, createTestQueryClient())));
  await flush();
  expect(host.textContent).toContain("key-page-1");

  const pageTwoButton = [...host.querySelectorAll("button")].find((button) => button.textContent.trim() === "2");
  expect(pageTwoButton).toBeDefined();
  await act(async () => pageTwoButton.click());
  await flush();

  expect(host.textContent).toContain("Error.retry");
  /* 失敗後若被夾回第一頁，會再發一次 skip: 0 的請求；頁碼保留時只發兩次請求 */
  expect(mocks.listAllCredentials).toHaveBeenCalledTimes(2);
  expect(mocks.listAllCredentials).toHaveBeenLastCalledWith(expect.objectContaining({ skip: 50, limit: 50 }));
});

describe("空清單的說法", () => {
  const titles = () => host.textContent;
  const clearButton = () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("EmptyState.clearFilters"));

  async function renderWith(response) {
    mocks.listAllCredentials.mockResolvedValue(response);
    await act(async () => root.render(withQueryClient(<AiApiKeysPage />, createTestQueryClient())));
    await flush();
  }

  test("全站一把金鑰都沒有：說「尚無金鑰紀錄」，不叫人清除篩選（預設的「啟用中」分頁不算篩選）", async () => {
    await renderWith({ data: [], count: 0, total_count: 0, active_count: 0, inactive_count: 0 });

    expect(titles()).toContain("AiApiKeysPage.emptyTitle");
    expect(titles()).not.toContain("AiApiKeysPage.emptyFilteredTitle");
    expect(clearButton()).toBeUndefined();
  });

  test("「啟用中」是空的、但已停用的還有：這個分頁是被分頁篩掉的，可以清除篩選看全部", async () => {
    await renderWith({ data: [], count: 0, total_count: 3, active_count: 0, inactive_count: 3 });

    expect(titles()).toContain("AiApiKeysPage.emptyFilteredTitle");
    expect(clearButton()).toBeDefined();

    mocks.listAllCredentials.mockResolvedValue({ ...page("key-old", "revoked"), total_count: 3, active_count: 0, inactive_count: 3 });
    await act(async () => clearButton().click());
    await flush();
    expect(mocks.listAllCredentials).toHaveBeenLastCalledWith(expect.objectContaining({ status: undefined }));
    expect(host.textContent).toContain("key-old");
  });

  test("搜尋不到東西：不管有沒有金鑰都是「沒有符合條件」", async () => {
    await renderWith({ data: [], count: 0, total_count: 0, active_count: 0, inactive_count: 0 });
    const input = host.querySelector('input[type="search"]');
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, "nobody");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    /* 搜尋框有 220ms 的 debounce */
    await act(async () => { await vi.advanceTimersByTimeAsync(250); });
    await flush();

    expect(titles()).toContain("AiApiKeysPage.emptyFilteredTitle");
    expect(clearButton()).toBeDefined();
  });
});

describe("窄版收欄", () => {
  const detailed = {
    id: "k1",
    api_key_name: "lab-key",
    status: "active",
    user_full_name: "王小明",
    user_email: "a@campus.edu.tw",
    request_purpose: "期末專題",
    last_used_at: "2026-11-17T06:30:00Z",
    created_at: "2026-11-01T06:30:00Z",
  };
  const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
  const cells = () => [...host.querySelectorAll("tbody td")].map((td) => td.textContent);

  async function renderAt(width, item = detailed) {
    mocks.listAllCredentials.mockResolvedValue({ data: [item], count: 1 });
    setTableWidth(width);
    await act(async () => root.render(withQueryClient(<AiApiKeysPage />, createTestQueryClient())));
    await flush();
  }

  test("1366 筆電（約 929px）：建立日期接在活動底下，擁有者併進名稱底下的 Email 那一行", async () => {
    await renderAt(929);

    expect(headers()).toEqual([
      "AiApiKeysPage.colName", "AiApiKeysPage.detailPurpose", "AiApiKeysPage.detailActivity",
      "AiApiKeysPage.colStatus", "AiApiKeysPage.colActions",
    ]);
    const [name, , activity, status] = cells();
    expect(name).toContain("王小明 · a@campus.edu.tw");
    expect(activity).toContain("AiApiKeysPage.colCreatedAt");
    expect(status).not.toContain("AiApiKeysPage.colCreatedAt");
    expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
  });

  test("1100 寬視窗（約 678px）：申請用途也收進名稱底下，時間還在活動欄", async () => {
    await renderAt(678);

    expect(headers()).toEqual([
      "AiApiKeysPage.colName", "AiApiKeysPage.detailActivity", "AiApiKeysPage.colStatus", "AiApiKeysPage.colActions",
    ]);
    const name = host.querySelector("tbody td");
    expect(name.textContent).toContain("期末專題");
    expect(name.querySelector('[title="期末專題"]')).not.toBeNull();
  });

  test("開著 AI 助手（約 567px）：只剩金鑰、狀態、操作，兩個時間依先後排在狀態底下，導覽錨點跟著搬", async () => {
    await renderAt(567);

    expect(headers()).toEqual(["AiApiKeysPage.colName", "AiApiKeysPage.colStatus", "AiApiKeysPage.colActions"]);
    const statusCell = host.querySelectorAll("tbody td")[1];
    const status = statusCell.textContent;
    expect(status).toContain("AiApiKeysPage.statusActive");
    expect(status.indexOf("AiApiKeysPage.colCreatedAt")).toBeGreaterThan(-1);
    expect(status.indexOf("AiApiKeysPage.detailActivity")).toBeGreaterThan(status.indexOf("AiApiKeysPage.colCreatedAt"));
    expect(statusCell.querySelector('[data-guide="ai-keys-admin-activity"]')).not.toBeNull();
    expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
  });

  test("沒用過的金鑰收進狀態底下只寫「尚未使用」，不加欄名", async () => {
    await renderAt(567, { ...detailed, last_used_at: null });

    const status = cells()[1];
    expect(status).toContain("AiApiKeysPage.detailNeverUsed");
    expect(status).not.toContain("AiApiKeysPage.detailActivity");
  });

  test("約 500 寬的手機（約 448px）收到底仍放不下：改成卡片，不橫捲", async () => {
    await renderAt(448);

    expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
  });

  describe("手機（約 325px）卡片", () => {
    const regularCells = () => [...host.querySelector("tbody tr").children].filter((cell) => !cell.hasAttribute("data-card-part"));
    const detailLabels = () => [...host.querySelectorAll("[data-card-part='details'] dt")].map((dt) => dt.textContent);
    const detailValues = () => [...host.querySelectorAll("[data-card-part='details'] dd")].map((dd) => dd.textContent);

    test("卡片：名稱＋「擁有者 · 活動」一行、狀態徽章、撤銷鈕；擁有者全名＋Email、用途、帳號額度、建立日期、到期日期點卡片展開", async () => {
      await renderAt(325, { ...detailed, rate_limit: 20 });

      expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
      const [name, status, actions, ...rest] = regularCells();
      expect(rest).toHaveLength(0);
      expect(name.textContent).toContain("lab-key");
      expect(name.textContent).toContain("王小明");
      expect(name.textContent).toContain("AiApiKeysPage.detailActivity");
      expect(name.textContent).not.toContain("a@campus.edu.tw");
      expect(name.textContent).not.toContain("期末專題");
      expect(name.querySelector('[data-guide="ai-keys-admin-activity"]')).not.toBeNull();
      expect(status.textContent).toContain("AiApiKeysPage.statusActive");
      expect(status.textContent).not.toContain("AiApiKeysPage.quotaPerMinute");
      expect(status.textContent).not.toContain("AiApiKeysPage.colCreatedAt");
      expect(actions.querySelector('[data-guide="ai-keys-admin-revoke"]').textContent).toContain("AiApiKeysPage.revokeAction");

      await act(async () => { name.click(); });
      expect(detailLabels()).toEqual([
        "AiApiKeysPage.detailOwner", "AiApiKeysPage.detailPurpose",
        "AiApiKeysPage.colQuota", "AiApiKeysPage.colCreatedAt", "AiApiKeysPage.colExpiry",
      ]);
      const [owner, purpose, quota, , expiry] = detailValues();
      expect(owner).toBe("王小明 · a@campus.edu.tw");
      expect(purpose).toBe("期末專題");
      /* 欄名已經是「帳號額度」：只寫數值，不再畫狀態徽章 */
      expect(quota).toBe("AiApiKeysPage.quotaPerMinuteValue");
      /* 這把金鑰沒有期限 */
      expect(expiry).toBe("AiApiKeysPage.expiryNever");
    });

    test("沒用過的金鑰寫「尚未使用」；已停用的金鑰沒有撤銷鈕，卡片上不留「—」", async () => {
      await renderAt(325, { ...detailed, status: "inactive", last_used_at: null });

      const [name, , actions] = regularCells();
      expect(name.textContent).toContain("AiApiKeysPage.detailNeverUsed");
      expect(name.textContent).not.toContain("AiApiKeysPage.detailActivity");
      expect(actions.textContent).toBe("");
    });
  });
});

describe("到期日期", () => {
  const expiresAt = "2027-01-18T06:30:00Z";
  const key = {
    id: "k1",
    api_key_name: "lab-key",
    status: "active",
    inactive_reason: null,
    user_full_name: "王小明",
    user_email: "a@campus.edu.tw",
    request_purpose: "期末專題",
    last_used_at: "2026-11-17T06:30:00Z",
    created_at: "2026-11-01T06:30:00Z",
    expires_at: expiresAt,
  };
  const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
  const cellAt = (index) => host.querySelectorAll("tbody td")[index];

  async function renderAt(width, item = key) {
    mocks.listAllCredentials.mockResolvedValue({ data: [item], count: 1 });
    setTableWidth(width);
    await act(async () => root.render(withQueryClient(<AiApiKeysPage />, createTestQueryClient())));
    await flush();
  }

  test("寬螢幕（約 1300px）：到期日期自己一欄，排在建立日期後面，只寫日期、完整時間在 title", async () => {
    await renderAt(1300);

    expect(headers()).toEqual([
      "AiApiKeysPage.colName", "AiApiKeysPage.detailOwner", "AiApiKeysPage.detailPurpose", "AiApiKeysPage.detailActivity",
      "AiApiKeysPage.colStatus", "AiApiKeysPage.colCreatedAt", "AiApiKeysPage.colExpiry", "AiApiKeysPage.colActions",
    ]);
    const expiry = cellAt(6);
    expect(expiry.textContent).toBe(formatDate(expiresAt));
    expect(expiry.querySelector(`[title="${formatDateTime(expiresAt)}"]`)).not.toBeNull();
    /* 有自己的欄就不在狀態底下再寫一次 */
    expect(cellAt(4).textContent).not.toContain("AiApiKeysPage.colExpiry");
  });

  test("只收得起建立日期（約 1150px）：到期日期還是一欄，建立日期接在活動底下", async () => {
    await renderAt(1150);

    expect(headers()).toEqual([
      "AiApiKeysPage.colName", "AiApiKeysPage.detailOwner", "AiApiKeysPage.detailPurpose", "AiApiKeysPage.detailActivity",
      "AiApiKeysPage.colStatus", "AiApiKeysPage.colExpiry", "AiApiKeysPage.colActions",
    ]);
    expect(cellAt(3).textContent).toContain("AiApiKeysPage.colCreatedAt");
    expect(cellAt(5).textContent).toBe(formatDate(expiresAt));
  });

  test("1440（約 1003px）：建立日期、到期日期都收起，到期日期加欄名排在狀態底下", async () => {
    await renderAt(1003);

    expect(headers()).toEqual([
      "AiApiKeysPage.colName", "AiApiKeysPage.detailOwner", "AiApiKeysPage.detailPurpose", "AiApiKeysPage.detailActivity",
      "AiApiKeysPage.colStatus", "AiApiKeysPage.colActions",
    ]);
    const status = cellAt(4);
    expect(status.textContent).toContain(`AiApiKeysPage.colExpiry ${formatDate(expiresAt)}`);
    expect(status.querySelector(`[title="${formatDateTime(expiresAt)}"]`)).not.toBeNull();
    /* 建立日期照舊跟著活動，不搬到狀態底下 */
    expect(cellAt(3).textContent).toContain("AiApiKeysPage.colCreatedAt");
    expect(status.textContent).not.toContain("AiApiKeysPage.colCreatedAt");
    expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
  });

  test("開著 AI 助手（約 567px）：三個時間依先後（建立→最後使用→到期）排在狀態底下", async () => {
    await renderAt(567);

    const status = cellAt(1).textContent;
    const created = status.indexOf("AiApiKeysPage.colCreatedAt");
    const activity = status.indexOf("AiApiKeysPage.detailActivity");
    const expiry = status.indexOf("AiApiKeysPage.colExpiry");
    expect(created).toBeGreaterThan(-1);
    expect(activity).toBeGreaterThan(created);
    expect(expiry).toBeGreaterThan(activity);
  });

  test("永不過期的金鑰寫「永不過期」；收進狀態底下時本身看得懂，不加欄名", async () => {
    await renderAt(1300, { ...key, expires_at: null });
    expect(cellAt(6).textContent).toBe("AiApiKeysPage.expiryNever");

    await act(async () => root.unmount());
    root = createRoot(host);
    await renderAt(1003, { ...key, expires_at: null });
    const status = cellAt(4).textContent;
    expect(status).toContain("AiApiKeysPage.expiryNever");
    expect(status).not.toContain("AiApiKeysPage.colExpiry");
  });

  test("因為過期才停用的金鑰標「已過期」：自己一欄時寫在日期底下，收起時取代欄名", async () => {
    const expired = { ...key, status: "inactive", inactive_reason: "expired", expires_at: "2026-11-02T06:30:00Z" };
    await renderAt(1300, expired);
    expect(cellAt(6).textContent).toBe(`${formatDate(expired.expires_at)}AiApiKeysPage.expiryExpired`);

    await act(async () => root.unmount());
    root = createRoot(host);
    await renderAt(1003, expired);
    const status = cellAt(4).textContent;
    expect(status).toContain(`AiApiKeysPage.expiryExpired ${formatDate(expired.expires_at)}`);
    expect(status).not.toContain("AiApiKeysPage.colExpiry");
  });

  test.each([
    ["撤銷", { inactive_reason: "revoked", revoked_at: "2026-10-20T06:30:00Z" }],
    ["刪除", { inactive_reason: "deleted", deleted_at: "2026-10-20T06:30:00Z" }],
  ])("%s的金鑰停用原因不是過期：到期日期就算已經過了也照常寫，不標「已過期」", async (_label, reason) => {
    const past = { ...key, status: "inactive", expires_at: "2026-11-02T06:30:00Z", ...reason };
    await renderAt(1003, past);

    const status = cellAt(4).textContent;
    expect(status).toContain(`AiApiKeysPage.colExpiry ${formatDate(past.expires_at)}`);
    expect(status).not.toContain("AiApiKeysPage.expiryExpired");
  });

  test("手機（約 325px）卡片：卡片上的狀態只有徽章，到期日期點卡片展開才看得到；因為過期才停用的標「已過期」", async () => {
    const expired = { ...key, status: "inactive", inactive_reason: "expired", expires_at: "2026-11-02T06:30:00Z" };
    await renderAt(325, expired);

    expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
    const [name, status] = host.querySelector("tbody tr").children;
    expect(status.textContent).toBe("AiApiKeysPage.statusInactive");

    await act(async () => { name.click(); });
    const labels = [...host.querySelectorAll("[data-card-part='details'] dt")].map((dt) => dt.textContent);
    const values = [...host.querySelectorAll("[data-card-part='details'] dd")];
    const expiry = values[labels.indexOf("AiApiKeysPage.colExpiry")];
    expect(expiry.textContent).toBe(`${formatDate(expired.expires_at)}AiApiKeysPage.expiryExpired`);
    expect(expiry.querySelector(`[title="${formatDateTime(expired.expires_at)}"]`)).not.toBeNull();
  });
});

test("每列在狀態底下顯示擁有者帳號的總額度；管理員顯示不受限", async () => {
  mocks.t = (key, opts) => (opts?.value != null ? `${key}:${opts.value}` : key);
  mocks.listAllCredentials.mockResolvedValue({
    data: [
      { id: "s", api_key_name: "student-key", status: "active", rate_limit: 20, user_role: "student" },
      { id: "a", api_key_name: "admin-key", status: "active", rate_limit: null, user_role: "admin" },
    ],
    count: 2,
  });

  await act(async () => root.render(withQueryClient(<AiApiKeysPage />, createTestQueryClient())));
  await flush();

  const rowOf = (name) => [...host.querySelectorAll("tbody tr")].find((tr) => tr.textContent.includes(name));
  expect(rowOf("student-key").textContent).toContain("AiApiKeysPage.quotaPerMinute:20");
  expect(rowOf("admin-key").textContent).toContain("AiApiKeysPage.quotaUnlimited");
  expect(rowOf("admin-key").textContent).not.toContain("AiApiKeysPage.quotaPerMinute");
});
