// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import UserGuide from "./UserGuide";
import Tabs from "../Tabs/Tabs";

const state = vi.hoisted(() => ({ user: null, updateUser: vi.fn(), markSeen: vi.fn() }));
const route = vi.hoisted(() => ({ pathname: "/ai-api" }));
const navSearch = vi.hoisted(() => ({ current: "", set: () => {} }));
const changes = vi.hoisted(() => []);
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => state }));
vi.mock("../../services/account", () => ({ AccountService: { markUserGuideSeen: state.markSeen } }));
vi.mock("react-router-dom", () => ({
  useLocation: () => ({ pathname: route.pathname }),
  useSearchParams: () => [new URLSearchParams(navSearch.current), (updater, opts) => navSearch.set(updater, opts)],
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));

let root;
let host;
let availableWidth = 300;
const originalResizeObserver = globalThis.ResizeObserver;
const originalRect = HTMLElement.prototype.getBoundingClientRect;

const isRoot = (el) => el.firstElementChild?.getAttribute?.("role") === "tablist";
const rect = (width) => ({ width, height: 44, top: 0, left: 0, right: width, bottom: 44, x: 0, y: 0 });

function AiApiHarness({ initial, hasContent, strayLanguage = false }) {
  const [value, setValue] = useState(initial);
  const options = [
    { value: "keys", label: "金鑰", icon: "vpn_key", buttonProps: { "data-guide-tab": "keys", "data-guide-has-content": hasContent ? "true" : "false" } },
    { value: "chat", label: "Chat", icon: "forum", buttonProps: { "data-guide-tab": "chat" } },
    { value: "records", label: "申請紀錄", icon: "history", buttonProps: { "data-guide-tab": "records" } },
    { value: "usage", label: "用量", icon: "insights", buttonProps: { "data-guide-tab": "usage" } },
    { value: "models", label: "模型", icon: "model_training", buttonProps: { "data-guide-tab": "models" } },
  ];
  return (
    <>
      <span data-user-guide-slot />
      <h1>AI API</h1>
      {strayLanguage && <button type="button" aria-haspopup="listbox">語言</button>}
      <div data-guide="ai-tabs">
        <Tabs options={options} value={value} onChange={setValue} ariaLabel="AI API" />
      </div>
      <button type="button" data-guide="ai-add-key" />
      <div data-guide="ai-apply-name" />
      <div data-guide="ai-apply-purpose" />
      <div data-guide="ai-apply-duration" />
      <div data-guide="ai-submit" />
      <div data-guide="ai-keys-content" />
      <div data-guide="ai-key-actions" />
      <div data-guide="ai-records-content" />
      <div data-guide="ai-usage-panel" />
      <div data-guide="ai-route-usage" />
      <div data-guide="ai-usage-records" />
    </>
  );
}

const RESOURCE_TAB_KEYS = ["overview", "screen", "monitoring", "specifications", "auditLogs", "advanced"];

function ResourceHarness() {
  const [tab, setTab] = useState("overview");
  /* 測試用的 useSearchParams：直接把目前分頁寫進共用物件，UserGuide 下一次 render 就讀得到 */
  navSearch.current = tab === "overview" ? "" : `tab=${tab}`;
  navSearch.set = (updater) => {
    const currentParams = new URLSearchParams(tab === "overview" ? "" : `tab=${tab}`);
    const next = typeof updater === "function" ? updater(currentParams) : new URLSearchParams(updater);
    setTab(next.get("tab") ?? "overview");
  };
  const activeTab = RESOURCE_TAB_KEYS.includes(tab) ? tab : "overview";
  return (
    <>
      <span data-user-guide-slot />
      <h1>資源詳情</h1>
      <div data-guide="resource-detail-tabs">
        <Tabs
          options={RESOURCE_TAB_KEYS.map((key) => ({
            value: key,
            label: key,
            icon: "dns",
            buttonProps: { "data-guide-tab": `resource-${key}` },
          }))}
          value={activeTab}
          onChange={setTab}
          ariaLabel="資源詳情"
        />
      </div>
      <div data-guide={`resource-detail-${activeTab}`}>
        {activeTab === "advanced" && (
          <>
            <div data-guide="resource-setting-lifecycle" />
            <div data-guide="resource-setting-firewall" />
            <div data-guide="resource-setting-boot" />
            <div data-guide="resource-setting-credentials" />
            <div data-guide="resource-setting-sharing" />
          </>
        )}
      </div>
    </>
  );
}

function GatewayHarness({ initial }) {
  const [value, setValue] = useState(initial);
  const options = ["connection", "install", "certificate", "platform", "nginx", "wireguard"].map((key) => ({
    value: key,
    label: key,
    icon: "dns",
    buttonProps: { "data-guide-tab": `gateway-${key}` },
  }));
  return (
    <>
      <span data-user-guide-slot />
      <h1>閘道</h1>
      <div data-page-guide="header" />
      <Tabs
        options={options}
        value={value}
        onChange={(next) => { changes.push(next); setValue(next); }}
        ariaLabel="閘道"
      />
      {value === "connection" && (
        <>
          <div data-guide="gateway-ssh-form" />
          <div data-guide="gateway-ssh-key" />
        </>
      )}
    </>
  );
}

function ClassHarness() {
  const [value, setValue] = useState("overview");
  const options = ["overview", "students", "machines", "weekly", "progress", "ai"].map((key) => ({
    value: key,
    label: key,
    icon: "dashboard",
    buttonProps: { "data-guide-tab": "class-section" },
  }));
  return (
    <>
      <span data-user-guide-slot />
      <h1>班級</h1>
      <div data-page-guide="header" />
      <Tabs
        options={options}
        value={value}
        onChange={(next) => { changes.push(next); setValue(next); }}
        ariaLabel="班級"
      />
    </>
  );
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  route.pathname = "/ai-api";
  navSearch.current = "";
  navSearch.set = () => {};
  changes.length = 0;
  availableWidth = 300;
  state.user = { id: "u1", role: "teacher", seen_user_guides: [] };
  state.markSeen.mockReset().mockResolvedValue({ seen_user_guides: [] });
  state.updateUser.mockReset();
  globalThis.ResizeObserver = class MockResizeObserver {
    observe() {}
    disconnect() {}
  };
  HTMLElement.prototype.getBoundingClientRect = function getRect() {
    if (this.getAttribute("role") === "tab") return rect(100);
    if (this.getAttribute("aria-haspopup") === "listbox" || this.getAttribute("aria-hidden") === "true") return rect(80);
    return originalRect.call(this);
  };
  Object.defineProperty(HTMLElement.prototype, "scrollWidth", {
    configurable: true,
    get() {
      if (!isRoot(this)) return 0;
      const tabCount = this.firstElementChild.querySelectorAll('[role="tab"]').length;
      const hasMore = Boolean(this.querySelector('[aria-haspopup="listbox"]'));
      return tabCount * 100 + (hasMore ? 80 : 0);
    },
  });
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return isRoot(this) ? availableWidth : 0; },
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.useRealTimers();
  document.body.innerHTML = "";
  delete HTMLElement.prototype.scrollWidth;
  delete HTMLElement.prototype.clientWidth;
  HTMLElement.prototype.getBoundingClientRect = originalRect;
  globalThis.ResizeObserver = originalResizeObserver;
});

