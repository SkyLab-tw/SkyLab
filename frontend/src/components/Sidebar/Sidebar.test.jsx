// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import Sidebar from "./Sidebar";
import { setLanguage } from "../../i18n";
import { withQueryClient } from "../../queries/testing";
import { CoursesService } from "../../services/courses";

const logout = vi.fn();
const confirmLeave = vi.fn();
const auth = vi.hoisted(() => ({ user: null }));

vi.mock("../../contexts/AuthContext", () => ({
  useAuth: () => ({ user: auth.user, logout }),
}));
vi.mock("../../contexts/UnsavedChangesContext", () => ({ useUnsavedChanges: () => ({ confirmLeave }) }));
vi.mock("../../i18n", () => ({
  SUPPORTED_LANGUAGES: ["zh-TW", "en", "ja"],
  currentLanguage: (lang) => (["zh-TW", "en", "ja"].includes(lang) ? lang : "zh-TW"),
  setLanguage: vi.fn(),
}));
vi.mock("../Jobs/JobsButton", () => ({ default: () => null }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));

let host;
let root;
let listClasses;

function CurrentLocation() {
  return <output>{useLocation().pathname}</output>;
}

async function renderAt(path) {
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter key={path} initialEntries={[path]}><Sidebar collapsed={false} mobileOpen={false} /><CurrentLocation /></MemoryRouter>,
    ));
  });
  /* 老師有沒有修課是查回來的：等 TanStack Query 的通知（走 setTimeout(0)）再看畫面 */
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const buttons = (label) => host.querySelectorAll(`button[aria-label="Sidebar.${label}"]`);

beforeEach(async () => {
  vi.clearAllMocks();
  listClasses = vi.spyOn(CoursesService, "listClasses").mockResolvedValue([]);
  auth.user = { id: "u1", email: "a@example.com", full_name: "A", role: "student" };
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await renderAt("/dashboard");
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

async function clickLogout() {
  const userBtn = document.querySelector('button[aria-label="Sidebar.userMenuAriaLabel"]');
  await act(async () => { userBtn.click(); });
  const logoutBtn = [...document.querySelectorAll("button")].find((b) => b.textContent.includes("Sidebar.logOut"));
  await act(async () => { logoutBtn.click(); });
}

test("logout waits for the unsaved-changes confirmation and stays when declined", async () => {
  confirmLeave.mockResolvedValue(false);
  await clickLogout();
  expect(confirmLeave).toHaveBeenCalledTimes(1);
  expect(logout).not.toHaveBeenCalled();
});

test("logout proceeds once leaving is confirmed", async () => {
  confirmLeave.mockResolvedValue(true);
  await clickLogout();
  expect(logout).toHaveBeenCalledTimes(1);
});

/* 管理員只有一個首頁（/dashboard 管理首頁），管理員設定側欄裡不再另放首頁，改用唯一的返回入口 */
test.each(["/dashboard", "/admin"])("admin sees at most one home entry at %s", async (path) => {
  auth.user = { ...auth.user, role: "admin" };
  await renderAt(path);
  expect(buttons("topDashboard").length).toBe(path === "/dashboard" ? 1 : 0);
  expect(buttons("backToConsole").length).toBe(path === "/admin" ? 1 : 0);
});

test("管理員設定側欄的返回入口按下後回到 /dashboard", async () => {
  auth.user = { ...auth.user, role: "admin" };
  confirmLeave.mockResolvedValue(true);
  await renderAt("/admin");
  expect(buttons("backToConsole")).toHaveLength(1);
  await act(async () => buttons("backToConsole")[0].click());
  expect(host.querySelector("output").textContent).toBe("/dashboard");
});

test("管理者的課程入口可開啟學生課程頁", async () => {
  auth.user = { ...auth.user, role: "admin" };
  confirmLeave.mockResolvedValue(true);
  await renderAt("/dashboard");
  expect(buttons("topCourses")).toHaveLength(1);
  await act(async () => buttons("topCourses")[0].click());
  expect(host.querySelector("output").textContent).toBe("/courses");
});

test("學生的課程入口維持連到學生總覽", async () => {
  confirmLeave.mockResolvedValue(true);
  await renderAt("/dashboard");
  expect(buttons("topCourses")).toHaveLength(1);
  await act(async () => buttons("topCourses")[0].click());
  expect(host.querySelector("output").textContent).toBe("/courses");
});

test("老師使用班級管理入口", async () => {
  auth.user = { ...auth.user, role: "teacher" };
  await renderAt("/dashboard");
  expect(buttons("topCourses")).toHaveLength(0);
  expect(buttons("itemClassManagement")).toHaveLength(1);
});

/* 老師可以當別的老師班上的學生：有修課時才多一個課程入口，自己的班級管理照樣在 */
test("有修課的老師也看得到課程入口", async () => {
  auth.user = { ...auth.user, role: "teacher" };
  listClasses.mockResolvedValue([{ id: "c1", title: "Linux 研習" }]);
  confirmLeave.mockResolvedValue(true);
  await renderAt("/dashboard");
  expect(buttons("topCourses")).toHaveLength(1);
  expect(buttons("itemClassManagement")).toHaveLength(1);
  await act(async () => buttons("topCourses")[0].click());
  expect(host.querySelector("output").textContent).toBe("/courses");
});

test("學生與管理員本來就有課程入口，不必查有沒有修課", async () => {
  await renderAt("/dashboard");
  auth.user = { ...auth.user, role: "admin" };
  await renderAt("/dashboard");
  expect(listClasses).not.toHaveBeenCalled();
});

async function pressEscape() {
  await act(async () => {
    document.activeElement.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  });
  // 等 130ms 離場動畫跑完、選單卸載
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 160)); });
}

