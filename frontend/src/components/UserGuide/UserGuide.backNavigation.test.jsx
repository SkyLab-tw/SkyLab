// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import UserGuide from "./UserGuide";

const state = vi.hoisted(() => ({ user: null, updateUser: vi.fn(), markSeen: vi.fn() }));
const route = vi.hoisted(() => ({ pathname: "/firewall" }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => state }));
vi.mock("../../services/account", () => ({ AccountService: { markUserGuideSeen: state.markSeen } }));
vi.mock("react-router-dom", () => ({
  useLocation: () => ({ pathname: route.pathname }),
  useSearchParams: () => [new URLSearchParams(""), () => {}],
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));

let root;
let host;

function mountFirewallPage() {
  document.body.innerHTML = [
    "<h1>防火牆</h1><span data-user-guide-slot></span>",
    '<div data-guide="firewall-drag-start"></div>',
    '<div data-guide="firewall-map"></div>',
    '<div data-guide="firewall-drag-end"></div>',
    '<div data-guide="firewall-tools"></div>',
  ].join("");
  /* 換掉 innerHTML 會把 root 的 host 一起拆掉，掛回去才看得到導覽層 */
  if (host) document.body.append(host);
  const create = document.createElement("button");
  create.dataset.guide = "firewall-create";
  create.addEventListener("click", () => {
    if (document.querySelector('[data-guide="connection-dialog-endpoints"]')) return;
    const dialog = document.createElement("div");
    dialog.dataset.guide = "connection-dialog";
    const endpoints = document.createElement("div");
    endpoints.dataset.guide = "connection-dialog-endpoints";
    const actions = document.createElement("div");
    actions.dataset.guide = "connection-dialog-actions";
    const close = document.createElement("button");
    close.dataset.guide = "connection-dialog-close";
    close.addEventListener("click", () => dialog.remove());
    dialog.append(endpoints, actions, close);
    document.body.append(dialog);
  });
  document.body.append(create);
}

function mountResourcesPage() {
  document.body.innerHTML = [
    "<h1>我的資源</h1><span data-user-guide-slot></span>",
    '<div data-guide="resource-quota"></div>',
    '<button data-guide="resource-request"></button>',
    '<div data-guide="resource-card"></div>',
    '<button data-guide="resource-console"></button>',
  ].join("");
  /* 換掉 innerHTML 會把 root 的 host 一起拆掉，掛回去才看得到導覽層 */
  if (host) document.body.append(host);
  const more = document.createElement("button");
  more.dataset.guide = "resource-more-actions";
  more.setAttribute("aria-expanded", "false");
  more.addEventListener("click", () => {
    const open = more.getAttribute("aria-expanded") !== "true";
    more.setAttribute("aria-expanded", String(open));
    const existing = document.querySelector('[data-guide="resource-power-menu"]');
    if (open && !existing) {
      const menu = document.createElement("div");
      menu.dataset.guide = "resource-power-menu";
      const detail = document.createElement("button");
      detail.dataset.guide = "resource-open-detail";
      menu.append(detail);
      document.body.append(menu);
    } else if (!open) {
      existing?.remove();
    }
  });
  document.body.append(more);
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  route.pathname = "/firewall";
  state.user = { id: "u1", role: "teacher", seen_user_guides: [] };
  state.markSeen.mockReset().mockResolvedValue({ seen_user_guides: [] });
  state.updateUser.mockReset();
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
const buttonByText = (text) => [...document.querySelectorAll("button")].find((button) => button.textContent.includes(text));

async function nextStep() {
  await act(async () => buttonByText("UserGuide.nextButton").click());
  await advance();
}

async function startGuide() {
  await act(async () => root.render(<UserGuide />));
  await act(async () => document.querySelector("[data-user-guide-trigger]").click());
  await advance();
}

test("防火牆導覽從拓撲圖退回對話框步驟時重新打開對話框", async () => {
  mountFirewallPage();
  await startGuide();
  /* drag-start → map → drag-end → create → endpoints → actions → map（關對話框） */
  for (let i = 0; i < 6; i += 1) await nextStep();
  expect(dialog().textContent).toContain("UserGuide.firewall.map.title");
  expect(document.querySelector('[data-guide="connection-dialog-endpoints"]')).toBeNull();

  await act(async () => buttonByText("UserGuide.backButton").click());
  await advance();
  expect(dialog()).not.toBeNull();
  expect(dialog().textContent).toContain("UserGuide.firewall.dialogActions.title");
  expect(document.querySelector('[data-guide="connection-dialog-actions"]')).not.toBeNull();
});

test("從開詳情退回電源選單時，已展開的選單不要再被點一次關掉", async () => {
  route.pathname = "/my-resources";
  mountResourcesPage();
  await startGuide();
  /* quota → request → row → console → power → detail */
  for (let i = 0; i < 5; i += 1) await nextStep();
  expect(dialog().textContent).toContain("UserGuide.myResources.detail.title");
  expect(document.querySelector('[data-guide="resource-more-actions"]').getAttribute("aria-expanded")).toBe("true");

  await act(async () => buttonByText("UserGuide.backButton").click());
  await advance();
  expect(dialog()).not.toBeNull();
  expect(dialog().textContent).toContain("UserGuide.myResources.power.title");
  expect(document.querySelector('[data-guide="resource-more-actions"]').getAttribute("aria-expanded")).toBe("true");
  expect(document.querySelector('[data-guide="resource-power-menu"]')).not.toBeNull();
});
