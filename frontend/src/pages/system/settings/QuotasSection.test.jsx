// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import QuotasSection from "./QuotasSection";
import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  getGlobal: vi.fn(),
  updateGlobal: vi.fn(),
  create: vi.fn(),
  remove: vi.fn(),
  listAll: vi.fn(),
  confirm: vi.fn(),
  /* t 要是穩定的參照：載入函式依賴 t，每次 render 換新會無限重抓 */
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/quotas", () => ({
  QuotasService: {
    list: mocks.list,
    getGlobal: mocks.getGlobal,
    updateGlobal: mocks.updateGlobal,
    create: mocks.create,
    remove: mocks.remove,
  },
}));
vi.mock("../../../services/users", () => ({ UsersService: { listAll: mocks.listAll } }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const GLOBAL = {
  max_cpu_cores: 8,
  max_memory_mb: 16384,
  max_disk_gb: 100,
  max_instances: 5,
  ai_rpm_student: 10,
  ai_rpm_teacher: 30,
  ai_max_in_progress: 3,
};

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue([
    { id: "q1", user_id: "u1", user_email: "a@example.edu", ...GLOBAL },
  ]);
  /* 每次重抓都回新物件，跟真實 API 一樣 */
  mocks.getGlobal.mockImplementation(async () => ({ ...GLOBAL }));
  mocks.remove.mockResolvedValue(undefined);
  mocks.create.mockResolvedValue(undefined);
  mocks.listAll.mockResolvedValue({ data: [], count: 0, truncated: false });
  mocks.confirm.mockResolvedValue(true);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function flush() {
  await act(async () => {
    /* TanStack Query 以 macrotask 批次通知，先等一個 timer tick */
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
  });
}

async function typeInto(input, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function openCreateDialogAndPickStudent() {
  const addBtn = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("QuotasTab.addQuota"));
  await act(async () => addBtn.click());
  await flush();
  const picker = document.querySelector("#quota-user");
  await act(async () => picker.focus());
  await flush();
  const item = [...document.querySelectorAll("li button")].find((b) => b.textContent.includes("student@example.edu"));
  await act(async () => item.click());
  await flush();
}

test("刪除個人覆寫後重抓全域設定，全域卡片尚未儲存的修改不會被洗掉", async () => {
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  const cpu = host.querySelector("#global-max_cpu_cores");
  await typeInto(cpu, "16");
  expect(cpu.value).toBe("16");

  const deleteBtn = host.querySelector('button[aria-label="QuotasTab.deleteQuotaTitle"]');
  await act(async () => deleteBtn.click());
  await flush();

  expect(mocks.remove).toHaveBeenCalledWith("q1");
  expect(mocks.getGlobal).toHaveBeenCalledTimes(2);
  expect(host.querySelector("#global-max_cpu_cores").value).toBe("16");
});

test("使用者清單載入失敗時提示，挑選器不假裝清單完整", async () => {
  mocks.listAll.mockRejectedValue(new Error("users failed"));
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  expect(mocks.toast.error).toHaveBeenCalledWith("users failed");
});

test("新增個人配額時挑不到管理員（管理員不受配額限制）", async () => {
  mocks.listAll.mockResolvedValue({
    data: [
      { id: "s1", email: "student@example.edu", role: "student" },
      { id: "t1", email: "teacher@example.edu", role: "teacher" },
      { id: "a1", email: "admin@example.edu", role: "admin", is_superuser: true },
    ],
    count: 3,
    truncated: false,
  });
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  const addBtn = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("QuotasTab.addQuota"));
  await act(async () => addBtn.click());
  await flush();
  const picker = document.querySelector("#quota-user");
  await act(async () => picker.focus());
  await flush();

  const emails = [...document.querySelectorAll("li button")].map((b) => b.textContent);
  expect(emails).toEqual(["student@example.edu", "teacher@example.edu"]);
});

test("使用者清單截斷時挑選器仍列出已載入的使用者，並顯示只涵蓋已載入帳號的說明", async () => {
  mocks.listAll.mockResolvedValue({
    data: [{ id: "s1", email: "student@example.edu", role: "student" }],
    count: 6000,
    truncated: true,
  });
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  const addBtn = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("QuotasTab.addQuota"));
  await act(async () => addBtn.click());
  await flush();

  /* 不整頁失敗：已載入的使用者照常挑得到，說明固定寫在挑選器下方（t mock 回 key 名） */
  expect(document.querySelector("#quota-user")).toBeTruthy();
  expect(document.body.textContent).toContain("users.listAllTruncated");
  expect(mocks.toast.error).not.toHaveBeenCalled();
});

test("全域設定的數值真的變了才重設表單", async () => {
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  mocks.getGlobal.mockImplementation(async () => ({ ...GLOBAL, max_cpu_cores: 12 }));
  const deleteBtn = host.querySelector('button[aria-label="QuotasTab.deleteQuotaTitle"]');
  await act(async () => deleteBtn.click());
  await flush();

  expect(host.querySelector("#global-max_cpu_cores").value).toBe("12");
});

