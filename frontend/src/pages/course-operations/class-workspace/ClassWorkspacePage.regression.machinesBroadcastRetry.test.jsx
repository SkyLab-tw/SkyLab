// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { toast } from "sonner";

import ClassWorkspacePage, { Machines, StudentMachines } from "./ClassWorkspacePage";
import { createQueryClient } from "../../../queries/queryClient";
import { classroomKeys } from "../../../queries/classroom";
import { withQueryClient } from "../../../queries/testing";
import { CourseEnvironmentsService } from "../../../services/courseEnvironments";
import { TeachingClassesService } from "../../../services/teachingClasses";
import { ClassroomService } from "../../../services/classroom";
import i18n from "../../../i18n";

beforeAll(() => i18n.loadLanguages(["en", "ja"]));

const confirmMock = vi.hoisted(() => vi.fn());

vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: "teacher" } }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => confirmMock }));
vi.mock("../../../components/Classroom/ClassroomWatchDialog", () => ({ default: () => null }));

afterEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
  Object.values(toast).forEach((fn) => fn.mockClear());
});

async function flush() {
  for (let tick = 0; tick < 3; tick += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  }
}

const tr = (key, options) => i18n.t(`ClassWorkspacePage.${key}`, { ns: "teaching", ...options });

function mountMachines(props) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(withQueryClient(
      <MemoryRouter>
        <Machines {...props} />
      </MemoryRouter>,
    ));
  });
  return {
    container,
    cleanup: () => {
      act(() => root.unmount());
      container.remove();
    },
  };
}

function mountStudentMachines(item, client) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(withQueryClient(<StudentMachines item={item} />, client));
  });
  return {
    container,
    cleanup: () => {
      act(() => root.unmount());
      container.remove();
    },
  };
}

async function mountDefaultPage() {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/class-management/c1/overview"]}>
        <Routes>
          <Route path="/class-management/:classId/:section" element={<ClassWorkspacePage />} />
        </Routes>
      </MemoryRouter>,
    ));
  });
  await act(async () => { await flush(); });
  return {
    container,
    cleanup: () => {
      act(() => root.unmount());
      container.remove();
    },
  };
}

const planningItem = {
  id: "c1", status: "planning", nodes: [], publications: [], topologyEdges: [], students: [], course_environment: null,
};

function candidate(id, name) {
  return {
    id, versionId: `${id}-v1`, name, version: 1, description: "",
    nodes: [{ name: "Web", cpu: 2, memory: 2, disk: 20, sourceTemplateId: "template-1" }],
  };
}

const envChoiceButtons = (container) => [...container.querySelectorAll("button")].filter((button) => button.textContent.includes("環境 A") || button.textContent.includes("環境 B"));

test("選教學環境送出中時所有選項都停用，第二個點選不會再送出", async () => {
  let resolveSelect;
  const selectCourse = vi.spyOn(TeachingClassesService, "selectCourse")
    .mockImplementation(() => new Promise((resolve) => { resolveSelect = resolve; }));
  const onTemplate = vi.fn();
  const onRefresh = vi.fn();
  const templates = [candidate("env-a", "環境 A"), candidate("env-b", "環境 B")];
  const { container, cleanup } = mountMachines({
    item: planningItem, templates, template: null, onRefresh, onTemplate, createdTemplateId: undefined,
  });

  const buttons = envChoiceButtons(container);
  expect(buttons).toHaveLength(2);
  expect(buttons.every((button) => !button.disabled)).toBe(true);

  await act(async () => {
    buttons[0].click();
    await flush();
  });
  expect(selectCourse).toHaveBeenCalledTimes(1);
  expect(envChoiceButtons(container).every((button) => button.disabled)).toBe(true);

  await act(async () => {
    envChoiceButtons(container)[1].click();
    await flush();
  });
  expect(selectCourse).toHaveBeenCalledTimes(1);

  await act(async () => {
    resolveSelect({ id: "c1" });
    await flush();
  });
  expect(onTemplate).toHaveBeenCalledWith("env-a");
  expect(onRefresh).toHaveBeenCalledWith({ id: "c1" });
  expect(envChoiceButtons(container).every((button) => !button.disabled)).toBe(true);
  cleanup();
});

