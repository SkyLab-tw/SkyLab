// @vitest-environment happy-dom
import { Suspense, act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { AuthSessionStatus } from "./services/authSession";

const auth = vi.hoisted(() => ({ value: null }));

vi.mock("./contexts/AuthContext", () => ({ useAuth: () => auth.value }));
vi.mock("./pages/setup/useSetupStatus", () => ({
  useSetupStatus: () => ({ status: { completed: true }, loading: false, setupRequired: false }),
}));
vi.mock("./layout/DashboardLayout", async () => {
  const { Outlet } = await import("react-router-dom");
  return { default: () => <Suspense fallback={null}><Outlet /></Suspense> };
});
vi.mock("./pages/personal/courses/StudentCoursesPage", () => ({ default: () => <p data-testid="courses-page">courses</p> }));
vi.mock("./pages/personal/dashboard/teacher/TeacherDashboardPage", () => ({ default: () => <p data-testid="teacher-home">home</p> }));

import App from "./App";

function CurrentPath() {
  return <output data-testid="path">{useLocation().pathname}</output>;
}

let host;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

async function openAs(role, path) {
  auth.value = {
    user: { id: "u1", email: "a@example.com", role, onboarding_completed: true },
    loading: false,
    authStatus: AuthSessionStatus.AUTHENTICATED,
    authError: null,
    retrySession: () => {},
    loginPreflightPending: false,
  };
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={[path]}>
        <App />
        <CurrentPath />
      </MemoryRouter>,
    );
  });
  /* 頁面是 lazy 載入：等動態 import 回來 */
  await act(async () => {
    for (let i = 0; i < 3; i += 1) await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

/* 課程頁看的是有沒有修課，不是帳號角色：老師可以當別的老師班上的學生，所以路由不再
   依角色把老師導回首頁。沒修課的人後端一律回 404，頁面自己顯示空清單。 */
test("老師開 /courses 會留在課程頁，不會被導回首頁", async () => {
  await openAs("teacher", "/courses");
  expect(host.querySelector('[data-testid="path"]').textContent).toBe("/courses");
  expect(host.querySelector('[data-testid="courses-page"]')).not.toBeNull();
});

test("學生開 /courses 照樣是課程頁", async () => {
  await openAs("student", "/courses");
  expect(host.querySelector('[data-testid="path"]').textContent).toBe("/courses");
  expect(host.querySelector('[data-testid="courses-page"]')).not.toBeNull();
});
