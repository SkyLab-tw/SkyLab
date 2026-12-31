// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({ getMyUsage: vi.fn() }));

/* 把插值參數印出來，否則 used／max／unit 全部看不到，數字錯了測試也不會紅 */
const i18n = vi.hoisted(() => ({
  t: (key, params) => (params ? `${key}${JSON.stringify(params)}` : key),
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => i18n,
}));
vi.mock("../../services/quotas", () => ({ QuotasService: { getMyUsage: mocks.getMyUsage } }));

import QuotaUsageBar from "./QuotaUsageBar";
import { createTestQueryClient, withQueryClient } from "../../queries/testing";
import { quotaKeys } from "../../queries/quotas";

const usage = {
  used_cpu_cores: 2, used_memory_mb: 2048, used_disk_gb: 20, used_instances: 1,
  quota: { max_cpu_cores: 8, max_memory_mb: 8192, max_disk_gb: 100, max_instances: 4 },
};

let host;
let root;
let client;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function render() {
  await act(async () => root.render(withQueryClient(<MemoryRouter><QuotaUsageBar /></MemoryRouter>, client)));
  await flush();
}

async function renderWith(data) {
  mocks.getMyUsage.mockResolvedValueOnce(data);
  await render();
}

function meterValues() {
  return [...host.querySelectorAll('[class*="meterValue"]')].map((el) => el.textContent);
}

function fillWidths() {
  return [...host.querySelectorAll('[class*="meterFill"]')].map((el) => el.style.width);
}

