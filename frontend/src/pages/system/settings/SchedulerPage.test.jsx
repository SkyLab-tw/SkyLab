// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import SchedulerPage, { buildPayload, SCHEDULER_FIELD_LIMITS } from "./SchedulerPage";
import { withQueryClient } from "../../../queries/testing";
import en from "../../../locales/en/system.json";
import ja from "../../../locales/ja/system.json";
import zhTW from "../../../locales/zh-TW/system.json";

const mocks = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateConfig: vi.fn(),
  /* t 要是穩定的參照：載入效果依賴 t，每次 render 換新會無限重抓 */
  t: (key, params) => (params ? `${key} ${Object.entries(params).map(([k, v]) => `${k}=${v}`).join(" ")}` : key),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/proxmoxConfig", () => ({
  ProxmoxConfigService: { getConfig: mocks.getConfig, updateConfig: mocks.updateConfig },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({ useUnsavedChangesGuard: () => {} }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

/* 與 GET /proxmox-config/ 的回應同形狀（值取各欄預設） */
const CONFIG = {
  cpu_overcommit_ratio: 4,
  disk_overcommit_ratio: 1,
  memory_overcommit_ratio: 1,
  placement_reassignment_cost: 0.15,
  placement_peak_cpu_margin: 1.1,
  placement_peak_memory_margin: 1.05,
  placement_loadavg_warn_per_core: 0.8,
  placement_loadavg_max_per_core: 1.5,
  placement_loadavg_penalty_weight: 0.9,
  placement_disk_contention_warn_share: 0.7,
  placement_disk_contention_high_share: 0.9,
  placement_disk_penalty_weight: 0.75,
  placement_cpu_peak_warn_share: 0.7,
  placement_cpu_peak_high_share: 1.2,
  placement_memory_peak_warn_share: 0.8,
  placement_memory_peak_high_share: 0.85,
  placement_resource_weight_cpu: 1,
  placement_resource_weight_memory: 1,
  placement_resource_weight_disk: 1,
  scheduled_boot_batch_size: 5,
  scheduled_boot_batch_interval_seconds: 10,
  scheduled_boot_lead_time_minutes: 5,
  window_grace_period_minutes: 30,
  practice_session_hours: 3,
  practice_warning_minutes: 30,
  expiry_warning_hours: 24,
};

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.getConfig.mockResolvedValue({ ...CONFIG });
  mocks.updateConfig.mockImplementation(async (payload) => ({ ...CONFIG, ...payload }));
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

async function renderPage() {
  await act(async () => root.render(withQueryClient(<SchedulerPage />)));
  await flush();
  await flush();
}

function inputByKey(labelKey) {
  return host.querySelector(`input[aria-label="${labelKey}"]`)
    ?? [...host.querySelectorAll("label")].find((el) => el.textContent.includes(labelKey))?.querySelector('input[type="number"]')
    ?? null;
}

async function typeInto(input, value) {
  await act(async () => {
    /* React 追蹤 value 的 tracker 要先繞過，input 事件才會被當成有變化 */
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function submit() {
  await act(async () => {
    host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();
}

function saveButton() {
  return [...host.querySelectorAll("button")].find((el) => el.textContent === "SettingsPage.saveSchedulerSettings");
}

test("三個 LoadAvg 欄位同一組，「以實體核計」說明掛在組上、只出現一次", async () => {
  await renderPage();

  /* 畫面只顯示短名，完整名稱在 aria-label */
  const inputs = [...host.querySelectorAll('input[aria-label^="SettingsPage.placementLoadavg"]')];
  expect(inputs).toHaveLength(3);
  const group = inputs[0].closest('[role="group"]');
  for (const input of inputs) expect(input.closest('[role="group"]')).toBe(group);

  const hint = document.getElementById(group.getAttribute("aria-describedby"));
  expect(hint?.textContent).toBe("SettingsPage.placementLoadavgPerPhysicalCoreHint");
  expect(host.textContent.split("SettingsPage.placementLoadavgPerPhysicalCoreHint")).toHaveLength(2);
});

test("saving only sends the field that changed, not the whole stale form", async () => {
  await renderPage();

  await typeInto(inputByKey("SettingsPage.cpuOvercommitRatio"), "2");
  await submit();

  expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
  /* 只送有變更的欄位，不把其餘欄位的開頁舊值整份送回去蓋掉別人剛改的設定 */
  expect(mocks.updateConfig.mock.calls[0][0]).toEqual({ cpu_overcommit_ratio: 2 });
  expect(mocks.toast.success).toHaveBeenCalledWith("SettingsPage.toastSettingsSaved");
});

test("number fields carry the backend range on the input and show it", async () => {
  await renderPage();

  const cpu = inputByKey("SettingsPage.cpuOvercommitRatio");
  expect(cpu.min).toBe("1");
  expect(cpu.max).toBe("8");
  expect(cpu.closest("label").textContent).toContain("SettingsPage.fieldRange min=1 max=8");

  const memory = inputByKey("SettingsPage.memoryOvercommitRatio");
  expect(memory.min).toBe("1");
  expect(memory.max).toBe("2");

  const batchSize = inputByKey("SettingsPage.scheduledBootBatchSize");
  expect(batchSize.min).toBe("1");
  expect(batchSize.max).toBe("100");
});

test("a value outside the range blocks saving and names the field", async () => {
  await renderPage();

  await typeInto(inputByKey("SettingsPage.memoryOvercommitRatio"), "2.5");
  await submit();

  expect(mocks.updateConfig).not.toHaveBeenCalled();
  const message = mocks.toast.error.mock.calls.at(-1)[0];
  expect(message).toContain("SettingsPage.memoryOvercommitRatio");
  expect(message).not.toContain("memory_overcommit_ratio");
});

test("several out-of-range values are all named before saving", async () => {
  await renderPage();

  await typeInto(inputByKey("SettingsPage.memoryOvercommitRatio"), "2.5");
  await typeInto(inputByKey("SettingsPage.cpuOvercommitRatio"), "9");
  await submit();

  expect(mocks.updateConfig).not.toHaveBeenCalled();
  const message = mocks.toast.error.mock.calls.at(-1)[0];
  expect(message).toContain("SettingsPage.memoryOvercommitRatio");
  expect(message).toContain("SettingsPage.cpuOvercommitRatio");
  expect(message).not.toContain("memory_overcommit_ratio");
  expect(message).not.toContain("cpu_overcommit_ratio");
});

test("an unchanged stored value that does not fit the step does not block saving another field", async () => {
  /* 資料庫裡已存的 1.25 對 step 0.1 起算點不合（min=1），瀏覽器原生驗證
     會把整張表單擋下；noValidate 關掉原生驗證、範圍檢查只看改過的欄位，
     只改練習時段仍可存檔，而且 payload 不含沒動到的 CPU 超配比 */
  mocks.getConfig.mockResolvedValue({ ...CONFIG, cpu_overcommit_ratio: 1.25 });
  await renderPage();

  expect(host.querySelector("form").noValidate).toBe(true);
  expect(inputByKey("SettingsPage.cpuOvercommitRatio").value).toBe("1.25");

  await typeInto(inputByKey("SettingsPage.practiceSessionHours"), "4");
  await submit();

  expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
  expect(mocks.updateConfig.mock.calls[0][0]).toEqual({ practice_session_hours: 4 });
  expect(mocks.toast.error).not.toHaveBeenCalled();
});

test("fields with a hint also show their allowed range", async () => {
  await renderPage();

  const leadTime = inputByKey("SettingsPage.scheduledBootLeadTimeMinutes");
  expect(leadTime.closest("label").textContent).toContain("SettingsPage.scheduledBootLeadTimeMinutesHint");
  expect(leadTime.closest("label").textContent).toContain("SettingsPage.fieldRange min=0 max=120");

  const gracePeriod = inputByKey("SettingsPage.windowGracePeriodMinutes");
  expect(gracePeriod.closest("label").textContent).toContain("SettingsPage.windowGracePeriodMinutesHint");
  expect(gracePeriod.closest("label").textContent).toContain("SettingsPage.fieldRange min=0 max=240");

  const expiryWarning = inputByKey("SettingsPage.expiryWarningHours");
  expect(expiryWarning.closest("label").textContent).toContain("SettingsPage.expiryWarningHoursHint");
  expect(expiryWarning.closest("label").textContent).toContain("SettingsPage.fieldRange min=1 max=720");
});

test("a decimal in an integer field shows the integer-specific message", async () => {
  await renderPage();

  await typeInto(inputByKey("SettingsPage.scheduledBootBatchSize"), "2.5");
  await submit();

  expect(mocks.updateConfig).not.toHaveBeenCalled();
  const message = mocks.toast.error.mock.calls.at(-1)[0];
  expect(message).toContain("SettingsPage.toastFieldOutOfRangeInteger");
  expect(message).toContain("SettingsPage.scheduledBootBatchSize");
  expect(message).toContain("min=1");
  expect(message).toContain("max=100");
  expect(message).not.toContain("scheduled_boot_batch_size");
});

test("a backend 422 names every rejected field by its label, not just the first message", async () => {
  mocks.updateConfig.mockRejectedValueOnce({
    status: 422,
    message: "Input should be less than or equal to 2",
    validationErrors: [
      { field: "memory_overcommit_ratio", msg: "Input should be less than or equal to 2", type: "less_than_equal" },
      { field: "cpu_overcommit_ratio", msg: "Input should be greater than or equal to 1", type: "greater_than_equal" },
    ],
  });
  await renderPage();

  /* 填在前端允許範圍內的值，逼後端回 422（前端檢查擋不住時仍要指出欄位） */
  await typeInto(inputByKey("SettingsPage.memoryOvercommitRatio"), "1.5");
  await typeInto(inputByKey("SettingsPage.cpuOvercommitRatio"), "2");
  await submit();

  expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
  const message = mocks.toast.error.mock.calls.at(-1)[0];
  expect(message).toContain("SettingsPage.memoryOvercommitRatio");
  expect(message).toContain("SettingsPage.cpuOvercommitRatio");
  expect(message).toContain("Input should be less than or equal to 2");
  expect(message).toContain("Input should be greater than or equal to 1");
});

test("clearing a field keeps it empty instead of turning it into 0", async () => {
  await renderPage();

  const weight = inputByKey("SettingsPage.placementResourceWeightCpu");
  await typeInto(weight, "");
  expect(weight.value).toBe("");

  await submit();
  /* 只有清空的欄位時不送出，權重不可被存成 0 */
  expect(mocks.updateConfig).not.toHaveBeenCalled();
  expect(inputByKey("SettingsPage.placementResourceWeightCpu").value).toBe("1");
});

test("clearing one field and changing another sends only the changed field", async () => {
  await renderPage();

  await typeInto(inputByKey("SettingsPage.placementResourceWeightCpu"), "");
  await typeInto(inputByKey("SettingsPage.cpuOvercommitRatio"), "3");
  await submit();

  expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
  expect(mocks.updateConfig.mock.calls[0][0]).toEqual({ cpu_overcommit_ratio: 3 });
});

test("fields are disabled while saving, so edits made mid-save are not overwritten by the response", async () => {
  let resolveUpdate;
  mocks.updateConfig.mockImplementation(() => new Promise((resolve) => { resolveUpdate = resolve; }));
  await renderPage();

  const cpu = inputByKey("SettingsPage.cpuOvercommitRatio");
  await typeInto(cpu, "5");
  await submit();

  expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
  expect(mocks.updateConfig.mock.calls[0][0]).toEqual({ cpu_overcommit_ratio: 5 });
  expect(cpu.disabled).toBe(true);

  resolveUpdate({ ...CONFIG, cpu_overcommit_ratio: 5 });
  await flush();

  expect(inputByKey("SettingsPage.cpuOvercommitRatio").disabled).toBe(false);
  expect(inputByKey("SettingsPage.cpuOvercommitRatio").value).toBe("5");
  expect(saveButton().disabled).toBe(true);
});

test("a failed first load shows a retryable error state instead of a blank form", async () => {
  mocks.getConfig.mockRejectedValue(new Error("boom"));
  await renderPage();

  expect(host.querySelectorAll('input[type="number"]')).toHaveLength(0);
  expect(host.querySelector("form")).toBeNull();
  expect(host.textContent).toContain("Error.title");
  expect([...host.querySelectorAll("button")].some((el) => el.textContent.includes("Error.retry"))).toBe(true);
});

describe("buildPayload", () => {
  test("skips unchanged and empty fields, and sends changed values as numbers", () => {
    const form = { ...CONFIG, cpu_overcommit_ratio: 2, placement_resource_weight_cpu: "", disk_overcommit_ratio: 1 };
    expect(buildPayload(form, CONFIG)).toEqual({ cpu_overcommit_ratio: 2 });
  });

  test("every field has a range limit", () => {
    for (const key of Object.keys(CONFIG)) {
      expect(SCHEDULER_FIELD_LIMITS[key], key).toBeDefined();
      expect(SCHEDULER_FIELD_LIMITS[key].min, key).toBeLessThanOrEqual(SCHEDULER_FIELD_LIMITS[key].max);
    }
  });
});

test("提前開機與時段寬限標明只影響週期規則的個人申請單、班級用自己的分鐘數", async () => {
  await renderPage();

  const text = host.textContent;
  expect(text).toContain("SettingsPage.scheduledBootLeadTimeMinutesHint");
  expect(text).toContain("SettingsPage.windowGracePeriodMinutesHint");
  /* 兩個欄位仍可編輯，提示只是說明適用範圍，不改成唯讀 */
  expect(inputByKey("SettingsPage.scheduledBootLeadTimeMinutes")).not.toBeNull();
  expect(inputByKey("SettingsPage.windowGracePeriodMinutes")).not.toBeNull();
});

describe("locale keys", () => {
  const KEYS = [
    "SettingsPage.fieldRange",
    "SettingsPage.toastFieldOutOfRange",
    "SettingsPage.toastFieldOutOfRangeInteger",
    "SettingsPage.toastValidationError",
    "SettingsPage.scheduledBootLeadTimeMinutesHint",
    "SettingsPage.windowGracePeriodMinutesHint",
  ];

  test.each([
    ["zh-TW", zhTW],
    ["en", en],
    ["ja", ja],
  ])("%s has the range hint and out-of-range message", (_locale, messages) => {
    for (const key of KEYS) {
      expect(typeof messages[key], key).toBe("string");
      expect(messages[key].trim(), key).not.toBe("");
    }
  });
});
