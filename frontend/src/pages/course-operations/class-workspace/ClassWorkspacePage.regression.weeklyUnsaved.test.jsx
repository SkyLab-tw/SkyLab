// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 每週內容的未存修改：打字後切分頁或重新整理要先確認；儲存途中又改過的
 * 修改不能被回應蓋掉；已發布週次把主題清空後不能儲存。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { toast } from "sonner";

import ClassWorkspacePage, { WeeklyContent } from "./ClassWorkspacePage";
import { UnsavedChangesProvider } from "../../../contexts/UnsavedChangesContext";
import { createQueryClient } from "../../../queries/queryClient";
import { withQueryClient } from "../../../queries/testing";
import { CourseEnvironmentsService } from "../../../services/courseEnvironments";
import { TeachingClassesService } from "../../../services/teachingClasses";
import i18n from "../../../i18n";

const confirmMock = vi.hoisted(() => vi.fn());

vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: "teacher" } }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => confirmMock }));

beforeEach(() => {
  confirmMock.mockReset();
  vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
});

afterEach(() => {
  vi.restoreAllMocks();
  Object.values(toast).forEach((fn) => fn.mockClear());
});

async function settle() {
  await act(async () => {
    for (let tick = 0; tick < 6; tick += 1) {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    }
  });
}

function gate() {
  let open;
  const opened = new Promise((resolve) => { open = resolve; });
  return { opened, open };
}

const WEEK = {
  id: "w1", week: 1, week_number: 1, date: "2026-09-07", session_date: "2026-09-07",
  title: "Linux 權限", target: "", target_node_key: null, status: "draft", files: [],
};

function weeklyItem(weeks = [WEEK]) {
  return { id: "c1", status: "active", nodes: [], weeks };
}

function titleInput(container) {
  return container.querySelector('[data-guide="class-weekly-row"] input:not([type="file"])');
}

function typeTitle(container, value) {
  const input = titleInput(container);
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function beforeUnloadBlocked() {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

async function mountWeekly(item) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const render = (nextItem) => {
    act(() => {
      root.render(withQueryClient(
        <MemoryRouter>
          <UnsavedChangesProvider>
            <WeeklyContent item={nextItem} onRefresh={vi.fn()} />
          </UnsavedChangesProvider>
        </MemoryRouter>,
      ));
    });
  };
  render(item);
  await settle();
  return {
    container,
    rerender: async (nextItem) => { render(nextItem); await settle(); },
    cleanup: () => { act(() => root.unmount()); container.remove(); },
  };
}

test("打了主題還沒儲存時重新整理會被攔，儲存成功後不再攔", async () => {
  vi.spyOn(TeachingClassesService, "replaceWeeks").mockResolvedValue({ id: "c1", weeks: [] });
  const { container, cleanup } = await mountWeekly(weeklyItem());
  expect(beforeUnloadBlocked()).toBe(false);

  typeTitle(container, "打到一半");
  await settle();
  expect(beforeUnloadBlocked()).toBe(true);

  await act(async () => {
    container.querySelector('[data-guide="class-weekly-save"] button').click();
    await settle();
  });
  expect(beforeUnloadBlocked()).toBe(false);
  cleanup();
});

test("儲存回來時，儲存途中又改的主題不會被送出時的版本蓋掉", async () => {
  const saving = gate();
  const serverClass = {
    id: "c1",
    weeks: [{ id: 1, week_number: 1, session_date: "2026-09-07", title: "Linux 權限", status: "draft", files: [] }],
  };
  vi.spyOn(TeachingClassesService, "replaceWeeks").mockImplementation(async () => {
    await saving.opened;
    return serverClass;
  });
  const { container, rerender, cleanup } = await mountWeekly(weeklyItem());

  await act(async () => {
    container.querySelector('[data-guide="class-weekly-save"] button').click();
    await settle();
  });
  typeTitle(container, "防火牆設定");
  await settle();

  saving.open();
  await settle();
  /* 班級快取換成伺服器回來的版本（送出時的舊主題）後，畫面仍留著途中打的字 */
  await rerender(weeklyItem());
  expect(titleInput(container).value).toBe("防火牆設定");
  cleanup();
});

test("已發布週次把主題清空後按儲存：不送出，提示並把游標帶回主題欄", async () => {
  const replaceWeeks = vi.spyOn(TeachingClassesService, "replaceWeeks").mockResolvedValue({ id: "c1", weeks: [] });
  const published = { ...WEEK, status: "published" };
  const { container, cleanup } = await mountWeekly(weeklyItem([published]));

  typeTitle(container, "");
  await settle();
  await act(async () => {
    container.querySelector('[data-guide="class-weekly-save"] button').click();
    await settle();
  });

  expect(replaceWeeks).not.toHaveBeenCalled();
  expect(toast.info).toHaveBeenCalledWith(i18n.t("ClassWorkspacePage.publishNeedsTopicHint", { ns: "teaching" }));
  expect(titleInput(container).getAttribute("aria-invalid")).toBe("true");
  cleanup();
});

test("未儲存時切分頁先確認：取消留在每週內容，同意才走", async () => {
  const serverWeeks = [1, 2].map((number) => ({
    id: `w${number}`, week_number: number, session_date: `2026-09-0${number + 6}`,
    title: `主題 ${number}`, target_node_key: null, status: "draft", files: [],
  }));
  vi.spyOn(TeachingClassesService, "get").mockResolvedValue({
    id: "c1", name: "Linux", term: "115-1", location: "", status: "active", timezone: "Asia/Taipei",
    start_date: "2026-09-01", end_date: "2027-01-31", boot_lead_minutes: 10, shutdown_grace_minutes: 30,
    machine_nodes: [], students: [], schedule_slots: [], late_join: { limit: 5, used: 0 }, weeks: serverWeeks,
  });
  const client = createQueryClient({ queries: { refetchOnWindowFocus: false } });
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  act(() => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/class-management/c1/weekly"]}>
        <UnsavedChangesProvider>
          <Routes><Route path="/class-management/:classId/:section" element={<ClassWorkspacePage />} /></Routes>
        </UnsavedChangesProvider>
      </MemoryRouter>,
      client,
    ));
  });
  await settle();

  const rowInput = host.querySelector('[data-guide="class-weekly-row"] input:not([type="file"])');
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(rowInput, "改過的主題");
    rowInput.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await settle();

  const studentsTab = host.querySelectorAll('[data-guide-tab="class-section"]')[1];
  confirmMock.mockResolvedValueOnce(false);
  await act(async () => { studentsTab.click(); await settle(); });
  expect(confirmMock).toHaveBeenCalledTimes(1);
  expect(host.querySelector('[data-guide="class-weekly-list"]')).toBeTruthy();

  confirmMock.mockResolvedValueOnce(true);
  await act(async () => { studentsTab.click(); await settle(); });
  expect(host.querySelector('[data-guide="class-weekly-list"]')).toBeNull();

  act(() => root.unmount());
  host.remove();
  client.clear();
});

