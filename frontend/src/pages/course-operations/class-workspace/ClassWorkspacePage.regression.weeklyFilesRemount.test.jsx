// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 每週教材上傳或刪除後切到別的分頁再切回來（每週內容卸載再掛載），接著按儲存：
 * 以前寫入的結果只留在元件裡、沒寫進班級快取，切回來拿到的是寫入前的教材清單，
 * 儲存送出的清單漏掉剛上傳的檔案，後端就把它移進資源回收桶；反過來，剛刪掉的檔案又出現，
 * 儲存一律 404。假後端照 replace_weeks 的規則做：清單以外的檔案移進回收桶、不認得的檔案 id 回 404。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { toast } from "sonner";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import ClassWorkspacePage from "./ClassWorkspacePage";
import { createQueryClient } from "../../../queries/queryClient";
import { withQueryClient } from "../../../queries/testing";
import { teachingClassKeys } from "../../../queries/teachingClasses";
import { CourseEnvironmentsService } from "../../../services/courseEnvironments";
import { RecycleBinService } from "../../../services/recycleBin";
import { TeachingClassesService } from "../../../services/teachingClasses";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: "teacher" } }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));

/* 正式環境的每一輪通知都走 setTimeout(0) */
async function settle() {
  await act(async () => {
    for (let tick = 0; tick < 6; tick += 1) {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    }
  });
}

/* 放行之前不回應的請求：拿來模擬傳到一半的上傳 */
function gate() {
  let open;
  const opened = new Promise((resolve) => { open = resolve; });
  return { opened, open };
}

let server;
/* 上傳前要先等的閘門，依檔名；fake server 收到檔案（存進資料庫）是在放行之後 */
let uploadGates;
let client;
let host;
let root;

function classResponse() {
  return structuredClone({
    id: "c1", name: "Linux", term: "115-1", location: "", status: "active", timezone: "Asia/Taipei",
    start_date: "2026-09-01", end_date: "2027-01-31", boot_lead_minutes: 10, shutdown_grace_minutes: 30,
    machine_nodes: [], students: [], schedule_slots: [], late_join: { limit: 5, used: 0 },
    weeks: server.weeks,
  });
}

const serverFiles = (weekId) => server.weeks.find((week) => week.id === weekId).files.map((file) => file.filename);

beforeEach(() => {
  server = {
    trashed: [],
    weeks: [1, 2].map((number) => ({
      id: `w${number}`, week_number: number, session_date: `2026-09-0${number + 6}`, title: `主題 ${number}`,
      target_node_key: null, status: "draft",
      files: [{ id: `old-${number}`, filename: `old-${number}.pdf`, target_path: null }],
    })),
  };
  uploadGates = {};

  vi.spyOn(TeachingClassesService, "get").mockImplementation(async () => classResponse());
  vi.spyOn(TeachingClassesService, "uploadWeekFile").mockImplementation(async (_classId, weekId, file) => {
    await uploadGates[file.name]?.opened;
    server.weeks.find((week) => week.id === weekId).files.push({ id: `id-${file.name}`, filename: file.name, target_path: null });
    return classResponse();
  });
  vi.spyOn(TeachingClassesService, "deleteWeekFile").mockImplementation(async (_classId, weekId, fileId) => {
    const week = server.weeks.find((row) => row.id === weekId);
    const file = week.files.find((row) => row.id === fileId);
    if (!file) throw new Error("taskFileNotFound");
    week.files = week.files.filter((row) => row !== file);
    server.trashed.push({ weekId, file });
    return classResponse();
  });
  vi.spyOn(TeachingClassesService, "replaceWeeks").mockImplementation(async (_classId, body) => {
    const known = new Set(server.weeks.flatMap((week) => week.files.map((file) => file.id)));
    if (body.some((week) => week.files.some((file) => !known.has(file.id)))) throw new Error("taskFileNotFound");
    for (const row of body) {
      const week = server.weeks.find((candidate) => candidate.id === row.id);
      const kept = new Set(row.files.map((file) => file.id));
      week.title = row.title;
      week.status = row.status;
      for (const file of week.files) if (!kept.has(file.id)) server.trashed.push({ weekId: week.id, file });
      week.files = week.files.filter((file) => kept.has(file.id));
    }
    return classResponse();
  });
  vi.spyOn(RecycleBinService, "restore").mockImplementation(async (_kind, id) => {
    const entry = server.trashed.find((row) => row.file.id === id);
    server.trashed = server.trashed.filter((row) => row !== entry);
    server.weeks.find((week) => week.id === entry.weekId).files.push(entry.file);
    return {};
  });
  vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
});

