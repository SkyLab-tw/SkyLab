// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import QuotasSection from "./QuotasSection";
import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  getGlobal: vi.fn(),
  updateGlobal: vi.fn(),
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
  mocks.listAll.mockResolvedValue([]);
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

test("新增個人配額時挑不到管理員（管理員不受配額限制）", async () => {
  mocks.listAll.mockResolvedValue([
    { id: "s1", email: "student@example.edu", role: "student" },
    { id: "t1", email: "teacher@example.edu", role: "teacher" },
    { id: "a1", email: "admin@example.edu", role: "admin", is_superuser: true },
  ]);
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

test("全域設定的數值真的變了才重設表單", async () => {
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  mocks.getGlobal.mockImplementation(async () => ({ ...GLOBAL, max_cpu_cores: 12 }));
  const deleteBtn = host.querySelector('button[aria-label="QuotasTab.deleteQuotaTitle"]');
  await act(async () => deleteBtn.click());
  await flush();

  expect(host.querySelector("#global-max_cpu_cores").value).toBe("12");
});

test("編輯學生／導師 AI 額度與同時進行數，只送出有改的欄位", async () => {
  mocks.updateGlobal.mockImplementation(async (body) => ({ ...GLOBAL, ...body }));
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  expect(host.querySelector("#global-ai_rpm_student").value).toBe("10");
  await typeInto(host.querySelector("#global-ai_rpm_student"), "20");
  await typeInto(host.querySelector("#global-ai_rpm_teacher"), "60");
  await typeInto(host.querySelector("#global-ai_max_in_progress"), "5");

  const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "QuotasTab.save");
  await act(async () => saveBtn.click());
  await flush();

  expect(mocks.updateGlobal).toHaveBeenCalledTimes(1);
  expect(mocks.updateGlobal).toHaveBeenCalledWith({
    ai_rpm_student: 20,
    ai_rpm_teacher: 60,
    ai_max_in_progress: 5,
  });
  expect(mocks.toast.error).not.toHaveBeenCalled();
});

test("AI 點數與同時進行數可設為無限（送 0），同時進行數沒有上限 50", async () => {
  mocks.updateGlobal.mockImplementation(async (body) => ({ ...GLOBAL, ...body }));
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  const inProgress = host.querySelector("#global-ai_max_in_progress");
  expect(inProgress.hasAttribute("max")).toBe(false);

  const toggleFor = (id) =>
    host.querySelector(`#${id}`).parentElement.querySelector('input[type="checkbox"]');
  await act(async () => toggleFor("global-ai_rpm_student").click());
  await act(async () => toggleFor("global-ai_max_in_progress").click());
  expect(host.querySelector("#global-ai_rpm_student").disabled).toBe(true);

  const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "QuotasTab.save");
  await act(async () => saveBtn.click());
  await flush();

  expect(mocks.updateGlobal).toHaveBeenCalledWith({ ai_rpm_student: 0, ai_max_in_progress: 0 });
});

test("全域 AI 點數為 0 時顯示無限，取消勾選回填預設值", async () => {
  mocks.getGlobal.mockImplementation(async () => ({ ...GLOBAL, ai_rpm_teacher: 0 }));
  await act(async () => root.render(withQueryClient(<QuotasSection />)));
  await flush();

  const teacher = host.querySelector("#global-ai_rpm_teacher");
  expect(teacher.disabled).toBe(true);
  expect(teacher.value).toBe("");
  await act(async () => teacher.parentElement.querySelector('input[type="checkbox"]').click());
  expect(host.querySelector("#global-ai_rpm_teacher").value).toBe("50");
});

test("全域卡片有未儲存的修改時回報給頁面（含 AI 欄位），改回原值或儲存後回到沒有修改", async () => {
  mocks.updateGlobal.mockImplementation(async (body) => ({ ...GLOBAL, ...body }));
  const onDirtyChange = vi.fn();
  await act(async () => root.render(withQueryClient(<QuotasSection onDirtyChange={onDirtyChange} />)));
  await flush();
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);

  await typeInto(host.querySelector("#global-max_cpu_cores"), "16");
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  await typeInto(host.querySelector("#global-max_cpu_cores"), "8");
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);

  await typeInto(host.querySelector("#global-ai_rpm_student"), "20");
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  const saveBtn = [...host.querySelectorAll("button")].find((b) => b.textContent === "QuotasTab.save");
  await act(async () => saveBtn.click());
  await flush();
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);
});
