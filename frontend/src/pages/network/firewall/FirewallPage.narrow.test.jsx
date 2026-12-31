// @vitest-environment happy-dom
/*
 * 防火牆頁在窄畫布（手機）上的版面：小地圖預設不顯示、手動打開後排在圖例那一疊裡，
 * 使用者切換過就不被畫布寬度蓋回去；操作提示收成一行、點一下展開；
 * 篩選列排在工具列下方時跟著工具列實際高度（工具列放不下會折成兩三行）。
 * 判斷依畫布寬度，不看視窗寬度。
 */
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import FirewallPage from "./FirewallPage";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  getTopology: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("@xyflow/react", () => {
  const useFlowState = (initial) => {
    const [value, setValue] = useState(initial);
    return [value, setValue, () => {}];
  };
  return {
    ReactFlow: ({ children }) => <div data-testid="flow">{children}</div>,
    useNodesState: useFlowState,
    useEdgesState: useFlowState,
    Background: () => null,
    BackgroundVariant: { Dots: "dots" },
    Controls: () => null,
    MiniMap: ({ className }) => <div data-testid="minimap" className={className} />,
    Panel: ({ children, className }) => <div data-testid="panel" className={className}>{children}</div>,
  };
});
vi.mock("@xyflow/react/dist/style.css", () => ({}));
vi.mock("../../../services/firewall", () => ({
  getTopology: mocks.getTopology,
  deleteConnection: vi.fn(),
  saveLayout: vi.fn(async () => ({})),
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "user-a" } }) }));
vi.mock("../../../contexts/ThemeContext", () => ({ useTheme: () => ({ theme: "light" }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../../components/EmptyState/EmptyState", () => ({ default: () => null }));
vi.mock("../../../components/RulesPanel/RulesPanel", () => ({ default: () => null }));
vi.mock("../../../components/ConnectionDialog/ConnectionDialog", () => ({ default: () => null }));
vi.mock("./ConnectionDetailPanel", () => ({ default: () => null }));
vi.mock("./nodes/GatewayNode", () => ({ default: () => null }));
vi.mock("./nodes/VMNode", () => ({ default: () => null }));
vi.mock("./nodes/GroupNode", () => ({ default: () => null }));
vi.mock("./edges/ConnectionEdge", () => ({ default: () => null }));

const vmNode = (vmid) => ({
  vmid, name: `vm-${vmid}`, node_type: "vm", position_x: 0, position_y: vmid, ip_address: `10.0.0.${vmid}`,
});

let host;
let root;
/* happy-dom 沒有版面：畫布（.flowWrap）的寬度與工具列（.toolbarStack）的高度由測試指定 */
let canvasWidth;
let toolbarHeight;
let observers;
const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
const originalRect = HTMLElement.prototype.getBoundingClientRect;

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.getTopology.mockResolvedValue({ nodes: [vmNode(101), vmNode(102)], edges: [] });
  canvasWidth = 0;
  toolbarHeight = 36;
  observers = [];
  vi.stubGlobal("ResizeObserver", class {
    constructor(callback) { this.callback = callback; observers.push(this); }
    observe() {}
    disconnect() { observers = observers.filter((observer) => observer !== this); }
  });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return String(this.className).includes("flowWrap") ? canvasWidth : 0; },
  });
  HTMLElement.prototype.getBoundingClientRect = function rect() {
    const cls = String(this.className);
    if (cls.includes("toolbarStack")) return { left: 15, top: 15, right: 255, bottom: 15 + toolbarHeight, width: 240, height: toolbarHeight };
    if (cls.includes("flowWrap")) return { left: 0, top: 0, right: canvasWidth, bottom: 580, width: canvasWidth, height: 580 };
    return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 };
  };
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
  HTMLElement.prototype.getBoundingClientRect = originalRect;
});

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderAt(width) {
  canvasWidth = width;
  await act(async () => root.render(withQueryClient(<FirewallPage />, createTestQueryClient())));
  await flush();
}