afterEach(async () => {
  Object.values(uploadGates).forEach((item) => item.open());
  await settle();
  act(() => root.unmount());
  host.remove();
  client.clear();
  vi.restoreAllMocks();
  Object.values(toast).forEach((fn) => fn.mockClear());
});

async function mount() {
  /* 與正式環境相同的快取設定（staleTime 5 秒、快取保留），只關掉切回視窗的重抓 */
  client = createQueryClient({ queries: { refetchOnWindowFocus: false } });
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  act(() => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/class-management/c1/weekly"]}>
        <Routes><Route path="/class-management/:classId/:section" element={<ClassWorkspacePage />} /></Routes>
      </MemoryRouter>,
      client,
    ));
  });
  await settle();
}

const weekRow = (index) => host.querySelectorAll('[data-guide="class-weekly-row"]')[index];
const titleInput = (index) => weekRow(index).querySelector('input:not([type="file"])');
const fileInput = (index) => weekRow(index).querySelector('input[type="file"]');
const shownFiles = (index) => [...weekRow(index).querySelectorAll("b")].map((node) => node.textContent);
const saveButton = () => host.querySelector('[data-guide="class-weekly-save"] button');

/* 分頁順序見 classWorkflowTabs：總覽、學生、機器、每週內容、… */
async function openTab(index) {
  act(() => host.querySelectorAll('[data-guide-tab="class-section"]')[index].click());
  await settle();
}

async function leaveAndReturn() {
  await openTab(1);
  expect(host.querySelector('[data-guide="class-weekly-list"]')).toBeNull();
  await openTab(3);
  expect(host.querySelector('[data-guide="class-weekly-list"]')).toBeTruthy();
}

async function chooseFiles(index, ...names) {
  const input = fileInput(index);
  Object.defineProperty(input, "files", { configurable: true, value: names.map((name) => new File([name], name)) });
  act(() => { input.dispatchEvent(new Event("change", { bubbles: true })); });
  await settle();
}

async function typeTitle(index, value) {
  const input = titleInput(index);
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await settle();
}

async function removeFile(index, fileIndex) {
  act(() => weekRow(index).querySelectorAll('[data-guide="class-weekly-files"] button')[fileIndex].click());
  await settle();
}

async function save() {
  act(() => saveButton().click());
  await settle();
}

test("上傳後切走再切回來：檔案還在清單上，改主題再儲存不會把它移進回收桶", async () => {
  await mount();
  await chooseFiles(0, "A.pdf");
  await leaveAndReturn();

  expect(shownFiles(0)).toEqual(["old-1.pdf", "A.pdf"]);
  await typeTitle(0, "新主題");
  await save();

  expect(server.trashed).toEqual([]);
  expect(serverFiles("w1")).toEqual(["old-1.pdf", "A.pdf"]);
  expect(server.weeks[0].title).toBe("新主題");
  expect(toast.error).not.toHaveBeenCalled();
  /* 靠的是寫回快取，不是切分頁時重抓 */
  expect(TeachingClassesService.get).toHaveBeenCalledTimes(1);
});

test("刪除後切走再切回來：檔案不會再出現，儲存也不會 404", async () => {
  await mount();
  await removeFile(0, 0);
  await leaveAndReturn();

  expect(shownFiles(0)).toEqual([]);
  await typeTitle(1, "第二週");
  await save();

  expect(toast.error).not.toHaveBeenCalled();
  expect(server.weeks[1].title).toBe("第二週");
  expect(server.trashed.map((row) => row.file.id)).toEqual(["old-1"]);
});

test("還沒儲存的主題不會因為上傳或刪除教材而消失", async () => {
  await mount();
  await typeTitle(0, "打到一半");
  await chooseFiles(1, "A.pdf");
  await removeFile(1, 0);

  expect(titleInput(0).value).toBe("打到一半");
  expect(shownFiles(1)).toEqual(["A.pdf"]);
  await save();
  expect(server.weeks[0].title).toBe("打到一半");
  expect(serverFiles("w2")).toEqual(["A.pdf"]);
});