test("全域卡片只放資源上限、只送出有改的欄位；AI 帳號額度在 AI API 區塊，不在這裡", async () => {
  mocks.updateGlobal.mockImplementation(async (body) => ({ ...GLOBAL, ...body }));
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  expect(host.querySelector('[id$="ai_rpm_student"]')).toBeNull();
  await typeInto(host.querySelector("#global-max_disk_gb"), "200");

  const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "QuotasTab.save");
  await act(async () => saveBtn.click());
  await flush();

  expect(mocks.updateGlobal).toHaveBeenCalledTimes(1);
  expect(mocks.updateGlobal).toHaveBeenCalledWith({ max_disk_gb: 200 });
  expect(mocks.toast.success).toHaveBeenCalledWith("QuotasTab.toastGlobalUpdated");
  expect(mocks.toast.error).not.toHaveBeenCalled();
});

test("全域卡片有未儲存的修改時回報給頁面，改回原值或儲存後回到沒有修改", async () => {
  mocks.updateGlobal.mockImplementation(async (body) => ({ ...GLOBAL, ...body }));
  const onDirtyChange = vi.fn();
  await act(async () => root.render(withQueryClient(<QuotasSection onDirtyChange={onDirtyChange} />)));
  await flush();
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);

  await typeInto(host.querySelector("#global-max_cpu_cores"), "16");
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  await typeInto(host.querySelector("#global-max_cpu_cores"), "8");
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);

  await typeInto(host.querySelector("#global-max_instances"), "6");
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "QuotasTab.save");
  await act(async () => saveBtn.click());
  await flush();
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);
});

test("全域設定從沒載到就失敗：卡片裡顯示錯誤＋重試、不另外跳提示，按重試載到後顯示欄位", async () => {
  mocks.getGlobal.mockRejectedValueOnce(new Error("boom"));
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  const card = host.querySelector('[data-guide="governance-quota-global"]');
  expect(card.querySelector("#global-max_cpu_cores")).toBeNull();
  expect(mocks.toast.error).not.toHaveBeenCalled();

  const retry = [...card.querySelectorAll("button")].find((b) => b.textContent.includes("Error.retry"));
  await act(async () => retry.click());
  await flush();
  expect(host.querySelector("#global-max_cpu_cores").value).toBe("8");
});

test("全域配額還沒載到時新增鈕停用，載到後才可新增", async () => {
  let resolveGlobal;
  mocks.getGlobal.mockImplementationOnce(
    () => new Promise((resolve) => { resolveGlobal = resolve; }),
  );
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  const addBtn = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("QuotasTab.addQuota"));
  expect(addBtn.disabled).toBe(true);

  await act(async () => { resolveGlobal({ ...GLOBAL }); });
  await flush();
  const enabledBtn = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("QuotasTab.addQuota"));
  expect(enabledBtn.disabled).toBe(false);
});

test("全域配額載入失敗時新增鈕停用，不以 0（不限）當預設", async () => {
  mocks.getGlobal.mockRejectedValue(new Error("boom"));
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  const addBtn = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("QuotasTab.addQuota"));
  expect(addBtn.disabled).toBe(true);
  expect(mocks.create).not.toHaveBeenCalled();
});

test("新增個人配額只改 CPU 時，其餘欄位送全域預設值而不是 0", async () => {
  mocks.listAll.mockResolvedValue({
    data: [{ id: "s1", email: "student@example.edu", role: "student" }],
    count: 1,
    truncated: false,
  });
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();
  await openCreateDialogAndPickStudent();

  expect(document.querySelector("#quota-max_cpu_cores").value).toBe("8");
  expect(document.querySelector("#quota-max_memory_mb").value).toBe("16384");
  expect(document.querySelector("#quota-max_disk_gb").value).toBe("100");
  expect(document.querySelector("#quota-max_instances").value).toBe("5");

  await typeInto(document.querySelector("#quota-max_cpu_cores"), "16");
  const createBtn = [...document.querySelectorAll("button")].find((b) => b.textContent === "QuotasTab.create");
  await act(async () => createBtn.click());
  await flush();

  expect(mocks.create).toHaveBeenCalledWith({
    user_id: "s1",
    max_cpu_cores: 16,
    max_memory_mb: 16384,
    max_disk_gb: 100,
    max_instances: 5,
  });
});

test("建立中取消鈕停用，寫入完成前不能關閉對話框", async () => {
  let resolveCreate;
  mocks.create.mockImplementationOnce(
    () => new Promise((resolve) => { resolveCreate = resolve; }),
  );
  mocks.listAll.mockResolvedValue({
    data: [{ id: "s1", email: "student@example.edu", role: "student" }],
    count: 1,
    truncated: false,
  });
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();
  await openCreateDialogAndPickStudent();

  const createBtn = [...document.querySelectorAll("button")].find((b) => b.textContent === "QuotasTab.create");
  await act(async () => createBtn.click());
  await flush();

  const cancelBtn = [...document.querySelectorAll("button")].find((b) => b.textContent === "QuotasTab.cancel");
  expect(cancelBtn.disabled).toBe(true);
  expect([...document.querySelectorAll("button")].some((b) => b.textContent === "QuotasTab.saving")).toBe(true);

  await act(async () => { resolveCreate(undefined); });
  await flush();
  expect(mocks.create).toHaveBeenCalledTimes(1);
});

