// @vitest-environment happy-dom
/*
 * 資源政策頁的「每班補加上限」（class_late_join_limit）：班級可以上課之後，老師不經審核最多能補加幾位學生。
 * 0 是合法值（只有管理員能補加），表單要照原樣顯示 0、不能當成空白；改值後存檔要把數字送出去。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import en from "../../../locales/en/system.json";
import ja from "../../../locales/ja/system.json";
import zhTW from "../../../locales/zh-TW/system.json";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateConfig: vi.fn(),
  /* t 要是穩定的參照：表單初始化的效果依賴 SECTIONS，每次 render 換新的 t 會一直重建 */
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/governance", () => ({
  GovernanceService: { getConfig: mocks.getConfig, updateConfig: mocks.updateConfig },
}));
vi.mock("./QuotasSection", () => ({ default: () => null }));
vi.mock("./AiQuotaCard", () => ({ default: () => null }));
vi.mock("./AiModelLimitsSection", () => ({ default: () => null }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({ useUnsavedChangesGuard: () => {} }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { default: GovernancePage } = await import("./GovernancePage");

/* 與 GET /governance/config 的回應同形狀（值取各欄預設） */
function governanceConfig(overrides = {}) {
  return {
    alerts_enabled: true,
    alert_cpu_threshold: 90,
    alert_memory_threshold: 90,
    alert_disk_threshold: 90,
    alert_cooldown_minutes: 30,
    alert_check_interval_seconds: 60,
    alert_email_enabled: true,
    ttl_enabled: true,
    expiry_warn_days: 3,
    expiry_grace_delete_days: 7,
    idle_detection_enabled: true,
    idle_cpu_threshold_percent: 1,
    idle_window_hours: 48,
    idle_notify_after_hours: 12,
    idle_grace_hours: 24,
    idle_scan_batch_size: 20,
    workload_advisor_enabled: true,
    mining_detection_enabled: true,
    mining_cpu_threshold_percent: 90,
    mining_window_hours: 6,
    mining_scan_batch_size: 20,
    mining_auto_suspend: true,
    provision_max_concurrency: 4,
    snapshot_cleanup_enabled: true,
    snapshot_retention_days: 7,
    student_snapshot_max_count: 3,
    student_backup_max_count: 2,
    class_late_join_limit: 5,
    ...overrides,
  };
}

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  /* 存檔回傳送出去的內容，跟後端存好後回整份設定一樣 */
  mocks.updateConfig.mockImplementation(async (payload) => ({ ...payload }));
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

async function renderPage(config) {
  mocks.getConfig.mockResolvedValue(config);
  await act(async () => root.render(withQueryClient(<GovernancePage />, createTestQueryClient())));
  await flush();
  await flush();
}

function lateJoinLimitInput() {
  const label = [...host.querySelectorAll("label")]
    .find((el) => el.textContent.includes("GovernanceTab.classLateJoinLimit"));
  return label?.querySelector('input[type="number"]') ?? null;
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
  return [...host.querySelectorAll("button")].find((el) => el.textContent === "GovernanceTab.saveConfig");
}

test("the limit sits in its own card after the clone concurrency card, with a title and a description", async () => {
  await renderPage(governanceConfig());

  const titles = [...host.querySelectorAll("h3")].map((el) => el.textContent);
  expect(titles.indexOf("GovernanceTab.classLateJoinTitle")).toBe(titles.indexOf("GovernanceTab.cloneConcurrencyTitle") + 1);

  const card = [...host.querySelectorAll("h3")]
    .find((el) => el.textContent === "GovernanceTab.classLateJoinTitle").parentElement;
  expect(card.textContent).toContain("GovernanceTab.classLateJoinDesc");
  /* 這張卡只有一個數字欄位，沒有開關 */
  expect(card.querySelectorAll('input[type="number"]')).toHaveLength(1);
  expect(card.querySelectorAll('input[type="checkbox"]')).toHaveLength(0);

  const input = lateJoinLimitInput();
  expect(card.contains(input)).toBe(true);
  expect(input.min).toBe("0");
  expect(input.max).toBe("50");
});

test("a limit of 0 is shown as 0, and changing it to 8 saves the number 8", async () => {
  await renderPage(governanceConfig({ class_late_join_limit: 0 }));

  const input = lateJoinLimitInput();
  expect(input.value).toBe("0");
  expect(saveButton().disabled).toBe(true);

  await typeInto(input, "8");
  expect(saveButton().disabled).toBe(false);

  await submit();

  expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
  /* 只送有變更的欄位，不把其餘欄位的舊值整份送回去蓋掉別人剛改的設定 */
  expect(mocks.updateConfig.mock.calls[0][0]).toEqual({ class_late_join_limit: 8 });
  expect(mocks.toast.success).toHaveBeenCalledWith("GovernanceTab.toastSaved");
  expect(lateJoinLimitInput().value).toBe("8");
});

test("changing the limit to 0 saves the number 0, not an empty value", async () => {
  await renderPage(governanceConfig({ class_late_join_limit: 5 }));

  const input = lateJoinLimitInput();
  expect(input.value).toBe("5");

  await typeInto(input, "0");
  expect(saveButton().disabled).toBe(false);

  await submit();

  expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
  expect(mocks.updateConfig.mock.calls[0][0].class_late_join_limit).toBe(0);
  expect(lateJoinLimitInput().value).toBe("0");
});

test("saving only sends the field that changed, not the whole stale form", async () => {
  await renderPage(governanceConfig());

  const cpuInput = [...host.querySelectorAll("label")]
    .find((el) => el.textContent.includes("GovernanceTab.alertCpuThreshold"))
    .querySelector('input[type="number"]');
  await typeInto(cpuInput, "95");
  await submit();

  expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
  expect(mocks.updateConfig.mock.calls[0][0]).toEqual({ alert_cpu_threshold: 95 });
});

test("fields are disabled while saving, so edits made mid-save are not overwritten by the response", async () => {
  let resolveUpdate;
  mocks.updateConfig.mockImplementation(() => new Promise((resolve) => { resolveUpdate = resolve; }));
  await renderPage(governanceConfig({ class_late_join_limit: 5 }));

  const input = lateJoinLimitInput();
  await typeInto(input, "8");
  await submit();

  expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
  expect(mocks.updateConfig.mock.calls[0][0]).toEqual({ class_late_join_limit: 8 });
  expect(input.disabled).toBe(true);

  resolveUpdate(governanceConfig({ class_late_join_limit: 8 }));
  await flush();

  expect(lateJoinLimitInput().disabled).toBe(false);
  expect(lateJoinLimitInput().value).toBe("8");
  expect(saveButton().disabled).toBe(true);
});

describe("locale keys", () => {
  const KEYS = [
    "GovernanceTab.classLateJoinTitle",
    "GovernanceTab.classLateJoinDesc",
    "GovernanceTab.classLateJoinLimit",
  ];

  test.each([
    ["zh-TW", zhTW],
    ["en", en],
    ["ja", ja],
  ])("%s has the title, description and field label", (_locale, messages) => {
    for (const key of KEYS) {
      expect(typeof messages[key], key).toBe("string");
      expect(messages[key].trim(), key).not.toBe("");
    }
  });
});