test("檔案傳到一半切走再切回來：傳完之前不能儲存，傳完就出現在清單上", async () => {
  await mount();
  uploadGates["B.pdf"] = gate();
  await chooseFiles(0, "A.pdf", "B.pdf");
  await leaveAndReturn();

  /* A 已經存到伺服器；B 還在路上，這時送出的清單不會有它 */
  expect(shownFiles(0)).toEqual(["old-1.pdf", "A.pdf"]);
  expect(fileInput(0).disabled).toBe(true);
  expect(saveButton().disabled).toBe(true);

  uploadGates["B.pdf"].open();
  await settle();
  expect(shownFiles(0)).toEqual(["old-1.pdf", "A.pdf", "B.pdf"]);
  expect(saveButton().disabled).toBe(false);
  await save();
  expect(server.trashed).toEqual([]);
  expect(serverFiles("w1")).toEqual(["old-1.pdf", "A.pdf", "B.pdf"]);
});

test("兩週同時上傳：依序送出，全部傳完才能儲存，兩邊的檔案都留著", async () => {
  await mount();
  uploadGates["A.pdf"] = gate();
  uploadGates["B.pdf"] = gate();
  await chooseFiles(0, "A.pdf");
  await chooseFiles(1, "B.pdf");
  expect(TeachingClassesService.uploadWeekFile).toHaveBeenCalledTimes(1);

  uploadGates["A.pdf"].open();
  await settle();
  expect(TeachingClassesService.uploadWeekFile).toHaveBeenCalledTimes(2);
  expect(saveButton().disabled).toBe(true);

  uploadGates["B.pdf"].open();
  await settle();
  await leaveAndReturn();
  await save();
  expect(server.trashed).toEqual([]);
  expect(serverFiles("w1")).toEqual(["old-1.pdf", "A.pdf"]);
  expect(serverFiles("w2")).toEqual(["old-2.pdf", "B.pdf"]);
});

test("儲存還沒回來就上傳：等儲存做完才送，儲存的回應不會把新檔案從清單蓋掉", async () => {
  await mount();
  const saving = gate();
  const replaceWeeks = TeachingClassesService.replaceWeeks.getMockImplementation();
  TeachingClassesService.replaceWeeks.mockImplementationOnce(async (...args) => {
    const response = await replaceWeeks(...args);
    await saving.opened;
    return response;
  });
  await save();
  await chooseFiles(0, "A.pdf");
  expect(TeachingClassesService.uploadWeekFile).not.toHaveBeenCalled();

  saving.open();
  await settle();
  expect(shownFiles(0)).toEqual(["old-1.pdf", "A.pdf"]);
  await leaveAndReturn();
  await save();
  expect(server.trashed).toEqual([]);
  expect(serverFiles("w1")).toEqual(["old-1.pdf", "A.pdf"]);
});

test("上傳失敗不會卡住後面的寫入", async () => {
  await mount();
  TeachingClassesService.uploadWeekFile.mockRejectedValueOnce(new Error("檔案太大"));
  await chooseFiles(0, "A.pdf");
  expect(toast.error).toHaveBeenCalledWith("檔案太大");
  expect(saveButton().disabled).toBe(false);

  await chooseFiles(0, "B.pdf");
  await save();
  expect(serverFiles("w1")).toEqual(["old-1.pdf", "B.pdf"]);
});

test("刪除後按提示上的「復原」：檔案回到這一週，儲存不會再把它移進回收桶", async () => {
  await mount();
  await removeFile(0, 0);
  expect(shownFiles(0)).toEqual([]);

  const [, options] = toast.success.mock.calls.find(([, value]) => value?.action);
  act(() => options.action.onClick());
  await settle();
  expect(shownFiles(0)).toEqual(["old-1.pdf"]);

  await save();
  expect(server.trashed).toEqual([]);
  expect(serverFiles("w1")).toEqual(["old-1.pdf"]);
});

test("上傳前送出、上傳後才回來的班級重抓，不會把新檔案從快取蓋掉", async () => {
  await mount();
  const slowGet = gate();
  const before = classResponse();
  TeachingClassesService.get.mockImplementationOnce(async () => {
    await slowGet.opened;
    return before;
  });
  act(() => { void client.invalidateQueries({ queryKey: teachingClassKeys.detail("c1") }); });
  await chooseFiles(0, "A.pdf");
  slowGet.open();
  await settle();
  await leaveAndReturn();

  expect(shownFiles(0)).toEqual(["old-1.pdf", "A.pdf"]);
});