const dialog = () => document.querySelector('[role="dialog"]');
const buttonByText = (text) => [...document.querySelectorAll("button")].find((button) => button.textContent.includes(text));

async function advance(ms = 1200) {
  /* 分小段推進，讓 React 在每段之間提交分頁切換，走訪才看得到選中值真的變了 */
  for (let elapsed = 0; elapsed < ms; elapsed += 100) {
    await act(async () => vi.advanceTimersByTimeAsync(100));
  }
}

async function startGuide(element) {
  await act(async () => root.render(<>{element}<UserGuide /></>));
  await act(async () => document.querySelector("[data-user-guide-trigger]").click());
  await advance();
}

async function nextStep() {
  await act(async () => buttonByText("UserGuide.nextButton").click());
  await advance();
}

test("分頁只排得下兩個時，從用量步驟按上一步能切到 records", async () => {
  await startGuide(<AiApiHarness initial="usage" hasContent />);
  expect(dialog().textContent).toContain("UserGuide.aiApi.step2.title");
  for (let i = 0; i < 15 && !dialog()?.textContent.includes("UserGuide.aiApi.step13.title"); i += 1) {
    await nextStep();
  }
  expect(dialog().textContent).toContain("UserGuide.aiApi.step13.title");
  expect(document.querySelector('[data-guide-tab="usage"]')?.getAttribute("aria-selected")).toBe("true");

  await act(async () => buttonByText("UserGuide.backButton").click());
  await advance();
  expect(dialog().textContent).toContain("UserGuide.aiApi.step12.title");
  expect(document.querySelector('[data-guide-tab="records"]')?.getAttribute("aria-selected")).toBe("true");
});