function fillClasses() {
  return [...host.querySelectorAll('[class*="meterFill"]')].map((el) => el.className);
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

test("QuotaUsageBar is exported from components/QuotaUsageBar", () => {
  expect(typeof QuotaUsageBar).toBe("function");
});

test("renders nothing until the usage arrives, then the meters", async () => {
  let resolveUsage;
  mocks.getMyUsage.mockImplementationOnce(() => new Promise((resolve) => { resolveUsage = resolve; }));
  await render();
  expect(host.innerHTML).toBe("");

  await act(async () => resolveUsage(usage));
  await flush();
  expect(host.textContent).toContain("QuotaUsageBar.title");
  expect(meterValues()).toEqual([
    'QuotaUsageBar.usedOfMax{"used":2,"max":8,"unit":"QuotaUsageBar.unitCores"}',
    'QuotaUsageBar.usedOfMax{"used":2,"max":8,"unit":"GB"}',
    'QuotaUsageBar.usedOfMax{"used":20,"max":100,"unit":"GB"}',
    'QuotaUsageBar.usedOfMax{"used":1,"max":4,"unit":"QuotaUsageBar.unitInstances"}',
  ]);
  expect(fillWidths()).toEqual(["25%", "25%", "20%", "25%"]);
  expect(host.textContent).not.toContain("QuotaUsageBar.nearLimitHint");
  expect(host.textContent).not.toContain("Error.generic");
});

test("a background refresh failure keeps the last numbers", async () => {
  mocks.getMyUsage.mockResolvedValueOnce(usage).mockRejectedValueOnce(new Error("503"));
  await render();
  await act(async () => { await client.refetchQueries({ queryKey: quotaKeys.myUsage }); });
  await flush();

  expect(mocks.getMyUsage).toHaveBeenCalledTimes(2);
  expect(meterValues()).toEqual([
    'QuotaUsageBar.usedOfMax{"used":2,"max":8,"unit":"QuotaUsageBar.unitCores"}',
    'QuotaUsageBar.usedOfMax{"used":2,"max":8,"unit":"GB"}',
    'QuotaUsageBar.usedOfMax{"used":20,"max":100,"unit":"GB"}',
    'QuotaUsageBar.usedOfMax{"used":1,"max":4,"unit":"QuotaUsageBar.unitInstances"}',
  ]);
  expect(fillWidths()).toEqual(["25%", "25%", "20%", "25%"]);
  expect(host.textContent).not.toContain("Error.generic");
});

test("a first-load failure shows the placeholder and keeps it while the next poll retries", async () => {
  let resolveRetry;
  mocks.getMyUsage
    .mockRejectedValueOnce(new Error("503"))
    .mockImplementationOnce(() => new Promise((resolve) => { resolveRetry = resolve; }));
  await render();
  expect(host.textContent).toContain("Error.generic");

  act(() => { client.refetchQueries({ queryKey: quotaKeys.myUsage }); });
  await flush();
  expect(host.textContent).toContain("Error.generic");

  await act(async () => resolveRetry(usage));
  await flush();
  expect(meterValues()).toEqual([
    'QuotaUsageBar.usedOfMax{"used":2,"max":8,"unit":"QuotaUsageBar.unitCores"}',
    'QuotaUsageBar.usedOfMax{"used":2,"max":8,"unit":"GB"}',
    'QuotaUsageBar.usedOfMax{"used":20,"max":100,"unit":"GB"}',
    'QuotaUsageBar.usedOfMax{"used":1,"max":4,"unit":"QuotaUsageBar.unitInstances"}',
  ]);
  expect(host.textContent).not.toContain("Error.generic");
});

test("memory proportion uses raw MB, not GB rounded to an integer", async () => {
  await renderWith({
    used_cpu_cores: 1, used_memory_mb: 1536, used_disk_gb: 10, used_instances: 1,
    quota: { max_cpu_cores: 8, max_memory_mb: 2048, max_disk_gb: 100, max_instances: 4 },
  });

  expect(meterValues()[1]).toBe('QuotaUsageBar.usedOfMax{"used":1.5,"max":2,"unit":"GB"}');
  expect(fillWidths()[1]).toBe("75%");
  expect(fillClasses()[1]).not.toContain("meterFill_danger");
  expect(host.textContent).not.toContain("QuotaUsageBar.nearLimitHint");
});

test("a 256 MB memory quota is not rounded down to unlimited", async () => {
  await renderWith({
    used_cpu_cores: 1, used_memory_mb: 128, used_disk_gb: 10, used_instances: 1,
    quota: { max_cpu_cores: 8, max_memory_mb: 256, max_disk_gb: 100, max_instances: 4 },
  });

  expect(meterValues()[1]).toBe('QuotaUsageBar.usedOfMax{"used":0.1,"max":0.3,"unit":"GB"}');
  expect(fillWidths()[1]).toBe("50%");
  expect(host.textContent).not.toContain("QuotaUsageBar.unlimited");
});

test("max 0 shows unlimited for every meter with a zero-width fill", async () => {
  await renderWith({
    used_cpu_cores: 3, used_memory_mb: 1536, used_disk_gb: 20, used_instances: 2,
    quota: { max_cpu_cores: 0, max_memory_mb: 0, max_disk_gb: 0, max_instances: 0 },
  });

  expect(meterValues()).toEqual([
    'QuotaUsageBar.unlimited{"used":3,"unit":"QuotaUsageBar.unitCores"}',
    'QuotaUsageBar.unlimited{"used":1.5,"unit":"GB"}',
    'QuotaUsageBar.unlimited{"used":20,"unit":"GB"}',
    'QuotaUsageBar.unlimited{"used":2,"unit":"QuotaUsageBar.unitInstances"}',
  ]);
  expect(fillWidths()).toEqual(["0%", "0%", "0%", "0%"]);
  expect(host.textContent).not.toContain("QuotaUsageBar.nearLimitHint");
});

test("90% usage marks the meter danger and shows the near-limit hint without a link", async () => {
  await renderWith({
    used_cpu_cores: 1, used_memory_mb: 1024, used_disk_gb: 90, used_instances: 1,
    quota: { max_cpu_cores: 8, max_memory_mb: 8192, max_disk_gb: 100, max_instances: 4 },
  });

  expect(fillWidths()[2]).toBe("90%");
  expect(fillClasses()[2]).toContain("meterFill_danger");
  expect(host.textContent).toContain("QuotaUsageBar.nearLimitHint");
  expect(host.textContent).not.toContain("QuotaUsageBar.nearLimitLink");
  expect(host.querySelector("a")).toBeNull();
});

test("89% usage stays below the danger threshold and shows no near-limit hint", async () => {
  await renderWith({
    used_cpu_cores: 1, used_memory_mb: 1024, used_disk_gb: 89, used_instances: 1,
    quota: { max_cpu_cores: 8, max_memory_mb: 8192, max_disk_gb: 100, max_instances: 4 },
  });

  expect(fillWidths()[2]).toBe("89%");
  expect(fillClasses()[2]).not.toContain("meterFill_danger");
  expect(host.textContent).not.toContain("QuotaUsageBar.nearLimitHint");
});
