// @vitest-environment happy-dom
/*
 * 帳號額度卡（資源政策頁的「AI API」區塊）跟「配額」區塊的全域預設配額卡讀同一份全域設定、各自儲存：
 * 存 AI 額度只送 AI 欄位，另一張卡沒存的輸入不會被送出、也不會被洗掉。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import AiQuotaCard from "./AiQuotaCard";
import QuotasSection from "./QuotasSection";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  getGlobal: vi.fn(),
  updateGlobal: vi.fn(),
  listAll: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/quotas", () => ({
  QuotasService: { list: mocks.list, getGlobal: mocks.getGlobal, updateGlobal: mocks.updateGlobal },
}));
vi.mock("../../../services/users", () => ({ UsersService: { listAll: mocks.listAll } }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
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
  mocks.list.mockResolvedValue([]);
  /* 每次重抓都回新物件，跟真實 API 一樣 */
  mocks.getGlobal.mockImplementation(async () => ({ ...GLOBAL }));
  mocks.updateGlobal.mockImplementation(async (body) => ({ ...GLOBAL, ...body }));
  mocks.listAll.mockResolvedValue({ data: [], count: 0, truncated: false });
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

const aiCard = () => host.querySelector('[data-guide="governance-ai-quota"]');
const saveButton = (card) => [...card.querySelectorAll("button")].find((b) => b.textContent === "QuotasTab.save");

test("編輯學生／教師每分鐘點數與同時進行數，只送出有改的 AI 欄位", async () => {
  await act(async () => root.render(withQueryClient(<AiQuotaCard />)));
  await flush();

  expect(host.querySelector("#ai-quota-ai_rpm_student").value).toBe("10");
  await typeInto(host.querySelector("#ai-quota-ai_rpm_student"), "20");
  await typeInto(host.querySelector("#ai-quota-ai_rpm_teacher"), "60");
  await typeInto(host.querySelector("#ai-quota-ai_max_in_progress"), "5");

  await act(async () => saveButton(aiCard()).click());
  await flush();

  expect(mocks.updateGlobal).toHaveBeenCalledTimes(1);
  expect(mocks.updateGlobal).toHaveBeenCalledWith({
    ai_rpm_student: 20,
    ai_rpm_teacher: 60,
    ai_max_in_progress: 5,
  });
  expect(mocks.toast.success).toHaveBeenCalledWith("QuotasTab.toastAiQuotaUpdated");
  expect(mocks.toast.error).not.toHaveBeenCalled();
});

const unlimitedToggle = (id) =>
  host.querySelector(`#${id}`).closest("div").querySelector('input[type="checkbox"]');

test("點數與同時進行數可設為無限（送 0），同時進行數沒有上限 50", async () => {
  await act(async () => root.render(withQueryClient(<AiQuotaCard />)));
  await flush();

  expect(host.querySelector("#ai-quota-ai_max_in_progress").hasAttribute("max")).toBe(false);

  await act(async () => unlimitedToggle("ai-quota-ai_rpm_student").click());
  await act(async () => unlimitedToggle("ai-quota-ai_max_in_progress").click());
  expect(host.querySelector("#ai-quota-ai_rpm_student").disabled).toBe(true);

  await act(async () => saveButton(aiCard()).click());
  await flush();

  expect(mocks.updateGlobal).toHaveBeenCalledWith({ ai_rpm_student: 0, ai_max_in_progress: 0 });
});

test("點數為 0 時顯示無限，取消勾選回填預設值", async () => {
  mocks.getGlobal.mockImplementation(async () => ({ ...GLOBAL, ai_rpm_teacher: 0 }));
  await act(async () => root.render(withQueryClient(<AiQuotaCard />)));
  await flush();

  const teacher = host.querySelector("#ai-quota-ai_rpm_teacher");
  expect(teacher.disabled).toBe(true);
  expect(teacher.value).toBe("");
  await act(async () => unlimitedToggle("ai-quota-ai_rpm_teacher").click());
  expect(host.querySelector("#ai-quota-ai_rpm_teacher").value).toBe("50");
});

test("有未儲存的修改時回報給頁面，改回原值或儲存後回到沒有修改", async () => {
  const onDirtyChange = vi.fn();
  await act(async () => root.render(withQueryClient(<AiQuotaCard onDirtyChange={onDirtyChange} />)));
  await flush();
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);

  await typeInto(host.querySelector("#ai-quota-ai_rpm_student"), "20");
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  await typeInto(host.querySelector("#ai-quota-ai_rpm_student"), "10");
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);

  await typeInto(host.querySelector("#ai-quota-ai_max_in_progress"), "4");
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  await act(async () => saveButton(aiCard()).click());
  await flush();
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);
});

test("兩張全域卡各自儲存：存帳號額度不會送出資源上限卡沒存的修改，那張的輸入也留著", async () => {
  await act(async () => root.render(withQueryClient(<><QuotasSection /><AiQuotaCard /></>)));
  await flush();

  await typeInto(host.querySelector("#global-max_cpu_cores"), "16");
  await typeInto(host.querySelector("#ai-quota-ai_rpm_student"), "20");

  await act(async () => saveButton(aiCard()).click());
  await flush();

  expect(mocks.updateGlobal).toHaveBeenCalledWith({ ai_rpm_student: 20 });
  expect(host.querySelector("#global-max_cpu_cores").value).toBe("16");
  expect(host.querySelector("#ai-quota-ai_rpm_student").value).toBe("20");
});

test("全域設定重抓回來只有資源上限變了：帳號額度還沒存的輸入不被洗掉；AI 欄位真的變了才重設", async () => {
  const client = createTestQueryClient();
  await act(async () => root.render(withQueryClient(<AiQuotaCard />, client)));
  await flush();

  await typeInto(host.querySelector("#ai-quota-ai_rpm_teacher"), "45");
  mocks.getGlobal.mockImplementation(async () => ({ ...GLOBAL, max_cpu_cores: 12 }));
  await act(async () => client.invalidateQueries());
  await flush();
  expect(host.querySelector("#ai-quota-ai_rpm_teacher").value).toBe("45");

  mocks.getGlobal.mockImplementation(async () => ({ ...GLOBAL, ai_rpm_teacher: 50 }));
  await act(async () => client.invalidateQueries());
  await flush();
  expect(host.querySelector("#ai-quota-ai_rpm_teacher").value).toBe("50");
});

test("從沒載到就失敗：卡片裡顯示錯誤＋重試，按重試載到後顯示欄位", async () => {
  mocks.getGlobal.mockRejectedValueOnce(new Error("boom"));
  await act(async () => root.render(withQueryClient(<AiQuotaCard />)));
  await flush();

  expect(host.querySelector("#ai-quota-ai_rpm_student")).toBeNull();
  const retry = [...aiCard().querySelectorAll("button")].find((b) => b.textContent.includes("Error.retry"));
  await act(async () => retry.click());
  await flush();
  expect(host.querySelector("#ai-quota-ai_rpm_student").value).toBe("10");
});