describe("個別使用者覆寫表窄版收欄（樣式規範表格規則二、四）", () => {
  /* happy-dom 沒有版面：表格區（.tableScroll）的寬度由測試指定 */
  let tableWidth;
  const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  beforeEach(() => {
    tableWidth = 0;
    Object.defineProperty(HTMLElement.prototype, "clientWidth", {
      configurable: true,
      get() { return String(this.className).includes("tableScroll") ? tableWidth : 0; },
    });
  });
  afterEach(() => {
    if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
  });

  const overrides = () => host.querySelector('[data-guide="governance-quota-overrides"]');
  const headers = () => [...overrides().querySelectorAll("thead th")].map((th) => th.textContent);
  const targetCell = () => overrides().querySelector("tbody td");
  /* 收起的上限每段「欄名 值」各自一個不斷行的 span，段與段之間的「 · 」在 span 外 */
  const foldedChunks = () => [...targetCell().querySelectorAll('[class*="foldedChunk"]')].map((el) => el.textContent);
  const foldedLine = () => targetCell().querySelector('[class*="foldedLine"]')?.textContent;

  async function renderAt(width) {
    tableWidth = width;
    await act(async () => root.render(withQueryClient(<QuotasSection />)));
    await flush();
  }

  test("筆電寬度每欄都在，對象底下沒有收起的上限", async () => {
    await renderAt(900);
    expect(headers()).toEqual([
      "QuotasTab.colTarget",
      "CPU",
      "QuotasTab.fieldMemoryMb",
      "QuotasTab.fieldDiskGb",
      "QuotasTab.colInstanceCount",
      "QuotasTab.colActions",
    ]);
    expect(targetCell().textContent).toBe("a@example.edu");
    expect(foldedLine()).toBeUndefined();
    expect(overrides().querySelector("table").getAttribute("data-layout")).toBeNull();
  });

  test("開著 AI 助手（約 550px）先收磁碟、記憶體，改畫在對象底下，不橫捲", async () => {
    await renderAt(550);
    expect(headers()).toEqual([
      "QuotasTab.colTarget",
      "CPU",
      "QuotasTab.colInstanceCount",
      "QuotasTab.colActions",
    ]);
    expect(foldedChunks()).toEqual(["QuotasTab.fieldMemoryMb 16384", "QuotasTab.fieldDiskGb 100"]);
    /* 「·」前面是不斷行空白，黏在前一段尾巴 */
    expect(foldedLine()).toBe("QuotasTab.fieldMemoryMb 16384 · QuotasTab.fieldDiskGb 100");
    expect(overrides().querySelector("table").getAttribute("data-layout")).toBeNull();
  });

  test("再窄四個上限都收進對象底下，照欄位順序；0 顯示無限制", async () => {
    mocks.list.mockResolvedValue([
      { id: "q1", user_id: "u1", user_email: "a@example.edu", ...GLOBAL, max_disk_gb: 0 },
    ]);
    await renderAt(340);
    expect(headers()).toEqual(["QuotasTab.colTarget", "QuotasTab.colActions"]);
    expect(foldedChunks()).toEqual([
      "CPU 8",
      "QuotasTab.fieldMemoryMb 16384",
      "QuotasTab.fieldDiskGb QuotasTab.unlimited",
      "QuotasTab.colInstanceCount 5",
    ]);
    expect(overrides().querySelector("table").getAttribute("data-layout")).toBeNull();
  });

  test("手機寬度收到底仍放不下改成卡片：信箱＋CPU／記憶體，磁碟與台數點卡片展開，編輯、刪除照樣在", async () => {
    await renderAt(300);
    expect(overrides().querySelector("table").getAttribute("data-layout")).toBe("cards");
    expect(targetCell().textContent).toContain("a@example.edu");
    expect(foldedChunks()).toEqual(["CPU 8", "QuotasTab.fieldMemoryMb 16384"]);

    const card = overrides().querySelector("tbody tr");
    const actions = card.querySelector('td[data-align="end"]');
    expect([...actions.querySelectorAll("button")].map((b) => b.getAttribute("aria-label"))).toEqual([
      "QuotasTab.editQuotaTitle",
      "QuotasTab.deleteQuotaTitle",
    ]);

    const toggle = card.querySelector('[data-card-part="toggle"] button');
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    await act(async () => toggle.click());
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    const details = card.querySelector('[data-card-part="details"]');
    expect([...details.querySelectorAll("dt")].map((el) => el.textContent)).toEqual([
      "QuotasTab.fieldDiskGb",
      "QuotasTab.colInstanceCount",
    ]);
    expect([...details.querySelectorAll("dd")].map((el) => el.textContent)).toEqual(["100", "5"]);
  });
});
