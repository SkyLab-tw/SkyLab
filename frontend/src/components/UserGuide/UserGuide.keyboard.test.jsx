// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import UserGuide from "./UserGuide";
import { executeGuideCommand } from "./guideCommands";

const state = vi.hoisted(() => ({ user: null, updateUser: vi.fn(), markSeen: vi.fn() }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => state }));
vi.mock("../../services/account", () => ({ AccountService: { markUserGuideSeen: state.markSeen } }));
vi.mock("react-router-dom", () => ({
  useLocation: () => ({ pathname: "/my-resources" }),
  useSearchParams: () => [new URLSearchParams(""), () => {}],
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));

let root;
let host;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  state.user = { id: "u1", role: "teacher", seen_user_guides: [] };
  state.markSeen.mockReset().mockResolvedValue({ seen_user_guides: ["my-resources"] });
  state.updateUser.mockReset();
  document.body.innerHTML = [
    "<h1>我的資源</h1><span data-user-guide-slot></span>",
    '<div data-guide="resource-quota"></div>',
    '<button data-guide="resource-request"></button>',
    '<div data-guide="resource-card"></div>',
  ].join("");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.useRealTimers();
  document.body.innerHTML = "";
});

async function advance() {
  await act(async () => vi.advanceTimersByTimeAsync(600));
  await act(async () => vi.advanceTimersByTimeAsync(600));
}

const dialog = () => document.querySelector('[role="dialog"]');

function pressKey(target, key, options = {}) {
  target.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true, ...options }));
}

test("導覽面板打開時焦點移進面板，按 Esc 關閉", async () => {
  await act(async () => root.render(<UserGuide />));
  await act(async () => document.querySelector("[data-user-guide-trigger]").click());
  await advance();
  expect(dialog()).not.toBeNull();
  expect(document.activeElement).toBe(dialog());

  await act(async () => pressKey(window, "Escape"));
  expect(dialog()).toBeNull();
});

test("Tab 在面板內循環，不跑到被遮住的頁面", async () => {
  await act(async () => root.render(<UserGuide />));
  await act(async () => document.querySelector("[data-user-guide-trigger]").click());
  await advance();
  const panel = dialog();
  /* happy-dom 沒有版面，getClientRects 一律為空；測試裡當成都看得到 */
  for (const el of panel.querySelectorAll("*")) el.getClientRects = () => [{}];
  const buttons = [...panel.querySelectorAll("button")];
  const last = buttons[buttons.length - 1];
  await act(async () => last.focus());
  expect(document.activeElement).toBe(last);

  await act(async () => pressKey(last, "Tab"));
  expect(document.activeElement).toBe(buttons[0]);
});

test("單步打光的面板按 Esc 關閉", async () => {
  await act(async () => root.render(<UserGuide />));
  await act(async () => { executeGuideCommand({ type: "spot", stepId: "1" }); });
  await advance();
  expect(dialog()).not.toBeNull();
  expect(document.activeElement).toBe(dialog());

  await act(async () => pressKey(window, "Escape"));
  expect(dialog()).toBeNull();
});
