// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import UserGuide from "./UserGuide";

const state = vi.hoisted(() => ({ user: null, updateUser: vi.fn(), markSeen: vi.fn() }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => state }));
vi.mock("../../services/account", () => ({ AccountService: { markUserGuideSeen: state.markSeen } }));
vi.mock("react-router-dom", () => ({
  useLocation: () => ({ pathname: "/ai-api" }),
  useSearchParams: () => [new URLSearchParams(""), () => {}],
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));

let root;
let host;
let selectedIndex = 0;
const OPTIONS = ["overview", "keys", "records", "usage", "models"];

function renderFakeTabs() {
  const tablist = document.querySelector('[role="tablist"]');
  const visible = selectedIndex === 0 ? [0] : [0, selectedIndex];
  tablist.innerHTML = visible.map((index) => (
    `<button type="button" role="tab" data-guide-tab="${OPTIONS[index]}" data-tabs-value="${OPTIONS[index]}" aria-selected="${index === selectedIndex}"></button>`
  )).join("");
  const content = document.querySelector("[data-testid='tab-content']");
  content.innerHTML = selectedIndex === 1 ? '<button type="button" data-guide="ai-add-key"></button>' : "";
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  selectedIndex = 0;
  state.user = { id: "u1", role: "teacher", seen_user_guides: [] };
  state.markSeen.mockReset().mockResolvedValue({ seen_user_guides: [] });
  state.updateUser.mockReset();
  document.body.innerHTML = [
    "<h1>AI API</h1><span data-user-guide-slot></span>",
    '<div data-guide="ai-tabs"></div>',
    '<div id="tabs-root"><div role="tablist"></div><button type="button" aria-haspopup="listbox">更多</button></div>',
    '<div data-testid="tab-content"></div>',
  ].join("");
  renderFakeTabs();
  /* 模擬共用 Tabs：左右鍵切換，選中的分頁換到外面 */
  document.querySelector('[role="tablist"]').addEventListener("keydown", (event) => {
    if (event.key !== "ArrowRight") return;
    selectedIndex = (selectedIndex + 1) % OPTIONS.length;
    renderFakeTabs();
  });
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

test("分頁被收進更多時，導覽用鍵盤切到目標分頁並繼續步驟", async () => {
  await act(async () => root.render(<UserGuide />));
  await act(async () => document.querySelector("[data-user-guide-trigger]").click());
  await advance();
  expect(document.querySelector('[role="dialog"]').textContent).toContain("UserGuide.aiApi.step2.title");

  /* keys 分頁不在 DOM：導覽要切過去，不要把這步濾掉或空等逾時 */
  await act(async () => [...document.querySelectorAll("button")].find((button) => button.textContent.includes("UserGuide.nextButton")).click());
  await advance();
  expect(document.querySelector('[data-guide-tab="keys"]')?.getAttribute("aria-selected")).toBe("true");
  expect(document.querySelector('[role="dialog"]').textContent).toContain("UserGuide.aiApi.step3.title");
});