test("帳號選單用共用動作選單：頭顯示姓名，焦點落在第一項，Esc 關閉並把焦點還給觸發鈕", async () => {
  const userBtn = document.querySelector('button[aria-label="Sidebar.userMenuAriaLabel"]');
  await act(async () => { userBtn.click(); });

  const menu = document.querySelector('[role="menu"]');
  expect(menu).not.toBeNull();
  expect(userBtn.getAttribute("aria-controls")).toBe(menu.id);
  expect(menu.textContent).toContain("a@example.com");
  expect(document.activeElement.textContent).toContain("Sidebar.userSettings");

  await pressEscape();
  expect(document.querySelector('[role="menu"]')).toBeNull();
  expect(document.activeElement).toBe(userBtn);
});

test("語言選單用共用單選清單：目前的語言打勾，選了就切換並把焦點還給觸發鈕", async () => {
  const langBtn = document.querySelector('button[aria-label="語言 / Language"]');
  await act(async () => { langBtn.click(); });

  const options = [...document.querySelectorAll('[role="listbox"] [role="option"]')];
  expect(options.map((option) => option.firstElementChild.textContent)).toEqual(["繁體中文", "English", "日本語"]);
  expect(options[0].getAttribute("aria-selected")).toBe("true");
  expect(document.activeElement).toBe(options[0]);

  await act(async () => { options[1].click(); });
  expect(setLanguage).toHaveBeenCalledWith("en");
  expect(document.activeElement).toBe(langBtn);
  expect(langBtn.getAttribute("aria-expanded")).toBe("false");
});

/* 回報問題原本只在帳號設定「關於」分頁，使用者找不到：側欄底部每個角色、每一頁都有 */
test.each(["student", "teacher", "admin"])("%s 的側欄有回報問題入口，按了開對話框、不換頁", async (role) => {
  auth.user = { ...auth.user, role };
  await renderAt("/my-resources");
  expect(buttons("reportProblem")).toHaveLength(1);
  expect(document.querySelector('[role="dialog"]')).toBeNull();

  await act(async () => buttons("reportProblem")[0].click());

  const dialog = document.querySelector('[role="dialog"]');
  expect(dialog.textContent).toContain("FeedbackDialog.title");
  expect(dialog.querySelector("textarea")).not.toBeNull();
  /* 使用者留在出問題的那一頁，不必先確認離開 */
  expect(host.querySelector("output").textContent).toBe("/my-resources");
  expect(confirmLeave).not.toHaveBeenCalled();
});

