// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import UserGuide from "./UserGuide";

const state = vi.hoisted(() => ({ user: null, updateUser: vi.fn(), markSeen: vi.fn() }));
const nav = vi.hoisted(() => ({ search: "", setSearchParams: vi.fn() }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => state }));
vi.mock("../../services/account", () => ({ AccountService: { markUserGuideSeen: state.markSeen } }));
vi.mock("react-router-dom", () => ({
  useLocation: () => ({ pathname: "/my-resources/105" }),
  useSearchParams: () => [new URLSearchParams(nav.search), nav.setSearchParams],
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));

let root;
let host;

function renderTabContent(tab) {
  const content = document.querySelector("[data-testid='tab-content']");
  if (!content) return;
  const settings = tab === "advanced"
    ? [
      "resource-setting-lifecycle",
      "resource-setting-firewall",
      "resource-setting-boot",
      "resource-setting-credentials",
      "resource-setting-sharing",
    ].map((name) => `<div data-guide="${name}"></div>`).join("")
    : "";
  content.innerHTML = `<div data-guide="resource-detail-${tab}"></div>${settings}`;
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  nav.search = "";
  state.user = { id: "u1", role: "teacher", seen_user_guides: [] };
  state.markSeen.mockReset().mockResolvedValue({ seen_user_guides: [] });
  state.updateUser.mockReset();
  nav.setSearchParams.mockImplementation((updater) => {
    const next = typeof updater === "function" ? updater(new URLSearchParams(nav.search)) : new URLSearchParams(updater);
    nav.search = next.toString();
    renderTabContent(next.get("tab") ?? "overview");
  });
  document.body.innerHTML = [
    "<h1>資源詳情</h1><span data-user-guide-slot></span>",
    '<div data-guide="resource-detail-tabs"></div>',
    /* 只有總覽按鈕在畫面上，其餘分頁都被收進「更多」，按鈕不在 DOM */
    '<button type="button" data-guide-tab="resource-overview"></button>',
    '<div data-testid="tab-content"></div>',
  ].join("");
  renderTabContent("overview");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.useRealTimers();
  document.body.innerHTML = "";
});

const buttonByText = (text) => [...document.querySelectorAll("button")].find((button) => button.textContent.includes(text));
const dialog = () => document.querySelector('[role="dialog"]');

async function advance() {
  await act(async () => vi.advanceTimersByTimeAsync(600));
  await act(async () => vi.advanceTimersByTimeAsync(600));
}

async function nextStep() {
  await act(async () => buttonByText("UserGuide.nextButton").click());
  await advance();
}

test("分頁鈕被收進更多時，導覽用網址切到進階設定並繼續後續步驟", async () => {
  await act(async () => root.render(<UserGuide />));
  await act(async () => document.querySelector("[data-user-guide-trigger]").click());
  await advance();
  expect(dialog()).not.toBeNull();
  expect(dialog().textContent).toContain("UserGuide.resourceDetail.step1.title");

  /* tabs → overview → screen → monitoring → specifications → auditLogs → advanced */
  for (let i = 0; i < 6; i += 1) await nextStep();
  expect(new URLSearchParams(nav.search).get("tab")).toBe("advanced");
  expect(dialog()).not.toBeNull();
  expect(dialog().textContent).toContain("UserGuide.resourceDetail.step7.title");

  await nextStep();
  expect(dialog()).not.toBeNull();
  expect(dialog().textContent).toContain("UserGuide.resourceDetail.step8.title");
});
