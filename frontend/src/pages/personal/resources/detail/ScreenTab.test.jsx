// @vitest-environment happy-dom
/**
 * 「畫面」分頁：執行中的 LXC 放終端機、VM 放控制台；機器不能用畫面時講清楚原因，不去連線。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import ScreenTab from "./ScreenTab";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";

const mocks = vi.hoisted(() => ({ get: vi.fn(), terminal: [], vnc: [] }));
vi.mock("../../../../services/resources", () => ({ ResourcesService: { get: mocks.get } }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));
/* 真的終端機與控制台一掛上去就會連線；這裡只看分頁有沒有選對、傳了什麼 */
vi.mock("../TerminalConsole", () => ({
  default: (props) => {
    mocks.terminal.push(props);
    return <p data-testid="terminal-console" />;
  },
}));
vi.mock("../VncConsole", () => ({
  default: (props) => {
    mocks.vnc.push(props);
    return <p data-testid="vnc-console" />;
  },
}));

let host, root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderTab(resource) {
  if (resource instanceof Error) mocks.get.mockRejectedValue(resource);
  else mocks.get.mockResolvedValue({ vmid: 105, name: "lab", ...resource });
  await act(async () => root.render(withQueryClient(<ScreenTab vmid={105} />, createTestQueryClient())));
  await flush();
}

const consoles = () => host.querySelectorAll('[data-testid="terminal-console"], [data-testid="vnc-console"]');

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.terminal.length = 0;
  mocks.vnc.length = 0;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

test("執行中的 LXC 放終端機：傳機器資料與外框，沒有關閉鈕", async () => {
  await renderTab({ type: "lxc", status: "running" });

  expect(host.querySelector('[data-testid="terminal-console"]')).not.toBeNull();
  expect(mocks.vnc).toHaveLength(0);
  const props = mocks.terminal.at(-1);
  expect(props.resource).toMatchObject({ vmid: 105, name: "lab" });
  /* 分頁沒有「關閉」這回事；全螢幕要放大的是包住標題列與終端的外框 */
  expect(props.onClose).toBeUndefined();
  expect(props.frameRef.current.contains(host.querySelector('[data-testid="terminal-console"]'))).toBe(true);
});

test("執行中的 VM 放控制台", async () => {
  await renderTab({ type: "qemu", status: "running" });

  expect(host.querySelector('[data-testid="vnc-console"]')).not.toBeNull();
  expect(mocks.terminal).toHaveLength(0);
  expect(mocks.vnc.at(-1).resource).toMatchObject({ vmid: 105, name: "lab" });
  expect(mocks.vnc.at(-1).onClose).toBeUndefined();
});

test.each([
  ["已關機", { type: "lxc", status: "stopped" }, "ScreenTab.notRunningTitle"],
  ["已暫停", { type: "qemu", status: "paused" }, "ScreenTab.notRunningTitle"],
  ["開機中", { type: "qemu", status: "starting" }, "ScreenTab.startingTitle"],
  ["使用時段已結束", { type: "lxc", status: "running", start_blocked_reason: "window_ended" }, "ScreenTab.windowEndedTitle"],
  ["使用時段還沒開始", { type: "lxc", status: "stopped", start_blocked_reason: "window_not_started" }, "ScreenTab.windowNotStartedTitle"],
])("%s：說明原因，不連線", async (_name, resource, titleKey) => {
  await renderTab(resource);

  expect(host.textContent).toContain(titleKey);
  expect(consoles()).toHaveLength(0);
});

test("機器資料載不到時顯示錯誤，不連線", async () => {
  await renderTab(new Error("boom"));

  expect(consoles()).toHaveLength(0);
  /* 是載入失敗的畫面，不是「機器沒有在執行」那幾種說明 */
  expect(host.textContent).not.toBe("");
  expect(host.textContent).not.toContain("ScreenTab.");
});