/* 每個人刪的東西都先進資源回收桶，所以每個角色都有入口；固定在側欄底部，不收在「資源」分類裡 */
test.each(["student", "teacher", "admin"])("%s 的側欄底部有資源回收桶入口", async (role) => {
  auth.user = { ...auth.user, role };
  confirmLeave.mockResolvedValue(true);
  await renderAt("/my-resources");
  expect(buttons("itemRecycleBin")).toHaveLength(1);
  const entry = buttons("itemRecycleBin")[0];
  /* 跟回報問題同一區，而且不在可捲動的導覽分類裡 */
  expect(entry.parentElement).toBe(buttons("reportProblem")[0].parentElement);
  expect(entry.closest("nav")).toBeNull();
  await act(async () => entry.click());
  expect(host.querySelector("output").textContent).toBe("/recycle-bin");
});

test("在資源回收桶頁時入口標成目前頁", async () => {
  await renderAt("/recycle-bin");
  expect(buttons("itemRecycleBin")[0].className).toContain("active");
});

/* 管理員設定的核心側欄只換掉上半部的導覽，底部的入口照舊 */
test("管理員在管理員設定頁也找得到資源回收桶", async () => {
  auth.user = { ...auth.user, role: "admin" };
  await renderAt("/governance");
  expect(buttons("itemRecycleBin")).toHaveLength(1);
});

test("管理員設定的核心側欄也留著回報問題入口", async () => {
  auth.user = { ...auth.user, role: "admin" };
  await renderAt("/admin");
  expect(buttons("reportProblem")).toHaveLength(1);
});

test("手機：按回報問題先收起側欄抽屜再開對話框", async () => {
  const onClose = vi.fn();
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed={false} mobileOpen onClose={onClose} /></MemoryRouter>,
    ));
  });

  await act(async () => buttons("reportProblem")[0].click());

  expect(onClose).toHaveBeenCalledTimes(1);
  expect(document.querySelector('[role="dialog"]')).not.toBeNull();
});

test("側欄收合時回報問題只剩圖示，名稱放在提示", async () => {
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed mobileOpen={false} /></MemoryRouter>,
    ));
  });

  const [button] = buttons("reportProblem");
  expect(button.getAttribute("title")).toBe("Sidebar.reportProblem");
  expect(button.textContent).not.toContain("Sidebar.reportProblem");
});

const groupHeader = (label) => host.querySelector(`button[aria-label="Sidebar.${label}"]`);
const groupItems = (header) => header.parentElement.children[1];

test("建立班級的設定頁亮在班級管理，教學分類展開", async () => {
  auth.user = { ...auth.user, role: "teacher" };
  await renderAt("/class-setup");
  expect(buttons("itemClassManagement")[0].className).toContain("active");
  expect(groupHeader("groupTeaching").getAttribute("aria-expanded")).toBe("true");
});

test("站內換頁到分類內時分類自動展開，看得到反白項目", async () => {
  confirmLeave.mockResolvedValue(true);
  expect(groupHeader("groupResource").getAttribute("aria-expanded")).toBe("false");
  await act(async () => buttons("itemMyResources")[0].click());
  expect(host.querySelector("output").textContent).toBe("/my-resources");
  expect(groupHeader("groupResource").getAttribute("aria-expanded")).toBe("true");
  expect(groupItems(groupHeader("groupResource")).hasAttribute("inert")).toBe(false);
});

test("收合的分類內容 inert，展開的分類不 inert", async () => {
  expect(groupItems(groupHeader("groupResource")).hasAttribute("inert")).toBe(true);
  /* 學生的教學分類預設展開 */
  expect(groupItems(groupHeader("groupTeaching")).hasAttribute("inert")).toBe(false);
});

test("側欄收成圖示時所有分類內容都 inert", async () => {
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed mobileOpen={false} /></MemoryRouter>,
    ));
  });
  expect(groupItems(groupHeader("groupTeaching")).hasAttribute("inert")).toBe(true);
});