test("選教學環境失敗時選項重新啟用，可以再選一次", async () => {
  const selectCourse = vi.spyOn(TeachingClassesService, "selectCourse")
    .mockRejectedValueOnce(new Error("套用失敗"))
    .mockResolvedValue({ id: "c1" });
  const onTemplate = vi.fn();
  const onRefresh = vi.fn();
  const templates = [candidate("env-a", "環境 A"), candidate("env-b", "環境 B")];
  const { container, cleanup } = mountMachines({
    item: planningItem, templates, template: null, onRefresh, onTemplate, createdTemplateId: undefined,
  });

  await act(async () => {
    envChoiceButtons(container)[0].click();
    await flush();
  });
  expect(selectCourse).toHaveBeenCalledTimes(1);
  expect(toast.error).toHaveBeenCalledWith("套用失敗");
  expect(onTemplate).not.toHaveBeenCalled();
  expect(onRefresh).not.toHaveBeenCalled();
  expect(envChoiceButtons(container).every((button) => !button.disabled)).toBe(true);

  await act(async () => {
    envChoiceButtons(container)[0].click();
    await flush();
  });
  expect(selectCourse).toHaveBeenCalledTimes(2);
  expect(onTemplate).toHaveBeenCalledWith("env-a");
  expect(onRefresh).toHaveBeenCalledWith({ id: "c1" });
  cleanup();
});

test("同一 tick 內連點兩個選項只送出一次", async () => {
  let resolveSelect;
  const selectCourse = vi.spyOn(TeachingClassesService, "selectCourse")
    .mockImplementation(() => new Promise((resolve) => { resolveSelect = resolve; }));
  const { container, cleanup } = mountMachines({
    item: planningItem, templates: [candidate("env-a", "環境 A"), candidate("env-b", "環境 B")],
    template: null, onRefresh: vi.fn(), onTemplate: vi.fn(), createdTemplateId: undefined,
  });

  const buttons = envChoiceButtons(container);
  act(() => {
    buttons[0].click();
    buttons[1].click();
  });
  await act(async () => { await flush(); });
  expect(selectCourse).toHaveBeenCalledTimes(1);
  expect(envChoiceButtons(container).every((button) => button.disabled)).toBe(true);

  await act(async () => {
    resolveSelect({ id: "c1" });
    await flush();
  });
  expect(envChoiceButtons(container).every((button) => !button.disabled)).toBe(true);
  cleanup();
});

test("已發布環境還在載入時不顯示「沒有已發布環境」，載入完成且為空才顯示", async () => {
  const loading = mountMachines({
    item: planningItem, templates: [], template: null, onRefresh: vi.fn(), onTemplate: vi.fn(),
    templatesLoading: true, templatesError: null,
  });
  expect(loading.container.textContent).toContain(tr("loadingPublishedEnvs"));
  expect(loading.container.textContent).not.toContain(tr("noPublishedEnvNote"));
  loading.cleanup();

  const empty = mountMachines({
    item: planningItem, templates: [], template: null, onRefresh: vi.fn(), onTemplate: vi.fn(),
    templatesLoading: false, templatesError: null,
  });
  expect(empty.container.textContent).toContain(tr("noPublishedEnvNote"));
  empty.cleanup();
});

test("已發布環境讀取失敗時顯示錯誤與重試鈕，不顯示「沒有已發布環境」", async () => {
  const onRetryTemplates = vi.fn();
  const { container, cleanup } = mountMachines({
    item: planningItem, templates: [], template: null, onRefresh: vi.fn(), onTemplate: vi.fn(),
    templatesLoading: false, templatesError: "讀取失敗", onRetryTemplates,
  });
  expect(container.textContent).toContain("讀取失敗");
  expect(container.textContent).not.toContain(tr("noPublishedEnvNote"));
  const retryButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(i18n.t("Error.retry", { ns: "common" })));
  expect(retryButton).toBeTruthy();
  act(() => { retryButton.click(); });
  expect(onRetryTemplates).toHaveBeenCalledTimes(1);
  cleanup();
});

const broadcastClassItem = {
  id: "c1",
  nodes: [{ id: "n1", name: "Web", resource_type: "qemu" }],
  students: [{ id: "s1", full_name: "Amy", email: "amy@example.com", machines: [{ vmid: 101, status: "running", machine_node_id: "n1" }] }],
};

function mockBroadcastServices(sessions) {
  vi.spyOn(TeachingClassesService, "resourceUsage").mockResolvedValue({ items: [{ vmid: 101, status: "running" }] });
  vi.spyOn(ClassroomService, "listClassBroadcastSources").mockResolvedValue([{ vmid: 900, name: "Teacher demo" }]);
  vi.spyOn(ClassroomService, "listSessions").mockResolvedValue(sessions);
}

const stopButton = (container) => [...container.querySelectorAll("button")].find((button) => button.textContent === tr("stopBroadcastBtn"));

