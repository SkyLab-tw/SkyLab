// @vitest-environment happy-dom
/*
 * 資源政策頁有四張各自儲存的表單：治理設定、全域預設配額、AI 帳號額度、AI 模型每人上限。
 * 跳離守衛只有一個（UnsavedChangesContext 一頁一個 dirty），任何一張有未儲存的修改都要攔；
 * 之前只算治理設定，改了配額或模型上限直接離開，輸入就默默不見。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  getConfig: vi.fn(),
  updateConfig: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
  /* 守衛最後拿到的值，與三張配額卡拿到的回報函式 */
  guard: { last: undefined },
  report: { quotas: null, aiQuota: null, aiModelLimits: null },
}));

vi.mock("../../../services/governance", () => ({
  GovernanceService: { getConfig: mocks.getConfig, updateConfig: mocks.updateConfig },
}));
vi.mock("./QuotasSection", () => ({
  default: ({ onDirtyChange }) => {
    mocks.report.quotas = onDirtyChange;
    return null;
  },
}));
vi.mock("./AiQuotaCard", () => ({
  default: ({ onDirtyChange }) => {
    mocks.report.aiQuota = onDirtyChange;
    return <div data-card="aiQuota" />;
  },
}));
vi.mock("./AiModelLimitsSection", () => ({
  default: ({ onDirtyChange }) => {
    mocks.report.aiModelLimits = onDirtyChange;
    return <div data-card="aiModelLimits" />;
  },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({
  useUnsavedChangesGuard: (dirty) => {
    mocks.guard.last = dirty;
  },
}));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { default: GovernancePage } = await import("./GovernancePage");

const CONFIG = {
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
};

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.guard.last = undefined;
  mocks.report.quotas = null;
  mocks.report.aiQuota = null;
  mocks.report.aiModelLimits = null;
  mocks.getConfig.mockResolvedValue({ ...CONFIG });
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
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
  });
}

async function renderPage() {
  await act(async () => root.render(withQueryClient(<GovernancePage />, createTestQueryClient())));
  await flush();
  await flush();
}

async function report(part, value) {
  await act(async () => mocks.report[part](value));
}

async function typeInto(input, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function lateJoinLimitInput() {
  const label = [...host.querySelectorAll("label")]
    .find((el) => el.textContent.includes("GovernanceTab.classLateJoinLimit"));
  return label.querySelector('input[type="number"]');
}

test("nothing changed: leaving is not stopped", async () => {
  await renderPage();
  expect(mocks.guard.last).toBe(false);
});

test("unsaved edits in the global quota, AI account quota or AI model limits card stop leaving", async () => {
  await renderPage();

  await report("quotas", true);
  expect(mocks.guard.last).toBe(true);
  await report("quotas", false);
  expect(mocks.guard.last).toBe(false);

  await report("aiQuota", true);
  expect(mocks.guard.last).toBe(true);
  await report("aiQuota", false);
  expect(mocks.guard.last).toBe(false);

  await report("aiModelLimits", true);
  expect(mocks.guard.last).toBe(true);
});

test("the AI API section comes after quotas and holds the account quota and model limits cards", async () => {
  await renderPage();
  const headings = [...host.querySelectorAll("h2")].map((h) => h.textContent);
  expect(headings).toEqual([
    "SettingsPage.governanceSectionTitle",
    "SettingsPage.quotasTitle",
    "SettingsPage.aiApiSectionTitle",
  ]);
  /* 兩張卡不只是被渲染，還要真的放在 AI API 區塊裡、且帳號額度在模型上限前面 */
  const aiApiSection = host.querySelector('section[aria-labelledby="ai-api-section-title"]');
  expect(aiApiSection).not.toBeNull();
  expect(aiApiSection.contains(host.querySelector('[data-card="aiQuota"]'))).toBe(true);
  expect(aiApiSection.contains(host.querySelector('[data-card="aiModelLimits"]'))).toBe(true);
  expect(
    [...aiApiSection.querySelectorAll("[data-card]")].map((el) => el.dataset.card),
  ).toEqual(["aiQuota", "aiModelLimits"]);
});

test("one card going back to saved does not clear another card's unsaved edits", async () => {
  await renderPage();

  await typeInto(lateJoinLimitInput(), "8");
  expect(mocks.guard.last).toBe(true);

  await report("aiModelLimits", true);
  await report("aiModelLimits", false);
  /* 治理設定還沒存，守衛要留著 */
  expect(mocks.guard.last).toBe(true);

  await typeInto(lateJoinLimitInput(), "5");
  expect(mocks.guard.last).toBe(false);
});
