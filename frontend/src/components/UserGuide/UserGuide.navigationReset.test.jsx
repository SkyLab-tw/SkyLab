// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import UserGuide from "./UserGuide";

const state = vi.hoisted(() => ({ user: null, updateUser: vi.fn(), markSeen: vi.fn() }));
const route = vi.hoisted(() => ({ pathname: "/dashboard" }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => state }));
vi.mock("../../services/account", () => ({ AccountService: { markUserGuideSeen: state.markSeen } }));
vi.mock("react-router-dom", () => ({
  useLocation: () => ({ pathname: route.pathname }),
  useSearchParams: () => [new URLSearchParams(""), () => {}],
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));

let root;
let host;
let back;

function mountRequestsPage() {
  document.body.innerHTML = '<h1>我的申請</h1><span data-user-guide-slot></span><div data-page-guide="header"></div>';
  const create = document.createElement("button");
  create.dataset.guide = "request-create";
  create.addEventListener("click", () => {
    if (document.querySelector('[data-guide="request-resource-settings"]')) return;
    const form = document.createElement("div");
    form.dataset.guide = "request-resource-settings";
    back = document.createElement("button");
    back.dataset.guide = "request-form-back";
    back.addEventListener("click", () => form.remove());
    form.append(back);
    document.body.append(form);
  });
  document.body.append(create);
  /* 換掉 innerHTML 會把 root 的 host 一起拆掉，掛回去才看得到導覽層 */
  if (host) document.body.append(host);
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  route.pathname = "/dashboard";
  state.user = { id: "u1", role: "student", seen_user_guides: [] };
  state.markSeen.mockReset().mockResolvedValue({ seen_user_guides: ["student-home"] });
  state.updateUser.mockReset();
  document.body.innerHTML = '<h1>Home</h1><span data-user-guide-slot></span><div data-guide="home-schedule"></div>';
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.useRealTimers();
  document.body.innerHTML = "";
});

const buttonByText = (text) => [...document.querySelectorAll("button")].find((button) => button.textContent === text);
const formOpen = () => Boolean(document.querySelector('[data-guide="request-resource-settings"]'));

async function advance(ms = 600) {
  await act(async () => vi.advanceTimersByTimeAsync(ms));
  await act(async () => vi.advanceTimersByTimeAsync(ms));
}

test("導覽開著換頁時，新頁不要被誤記成已看過", async () => {
  await act(async () => root.render(<UserGuide />));
  await advance();
  expect(state.markSeen).toHaveBeenCalledWith("student-home");

  route.pathname = "/my-requests";
  mountRequestsPage();
  await act(async () => root.render(<UserGuide />));

  expect(state.markSeen).not.toHaveBeenCalledWith("my-requests");
  expect(localStorage.getItem("skylab:user-guide:seen:u1:my-requests")).toBeNull();
});

test("換頁中斷的導覽不要留下進入旗標，使用者自己開的表單跳過時保留", async () => {
  route.pathname = "/my-requests";
  mountRequestsPage();
  await act(async () => root.render(<UserGuide />));
  await advance();
  expect(formOpen()).toBe(true);

  /* 按瀏覽器上一頁離開：元件不卸載，舊頁的表單隨頁面消失 */
  route.pathname = "/dashboard";
  document.body.innerHTML = '<h1>Home</h1><span data-user-guide-slot></span><div data-guide="home-schedule"></div>';
  document.body.append(host);
  await act(async () => root.render(<UserGuide />));

  route.pathname = "/my-requests";
  mountRequestsPage();
  await act(async () => root.render(<UserGuide />));
  document.querySelector('[data-guide="request-create"]').click();
  expect(formOpen()).toBe(true);

  await act(async () => document.querySelector("[data-user-guide-trigger]").click());
  await advance();
  expect(formOpen()).toBe(true);
  expect(document.querySelector('[role="dialog"]')).not.toBeNull();

  await act(async () => buttonByText("UserGuide.skipButton").click());
  expect(formOpen()).toBe(true);
});