test("停止廣播回 404 時視為已結束：清掉廣播狀態並回到來源選單", async () => {
  const live = { id: "b1", mode: "broadcast", class_id: "c1", vmid: 900 };
  mockBroadcastServices([live]);
  vi.spyOn(ClassroomService, "stopSession").mockRejectedValue({ status: 404, message: "Session not found" });
  const { container, cleanup } = mountStudentMachines(broadcastClassItem);
  await act(async () => { await flush(); });
  expect(stopButton(container)).toBeTruthy();

  await act(async () => {
    stopButton(container).click();
    await flush();
  });
  expect(stopButton(container)).toBeUndefined();
  expect(container.querySelector("select")).toBeTruthy();
  expect(toast.success).toHaveBeenCalledWith(tr("broadcastAlreadyEndedMsg"));
  expect(toast.error).not.toHaveBeenCalled();
  cleanup();
});

test("sessions 重抓後廣播已不在清單中時，清掉本地的廣播狀態", async () => {
  const live = { id: "b1", mode: "broadcast", class_id: "c1", vmid: 900 };
  let firstFetch = true;
  vi.spyOn(TeachingClassesService, "resourceUsage").mockResolvedValue({ items: [{ vmid: 101, status: "running" }] });
  vi.spyOn(ClassroomService, "listClassBroadcastSources").mockResolvedValue([{ vmid: 900, name: "Teacher demo" }]);
  vi.spyOn(ClassroomService, "listSessions").mockImplementation(async () => {
    if (firstFetch) {
      firstFetch = false;
      return [live];
    }
    return [];
  });
  const client = createQueryClient({ queries: { retry: false, refetchInterval: false, refetchOnWindowFocus: false } });
  const { container, cleanup } = mountStudentMachines(broadcastClassItem, client);
  await act(async () => { await flush(); });
  expect(stopButton(container)).toBeTruthy();

  await act(async () => {
    await client.invalidateQueries({ queryKey: classroomKeys.sessions });
    await flush();
  });
  expect(stopButton(container)).toBeUndefined();
  expect(container.querySelector("select")).toBeTruthy();
  cleanup();
});

async function startBroadcastFromSelect(container) {
  const select = container.querySelector("select");
  expect(select).toBeTruthy();
  await act(async () => {
    select.value = "900";
    select.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();
  });
}

function mockBroadcastStart(live, listSessionsImplementation) {
  vi.spyOn(TeachingClassesService, "resourceUsage").mockResolvedValue({ items: [{ vmid: 101, status: "running" }] });
  vi.spyOn(ClassroomService, "listClassBroadcastSources").mockResolvedValue([{ vmid: 900, name: "Teacher demo" }]);
  vi.spyOn(ClassroomService, "listSessions").mockImplementation(listSessionsImplementation);
  vi.spyOn(ClassroomService, "createSession").mockResolvedValue(live);
}

const broadcastClient = () => createQueryClient({ queries: { retry: false, refetchInterval: false, refetchOnWindowFocus: false } });

test("開始廣播後重抓 sessions 失敗時仍保留「結束直播」按鈕", async () => {
  const live = { id: "b1", mode: "broadcast", class_id: "c1", vmid: 900 };
  let fetchCount = 0;
  mockBroadcastStart(live, async () => {
    fetchCount += 1;
    if (fetchCount === 1) return [];
    throw { status: 503, message: "Service Unavailable" };
  });
  const { container, cleanup } = mountStudentMachines(broadcastClassItem, broadcastClient());
  await act(async () => { await flush(); });
  expect(stopButton(container)).toBeUndefined();

  await startBroadcastFromSelect(container);

  expect(fetchCount).toBeGreaterThanOrEqual(2);
  expect(stopButton(container)).toBeTruthy();
  cleanup();
});

test("開始廣播後重抓 sessions 成功且清單含這則廣播時保留「結束直播」按鈕", async () => {
  const live = { id: "b1", mode: "broadcast", class_id: "c1", vmid: 900 };
  let fetchCount = 0;
  mockBroadcastStart(live, async () => {
    fetchCount += 1;
    return fetchCount === 1 ? [] : [live];
  });
  const { container, cleanup } = mountStudentMachines(broadcastClassItem, broadcastClient());
  await act(async () => { await flush(); });
  expect(stopButton(container)).toBeUndefined();

  await startBroadcastFromSelect(container);

  expect(fetchCount).toBeGreaterThanOrEqual(2);
  expect(stopButton(container)).toBeTruthy();
  cleanup();
});

test("開始廣播後重抓 sessions 成功但清單已沒有這則廣播時，清掉本地的廣播狀態", async () => {
  const live = { id: "b1", mode: "broadcast", class_id: "c1", vmid: 900 };
  let fetchCount = 0;
  mockBroadcastStart(live, async () => {
    fetchCount += 1;
    return [];
  });
  const { container, cleanup } = mountStudentMachines(broadcastClassItem, broadcastClient());
  await act(async () => { await flush(); });
  expect(stopButton(container)).toBeUndefined();

  await startBroadcastFromSelect(container);

  expect(fetchCount).toBeGreaterThanOrEqual(2);
  expect(stopButton(container)).toBeUndefined();
  expect(container.querySelector("select")).toBeTruthy();
  cleanup();
});