test("品牌列是按鈕：桌機寬度可切換收合，窄版不動作", async () => {
  const originalWidth = window.innerWidth;
  const onToggle = vi.fn();
  Object.defineProperty(window, "innerWidth", { configurable: true, value: 1280 });
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed={false} mobileOpen={false} onToggle={onToggle} /></MemoryRouter>,
    ));
  });
  const collapseBtn = host.querySelector('button[aria-label="Sidebar.collapseSidebar"]');
  expect(collapseBtn).not.toBeNull();
  expect(collapseBtn.getAttribute("aria-expanded")).toBe("true");
  await act(async () => collapseBtn.click());
  expect(onToggle).toHaveBeenCalledTimes(1);

  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed mobileOpen={false} onToggle={onToggle} /></MemoryRouter>,
    ));
  });
  const expandBtn = host.querySelector('button[aria-label="Sidebar.expandSidebar"]');
  expect(expandBtn.getAttribute("aria-expanded")).toBe("false");
  await act(async () => expandBtn.click());
  expect(onToggle).toHaveBeenCalledTimes(2);

  Object.defineProperty(window, "innerWidth", { configurable: true, value: 800 });
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed={false} mobileOpen={false} onToggle={onToggle} /></MemoryRouter>,
    ));
  });
  await act(async () => host.querySelector('button[aria-label="Sidebar.collapseSidebar"]').click());
  expect(onToggle).toHaveBeenCalledTimes(2);
  Object.defineProperty(window, "innerWidth", { configurable: true, value: originalWidth });
});

test("側欄收合時語言鈕的提示走語系 key", async () => {
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed mobileOpen={false} /></MemoryRouter>,
    ));
  });
  const langBtn = host.querySelector('button[aria-label="語言 / Language"]');
  expect(langBtn.getAttribute("title")).toBe("Sidebar.language");
});

test("窄版抽屜關著時 inert，打開時移焦進抽屜並可用 Esc 關閉", async () => {
  const originalMatchMedia = window.matchMedia;
  window.matchMedia = (query) => ({ matches: true, media: query, addEventListener() {}, removeEventListener() {} });
  act(() => root.unmount());
  host.remove();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  const onClose = vi.fn();
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed={false} mobileOpen={false} onClose={onClose} /></MemoryRouter>,
    ));
  });
  const aside = host.querySelector("aside");
  expect(aside.hasAttribute("inert")).toBe(true);

  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed={false} mobileOpen onClose={onClose} /></MemoryRouter>,
    ));
  });
  expect(aside.hasAttribute("inert")).toBe(false);
  expect(document.activeElement).toBe(aside);

  await act(async () => {
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  });
  expect(onClose).toHaveBeenCalledTimes(1);
  window.matchMedia = originalMatchMedia;
});

async function renderOpenDrawer() {
  const originalMatchMedia = window.matchMedia;
  window.matchMedia = (query) => ({ matches: true, media: query, addEventListener() {}, removeEventListener() {} });
  act(() => root.unmount());
  host.remove();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  const onClose = vi.fn();
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/dashboard"]}><Sidebar collapsed={false} mobileOpen onClose={onClose} /></MemoryRouter>,
    ));
  });
  return { onClose, restoreMatchMedia: () => { window.matchMedia = originalMatchMedia; } };
}

async function pressDrawerEscape() {
  await act(async () => {
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
  });
}

test("窄版抽屜：document 上已有監聽先 preventDefault 時，Esc 不關抽屜", async () => {
  const { onClose, restoreMatchMedia } = await renderOpenDrawer();
  const preventer = (event) => event.preventDefault();
  document.addEventListener("keydown", preventer);
  await pressDrawerEscape();
  document.removeEventListener("keydown", preventer);
  restoreMatchMedia();
  expect(onClose).not.toHaveBeenCalled();
});

test("窄版抽屜：畫面上有 aria-modal 的對話框時，Esc 不關抽屜", async () => {
  const { onClose, restoreMatchMedia } = await renderOpenDrawer();
  const modal = document.createElement("div");
  modal.setAttribute("aria-modal", "true");
  document.body.append(modal);
  await pressDrawerEscape();
  modal.remove();
  restoreMatchMedia();
  expect(onClose).not.toHaveBeenCalled();
});

test("窄版抽屜：沒有其他彈出層接手時，Esc 仍關閉抽屜", async () => {
  const { onClose, restoreMatchMedia } = await renderOpenDrawer();
  await pressDrawerEscape();
  restoreMatchMedia();
  expect(onClose).toHaveBeenCalledTimes(1);
});
