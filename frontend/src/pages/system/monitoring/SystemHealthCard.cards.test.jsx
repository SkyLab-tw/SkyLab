// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  getSystemHealth: vi.fn(),
  t: (key) => key,
}));

vi.mock("../../../services/monitoring", () => ({
  MonitoringService: { getSystemHealth: mocks.getSystemHealth },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { default: SystemHealthCard } = await import("./SystemHealthCard");

const GENERATED_AT = "2026-12-09T12:00:00Z";
const NOW = new Date(GENERATED_AT).getTime() / 1000;

const HEALTH = {
  status: "degraded",
  generated_at: GENERATED_AT,
  heartbeat_source: "redis",
  components: [],
  loops: [],
  tasks: [
    {
      loop: "scheduler", task: "cleanup", status: "ok",
      last_run_at: NOW - 60, last_success_at: NOW - 60,
      consecutive_failures: 0, last_duration_ms: 50, last_error: "old error",
    },
    {
      loop: "scheduler", task: "sync_vms", status: "failing",
      last_run_at: NOW - 180, last_success_at: NOW - 7200,
      consecutive_failures: 3, last_duration_ms: 120, last_error: "PVE timeout",
    },
  ],
};

let host;
let root;
let originalClientWidth;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  /* 任務明細預設收起：測試要看表格，先記成展開 */
  window.localStorage.setItem("skylab.monitoringHealthOpen", "1");
  /* happy-dom 沒有版面：包著表格的那一層（.tableScroll）當成手機寬（約 325px） */
  originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.firstElementChild?.tagName === "TABLE" ? 325 : 0; },
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  window.localStorage.removeItem("skylab.monitoringHealthOpen");
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
  else delete HTMLElement.prototype.clientWidth;
});

async function flush() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}

const cardCells = (row) => [...row.children].filter((td) => !td.hasAttribute("data-card-part"));

test("手機（約 325px）：一個任務一張卡片，名稱＋狀態、「迴圈 · 上次執行」，有問題的多一行錯誤；其餘點卡片展開", async () => {
  mocks.getSystemHealth.mockResolvedValue(HEALTH);
  await act(async () => root.render(withQueryClient(<SystemHealthCard />)));
  await flush();

  const table = host.querySelector("table");
  expect(table.getAttribute("data-layout")).toBe("cards");
  /* 有問題的排前面 */
  const [failingCard, okCard] = [...table.querySelectorAll("tbody tr")];

  const [name, status] = cardCells(failingCard);
  expect(cardCells(failingCard)).toHaveLength(2);
  expect(name.textContent).toBe(
    "sync_vmsSystemHealth.loop.scheduler · SystemHealth.colLastRun SystemHealth.agoMinutesPVE timeout",
  );
  expect(status.textContent).toBe("SystemHealth.status.failing");
  /* 正常的任務不帶出舊錯誤 */
  expect(cardCells(okCard)[0].textContent).not.toContain("old error");

  await act(async () => name.click());
  const details = failingCard.querySelector("[data-card-part='details']");
  expect([...details.querySelectorAll("dt")].map((dt) => dt.textContent)).toEqual([
    "SystemHealth.colLastSuccess",
    "SystemHealth.colFailures",
    "SystemHealth.colDuration",
    "SystemHealth.colLastError",
  ]);
  /* 上次成功不再接一行上次執行（卡片上已經有） */
  expect([...details.querySelectorAll("dd")].map((dd) => dd.textContent)).toEqual([
    "SystemHealth.agoHours",
    "3",
    "120 ms",
    "PVE timeout",
  ]);
});
