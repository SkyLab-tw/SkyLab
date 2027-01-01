// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import UserGuide from "./UserGuide";
import { requestGuideOnArrival } from "./guideCommands";
import Tabs from "../Tabs/Tabs";

const state = vi.hoisted(() => ({ user: null, updateUser: vi.fn(), markSeen: vi.fn() }));
const route = vi.hoisted(() => ({ pathname: "/firewall" }));
const nav = vi.hoisted(() => ({ search: "", setSearchParams: vi.fn() }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => state }));
vi.mock("../../services/account", () => ({ AccountService: { markUserGuideSeen: state.markSeen } }));
vi.mock("react-router-dom", () => ({
  useLocation: () => ({ pathname: route.pathname }),
  useSearchParams: () => [new URLSearchParams(nav.search), nav.setSearchParams],
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));

let root;
let host;
const originalResizeObserver = globalThis.ResizeObserver;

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

function renderResourceTabContent(tab) {
  const content = document.querySelector("[data-testid='tab-content']");
  if (!content) return;
  /* LXC 沒有「開機選項」卡片 */
  const settings = tab === "advanced"
    ? ["resource-setting-lifecycle", "resource-setting-firewall", "resource-setting-credentials", "resource-setting-sharing"]
      .map((name) => `<div data-guide="${name}"></div>`).join("")
    : "";
  content.innerHTML = `<div data-guide="resource-detail-${tab}"></div>${settings}`;
}

function mountResourceDetailPage() {
  nav.search = "";
  nav.setSearchParams.mockImplementation((updater) => {
    const next = typeof updater === "function" ? updater(new URLSearchParams(nav.search)) : new URLSearchParams(updater);
    nav.search = next.toString();
    renderResourceTabContent(next.get("tab") ?? "overview");
  });
  document.body.innerHTML = [
    "<h1>資源詳情</h1><span data-user-guide-slot></span>",
    '<div data-guide="resource-detail-tabs"></div>',
    '<button type="button" data-guide-tab="resource-overview"></button>',
    '<div data-testid="tab-content"></div>',
  ].join("");
  if (host) document.body.append(host);
  renderResourceTabContent("overview");
}

function MonitoringHarness() {
  const [value, setValue] = useState("alerts");
  const options = [
    { value: "alerts", label: "活動警告", icon: "notifications_active", buttonProps: { "data-guide-tab": "monitoring-alerts" } },
    { value: "mining", label: "挖礦事件", icon: "currency_bitcoin", buttonProps: { "data-guide-tab": "monitoring-mining" } },
  ];
  return (
    <>
      <span data-user-guide-slot />
      <h1>資源監控</h1>
      <div data-page-guide="header" />
      <div data-guide="monitoring-grafana" />
      <div data-guide="monitoring-health" />
      <div data-guide="monitoring-overview" />
      <div data-guide="monitoring-panels" />
      <div data-guide="monitoring-nodes" />
      <div data-guide="monitoring-top" />
      <Tabs options={options} value={value} onChange={setValue} ariaLabel="監控" />
    </>
  );
}

function AiMonitoringHarness() {
  const [value, setValue] = useState("models");
  const options = [
    { value: "models", label: "模型", icon: "model_training", buttonProps: { "data-guide-tab": "ai-monitoring-models" } },
    { value: "proxy", label: "代理", icon: "swap_horiz", buttonProps: { "data-guide-tab": "ai-monitoring-proxy" } },
    { value: "template", label: "範本", icon: "smart_toy", buttonProps: { "data-guide-tab": "ai-monitoring-template" } },
    { value: "users", label: "使用者", icon: "groups", buttonProps: { "data-guide-tab": "ai-monitoring-users" } },
  ];
  return (
    <>
      <span data-user-guide-slot />
      <h1>AI 監控</h1>
      <div data-page-guide="header" />
      <div data-page-guide="actions" />
      <div data-guide="ai-monitoring-metrics" />
      <div data-guide="ai-monitoring-trend" />
      <div data-guide="ai-monitoring-detail" />
      <Tabs options={options} value={value} onChange={setValue} ariaLabel="AI 監控" />
    </>
  );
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
  nav.search = "";
  nav.setSearchParams.mockReset();
  globalThis.ResizeObserver = class MockResizeObserver {
    observe() {}
    disconnect() {}
  };
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.useRealTimers();
  document.body.innerHTML = "";
  globalThis.ResizeObserver = originalResizeObserver;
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

async function startWithHarness(element) {
  await act(async () => root.render(<>{element}<UserGuide /></>));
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

test("LXC 從登入憑證退回時，沒有開機選項就停在防火牆，不回到憑證", async () => {
  route.pathname = "/my-resources/105";
  mountResourceDetailPage();
  await startGuide();
  /* tabs → overview → screen → monitoring → specifications → auditLogs → advanced → lifecycle → firewall */
  for (let i = 0; i < 8; i += 1) await nextStep();
  expect(dialog().textContent).toContain("UserGuide.resourceDetail.step9.title");
  /* 往前遇到不存在的 boot 會等滿重試才跳到 credentials */
  await act(async () => buttonByText("UserGuide.nextButton").click());
  for (let i = 0; i < 5; i += 1) await act(async () => vi.advanceTimersByTimeAsync(1000));
  expect(dialog().textContent).toContain("UserGuide.resourceDetail.step11.title");

  await act(async () => buttonByText("UserGuide.backButton").click());
  /* 後退時沒有 activateSelector，目標早就載入：一秒內面板就要出現 */
  for (let elapsed = 0; elapsed < 1000; elapsed += 100) {
    await act(async () => vi.advanceTimersByTimeAsync(100));
  }
  expect(dialog()).not.toBeNull();
  expect(dialog().textContent).toContain("UserGuide.resourceDetail.step9.title");
});

test("監控導覽走到挖礦事件時，monitoring-mining 要被選中", async () => {
  route.pathname = "/monitoring";
  await startWithHarness(<MonitoringHarness />);
  /* intro → grafana → health → overview → alerts → mining */
  for (let i = 0; i < 5; i += 1) await nextStep();
  expect(dialog().textContent).toContain("UserGuide.monitoring.mining.title");
  expect(document.querySelector('[data-guide-tab="monitoring-mining"]')?.getAttribute("aria-selected")).toBe("true");
});

test("AI 監控導覽走到 proxy 與 template 時，對應分頁要被選中", async () => {
  route.pathname = "/ai-monitoring";
  await startWithHarness(<AiMonitoringHarness />);
  /* intro → actions → metrics → trend → models → proxy */
  for (let i = 0; i < 5; i += 1) await nextStep();
  expect(dialog().textContent).toContain("UserGuide.aiMonitoring.proxy.title");
  expect(document.querySelector('[data-guide-tab="ai-monitoring-proxy"]')?.getAttribute("aria-selected")).toBe("true");

  await nextStep();
  expect(dialog().textContent).toContain("UserGuide.aiMonitoring.template.title");
  expect(document.querySelector('[data-guide-tab="ai-monitoring-template"]')?.getAttribute("aria-selected")).toBe("true");
});

test("退回後跳過導覽，再換頁打光時仍等目標晚一點出現", async () => {
  route.pathname = "/my-resources";
  mountResourcesPage();
  await startGuide();
  await nextStep();
  await nextStep();
  await act(async () => buttonByText("UserGuide.backButton").click());
  await advance();
  expect(dialog().textContent).toContain("UserGuide.myResources.request.title");
  await act(async () => buttonByText("UserGuide.skipButton").click());

  requestGuideOnArrival("/firewall", { type: "spot", selector: '[data-guide="late"]', title: "T", text: "X" });
  route.pathname = "/firewall";
  await act(async () => root.render(<UserGuide />));
  await advance();
  expect(dialog()).toBeNull();

  const late = document.createElement("div");
  late.dataset.guide = "late";
  document.body.append(late);
  await advance();
  expect(dialog()).not.toBeNull();
  expect(dialog().textContent).toContain("UserGuide.spotDismissButton");
});