function serverClass(status) {
  return {
    id: "c1", name: "Linux 班級", term: "115-1", location: "", status, timezone: "Asia/Taipei",
    start_date: "2026-09-01", end_date: "2027-01-31", boot_lead_minutes: 10, shutdown_grace_minutes: 30,
    machine_nodes: [], students: [{ id: "s1", email: "s1@example.edu", full_name: "Amy", machines: [] }],
    schedule_slots: [], late_join: { limit: 5, used: 0 },
    weeks: [{ id: "w1", week_number: 1, session_date: "2026-09-07", title: "Linux 權限", status: "draft", files: [] }],
    provision_jobs: [], ready_machines: 0, total_machines: 0,
  };
}

test("重試失敗項目只找回既有機器、其餘仍在建立時，提示不是已重新送審", async () => {
  vi.spyOn(TeachingClassesService, "get").mockResolvedValue(serverClass("partial_failed"));
  vi.spyOn(TeachingClassesService, "provisionStatus").mockResolvedValue(serverClass("partial_failed"));
  vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
  vi.spyOn(TeachingClassesService, "retryFailed").mockResolvedValue({ id: "c1", status: "provisioning" });
  const { container, cleanup } = await mountDefaultPage();

  const retryButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(tr("retryFailedBtn")));
  expect(retryButton).toBeTruthy();
  await act(async () => {
    retryButton.click();
    await flush();
  });
  expect(toast.info).toHaveBeenCalledWith(tr("retryProvisioningMsg"));
  expect(toast.info).not.toHaveBeenCalledWith(tr("retryPartialMsg"));
  cleanup();
});

test("重試逾時時重新讀取班級狀態並提示，不要只跳錯誤", async () => {
  vi.spyOn(TeachingClassesService, "get")
    .mockResolvedValueOnce(serverClass("partial_failed"))
    .mockResolvedValue(serverClass("active"));
  vi.spyOn(TeachingClassesService, "provisionStatus").mockResolvedValue(serverClass("partial_failed"));
  vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
  vi.spyOn(TeachingClassesService, "retryFailed").mockRejectedValue({ status: 408, timeout: true, message: "請求逾時" });
  const { container, cleanup } = await mountDefaultPage();

  const retryButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(tr("retryFailedBtn")));
  expect(retryButton).toBeTruthy();
  await act(async () => {
    retryButton.click();
    await flush();
  });
  expect(toast.info).toHaveBeenCalledWith(tr("retryTimeoutMsg"));
  expect(toast.error).not.toHaveBeenCalled();
  expect(TeachingClassesService.get).toHaveBeenCalledTimes(2);
  cleanup();
});

test("班級讀取回 502 時顯示錯誤與重試鈕，不說找不到班級", async () => {
  vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
  vi.spyOn(TeachingClassesService, "get")
    .mockRejectedValueOnce({ status: 502, message: "Bad Gateway" })
    .mockResolvedValue(serverClass("planning"));
  const { container, cleanup } = await mountDefaultPage();

  expect(container.textContent).toContain("Bad Gateway");
  expect(container.textContent).not.toContain(tr("classNotFoundText"));
  const retryButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(i18n.t("Error.retry", { ns: "common" })));
  expect(retryButton).toBeTruthy();

  await act(async () => {
    retryButton.click();
    await flush();
  });
  expect(container.textContent).toContain("Linux 班級");
  cleanup();
});

test("班級讀取回 404 時仍顯示找不到班級", async () => {
  vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
  vi.spyOn(TeachingClassesService, "get").mockRejectedValue({ status: 404, message: "Not found" });
  const { container, cleanup } = await mountDefaultPage();

  expect(container.textContent).toContain(tr("classNotFoundText"));
  const retryButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(i18n.t("Error.retry", { ns: "common" })));
  expect(retryButton).toBeUndefined();
  cleanup();
});

test("新增的語系 key 三個語系都有", () => {
  for (const key of ["loadingPublishedEnvs", "broadcastAlreadyEndedMsg", "retryProvisioningMsg", "retryTimeoutMsg"]) {
    const fullKey = `ClassWorkspacePage.${key}`;
    for (const lng of ["zh-TW", "en", "ja"]) {
      expect(i18n.getResource(lng, "teaching", fullKey), `${lng} 缺少 ${fullKey}`).toBeTypeOf("string");
    }
  }
});