/* 畫布變寬變窄：通知 ResizeObserver（拖拉視窗、開關側欄或 AI 助手） */
async function resizeTo(width) {
  canvasWidth = width;
  await act(async () => observers.forEach((observer) => observer.callback([])));
}

const canvas = () => host.querySelector('[data-guide="firewall-map"]');
const miniMap = () => host.querySelector('[data-testid="minimap"]');
const miniMapButton = () => [...host.querySelectorAll('[data-guide="firewall-tools"] button')]
  .find((button) => button.textContent.includes("FirewallPage.miniMap"));
const hintToggle = () => canvas().querySelector("button[aria-expanded]");
const inStack = (el) => Boolean(el?.closest('[class*="bottomStack"]'));

test("桌機寬的畫布：小地圖預設顯示在角落，操作提示是整段文字", async () => {
  await renderAt(944);
  expect(miniMap()).not.toBeNull();
  expect(inStack(miniMap())).toBe(false);
  expect(canvas().dataset.minimap).toBe("corner");
  expect(miniMapButton().getAttribute("aria-pressed")).toBe("true");
  expect(hintToggle()).toBeNull();
  expect(canvas().textContent).toContain("FirewallPage.hint");
});

test("1440 寬開著 AI 助手的畫布（567px）仍算桌機版", async () => {
  await renderAt(567);
  expect(miniMap()).not.toBeNull();
  expect(canvas().dataset.minimap).toBe("corner");
  expect(hintToggle()).toBeNull();
});

test("窄畫布：小地圖預設不顯示；手動打開後排在圖例那一疊裡，不放角落", async () => {
  await renderAt(310);
  expect(miniMap()).toBeNull();
  expect(canvas().dataset.minimap).toBeUndefined();
  expect(miniMapButton().getAttribute("aria-pressed")).toBe("false");

  await act(async () => miniMapButton().click());
  expect(miniMap()).not.toBeNull();
  expect(inStack(miniMap())).toBe(true);
  expect(miniMap().className).toContain("miniMapInline");
  /* 小地圖不在角落，左下那一疊不用讓位 */
  expect(canvas().dataset.minimap).toBeUndefined();
  expect(miniMapButton().getAttribute("aria-pressed")).toBe("true");
});

test("沒按過開關時小地圖跟著畫布寬度；按過之後畫布變寬變窄都不蓋回去", async () => {
  await renderAt(944);
  await resizeTo(310);
  expect(miniMap()).toBeNull();
  await resizeTo(944);
  expect(miniMap()).not.toBeNull();

  /* 在寬畫布關掉 → 變窄再變寬都維持關 */
  await act(async () => miniMapButton().click());
  expect(miniMap()).toBeNull();
  await resizeTo(310);
  await resizeTo(944);
  expect(miniMap()).toBeNull();

  /* 在窄畫布打開 → 變寬後仍然開著（回到角落） */
  await resizeTo(310);
  await act(async () => miniMapButton().click());
  expect(inStack(miniMap())).toBe(true);
  await resizeTo(944);
  expect(miniMap()).not.toBeNull();
  expect(inStack(miniMap())).toBe(false);
});

test("窄畫布：操作提示收成一行的按鈕，點一下展開全文、再點收起", async () => {
  await renderAt(310);
  const toggle = hintToggle();
  expect(toggle.textContent).toContain("FirewallPage.hint");
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  expect(toggle.className).not.toContain("hintOpen");

  await act(async () => toggle.click());
  expect(hintToggle().getAttribute("aria-expanded")).toBe("true");
  expect(hintToggle().className).toContain("hintOpen");

  await act(async () => hintToggle().click());
  expect(hintToggle().getAttribute("aria-expanded")).toBe("false");
});

test("篩選列排在工具列下方時跟著工具列實際高度：工具列折成三行就往下讓三行", async () => {
  toolbarHeight = 100;
  await renderAt(310);
  expect(canvas().style.getPropertyValue("--firewall-toolbar-h")).toBe("100px");

  toolbarHeight = 36;
  await resizeTo(944);
  expect(canvas().style.getPropertyValue("--firewall-toolbar-h")).toBe("36px");
});
