// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 課程期間內沒有任何上課日的班級（例如每週二上課、期間卻只有週三到週四）一個課次都沒有。
 * 建班精靈第五步按「稍後再送出」會進班級總覽，總覽算「本週課程」時讀了不存在的課次，
 * 整頁變成「這個畫面出了點問題」（Cannot read properties of undefined (reading 'date')）。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, test, vi } from "vitest";
import { Overview } from "./ClassWorkspacePage";
import { withQueryClient } from "../../../queries/testing";
import { TeachingClassesService } from "../../../services/teachingClasses";
import i18n from "../../../i18n";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() } }));

const tr = (key, options) => i18n.t(`ClassWorkspacePage.${key}`, { ns: "teaching", ...options });

afterEach(() => vi.restoreAllMocks());

test("沒有任何課次的準備中班級：總覽照常顯示，課程卡是「沒有課程週次」的空狀態", async () => {
  vi.spyOn(TeachingClassesService, "capacityPreview").mockResolvedValue({
    ready: true, issues: [], machine_count: 1, cpu_cores: 2, memory_mb: 2048, disk_gb: 16, ip_count: 1,
  });
  const item = {
    id: "c1", status: "planning", timezone: "Asia/Taipei",
    students: [{ id: "s1", email: "s1@example.edu", machines: [] }],
    nodes: [{ id: "n1", name: "Web" }],
    course_environment: { id: "env-1", name: "Web" },
    weeks: [], jobs: [], instructorMachine: null,
    startDate: "2026-10-21", endDate: "2026-10-22", bootLeadMinutes: 10, shutdownGraceMinutes: 30,
  };
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(withQueryClient(
      <Overview item={item} template={null} onProvision={() => {}} onNavigate={() => {}} onRetry={() => {}} onReset={() => {}} onReclaim={() => {}} provisioning={false} recovering={false} lifecycleBusy={false} />,
    ));
  });

  expect(container.querySelector('[data-guide="class-overview-status"]')).toBeTruthy();
  expect(container.querySelector('[data-guide="class-overview-week"]').textContent).toContain(tr("noWeeksTitle"));

  act(() => root.unmount());
  container.remove();
});