test("從 models 分頁開始導覽，分頁只排得下一個時能切到 keys", async () => {
  availableWidth = 200;
  await startGuide(<AiApiHarness initial="models" hasContent />);
  expect(dialog().textContent).toContain("UserGuide.aiApi.step2.title");

  await nextStep();
  expect(dialog().textContent).toContain("UserGuide.aiApi.step3.title");
  expect(document.querySelector('[data-guide-tab="keys"]')?.getAttribute("aria-selected")).toBe("true");
});

test("分頁全部放得下、另有語言按鈕、keys 沒有內容時，不列出 step10", async () => {
  availableWidth = 1000;
  await startGuide(<AiApiHarness initial="keys" hasContent={false} strayLanguage />);
  expect(dialog().textContent).toContain("UserGuide.aiApi.step2.title");
  const seen = [];
  for (let i = 0; i < 15 && !dialog()?.textContent.includes("UserGuide.aiApi.step11.title"); i += 1) {
    seen.push(dialog().textContent);
    await nextStep();
  }
  expect(dialog().textContent).toContain("UserGuide.aiApi.step11.title");
  expect(seen.some((text) => text.includes("UserGuide.aiApi.step10.title"))).toBe(false);
});

test("沒有快照分頁的資源詳情頁，每一步都在一秒內出現", async () => {
  route.pathname = "/my-resources/105";
  await startGuide(<ResourceHarness />);
  expect(dialog().textContent).toContain("UserGuide.resourceDetail.step1.title");
  const expected = [
    "UserGuide.resourceDetail.step2.title",
    "UserGuide.resourceDetail.screen.title",
    "UserGuide.resourceDetail.step3.title",
    "UserGuide.resourceDetail.step4.title",
    /* 沒有快照分頁：不空等，直接跳到稽核日誌 */
    "UserGuide.resourceDetail.step6.title",
    "UserGuide.resourceDetail.step7.title",
    "UserGuide.resourceDetail.step8.title",
    "UserGuide.resourceDetail.step9.title",
    "UserGuide.resourceDetail.step10.title",
    "UserGuide.resourceDetail.step11.title",
    "UserGuide.resourceDetail.step13.title",
  ];
  for (const title of expected) {
    await act(async () => buttonByText("UserGuide.nextButton").click());
    await advance(1000);
    expect(dialog()).not.toBeNull();
    expect(dialog().textContent).toContain(title);
  }
});

test("閘道分頁只排得下三個時，導覽不切分頁，收進更多裡的分頁步驟仍都出現", async () => {
  availableWidth = 450;
  route.pathname = "/gateway";
  await startGuide(<GatewayHarness initial="nginx" />);
  expect(dialog().textContent).toContain("UserGuide.gateway.intro.title");

  const seen = [];
  for (let i = 0; i < 10 && dialog(); i += 1) {
    seen.push(dialog().textContent);
    const button = buttonByText("UserGuide.finishButton") ?? buttonByText("UserGuide.nextButton");
    await act(async () => button.click());
    await advance();
  }
  expect(dialog()).toBeNull();
  for (const key of ["install", "certificate", "platform", "nginx", "wireguard"]) {
    expect(seen.some((text) => text.includes(`UserGuide.gateway.${key}.title`)), key).toBe(true);
  }
  expect(changes).toEqual([]);
  expect(document.querySelector('[data-guide-tab="gateway-nginx"]')?.getAttribute("aria-selected")).toBe("true");
});

test("從 keys 往前走到 usage 時，分頁只排得下兩個也要逐格切到目標", async () => {
  availableWidth = 300;
  await startGuide(<AiApiHarness initial="keys" hasContent />);
  expect(dialog().textContent).toContain("UserGuide.aiApi.step2.title");
  for (let i = 0; i < 15 && !dialog()?.textContent.includes("UserGuide.aiApi.step13.title"); i += 1) {
    await nextStep();
  }
  expect(dialog().textContent).toContain("UserGuide.aiApi.step13.title");
  expect(document.querySelector('[data-guide-tab="usage"]')?.getAttribute("aria-selected")).toBe("true");
});

test("ai-judge 沒有分頁時，班級分頁列收合也不會被導覽切換", async () => {
  route.pathname = "/class-management/105/ai";
  await startGuide(<ClassHarness />);
  expect(dialog().textContent).toContain("UserGuide.aiJudge.header.title");
  await nextStep();
  expect(dialog().textContent).toContain("UserGuide.aiJudge.tabs.title");
  await act(async () => buttonByText("UserGuide.finishButton").click());
  await advance();
  expect(dialog()).toBeNull();
  expect(changes).toEqual([]);
});