test("未儲存時按返回班級管理先確認：取消留在每週內容，同意才離開", async () => {
  const serverWeeks = [1, 2].map((number) => ({
    id: `w${number}`, week_number: number, session_date: `2026-09-0${number + 6}`,
    title: `主題 ${number}`, target_node_key: null, status: "draft", files: [],
  }));
  vi.spyOn(TeachingClassesService, "get").mockResolvedValue({
    id: "c1", name: "Linux", term: "115-1", location: "", status: "active", timezone: "Asia/Taipei",
    start_date: "2026-09-01", end_date: "2027-01-31", boot_lead_minutes: 10, shutdown_grace_minutes: 30,
    machine_nodes: [], students: [], schedule_slots: [], late_join: { limit: 5, used: 0 }, weeks: serverWeeks,
  });
  const client = createQueryClient({ queries: { refetchOnWindowFocus: false } });
  const host = document.createElement("div");
  document.body.appendChild(host);
  const root = createRoot(host);
  act(() => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/class-management/c1/weekly"]}>
        <UnsavedChangesProvider>
          <Routes>
            <Route path="/class-management/:classId/:section" element={<ClassWorkspacePage />} />
            <Route path="/class-management" element={<div data-testid="class-management">班級管理</div>} />
          </Routes>
        </UnsavedChangesProvider>
      </MemoryRouter>,
      client,
    ));
  });
  await settle();

  const rowInput = host.querySelector('[data-guide="class-weekly-row"] input:not([type="file"])');
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(rowInput, "改過的主題");
    rowInput.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await settle();

  const backButton = () => Array.from(host.querySelectorAll("button")).find(
    (button) => button.textContent.includes(i18n.t("ClassWorkspacePage.backToClassManagementBtn", { ns: "teaching" })),
  );
  expect(backButton()).toBeTruthy();

  confirmMock.mockResolvedValueOnce(false);
  await act(async () => { backButton().click(); await settle(); });
  expect(confirmMock).toHaveBeenCalledTimes(1);
  expect(host.querySelector('[data-guide="class-weekly-list"]')).toBeTruthy();
  expect(host.querySelector('[data-testid="class-management"]')).toBeNull();

  confirmMock.mockResolvedValueOnce(true);
  await act(async () => { backButton().click(); await settle(); });
  expect(host.querySelector('[data-guide="class-weekly-list"]')).toBeNull();
  expect(host.querySelector('[data-testid="class-management"]')).toBeTruthy();

  act(() => root.unmount());
  host.remove();
  client.clear();
});
