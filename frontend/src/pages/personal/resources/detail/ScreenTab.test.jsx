// @vitest-environment happy-dom
/**
 * 「畫面」分頁：執行中的 LXC 放終端機、VM 放控制台；機器不能用畫面時講清楚原因，不去連線。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import ScreenTab from "./ScreenTab";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";
import { resourceDetailKeys } from "../../../../queries/resourceDetail";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  ensure: vi.fn(),
  toast: { error: vi.fn(), info: vi.fn() },
  terminal: [],
  vnc: [],
}));
vi.mock("../../../../services/resources", () => ({ ResourcesService: { get: mocks.get } }));
vi.mock("../../../../services/machineLaunch", () => ({ ensureMachineRunning: mocks.ensure }));
vi.mock("../../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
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

let host, root, queryClient;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderTab(resource) {
  if (resource instanceof Error) mocks.get.mockRejectedValue(resource);
  else mocks.get.mockResolvedValue({ vmid: 105, name: "lab", ...resource });
  queryClient = createTestQueryClient();
  await act(async () => root.render(withQueryClient(<ScreenTab vmid={105} />, queryClient)));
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
  ["已到期", { type: "qemu", status: "stopped", start_blocked_reason: "expired" }, "ScreenTab.expiredTitle"],
  ["班級未開課", { type: "lxc", status: "stopped", start_blocked_reason: "class_inactive" }, "ScreenTab.classInactiveTitle"],
])("%s：說明原因，不連線", async (_name, resource, titleKey) => {
  await renderTab(resource);

  expect(host.textContent).toContain(titleKey);
  expect(consoles()).toHaveLength(0);
});

test.each([
  ["expired", "已到期"],
  ["class_inactive", "班級未開課"],
])("關機但 %s：不放開機按鈕", async (reason) => {
  await renderTab({ type: "qemu", status: "stopped", start_blocked_reason: reason });
  expect(powerOnButton()).toBeUndefined();
  expect(consoles()).toHaveLength(0);
});

test("機器資料載不到時顯示錯誤，不連線", async () => {
  await renderTab(new Error("boom"));

  expect(consoles()).toHaveLength(0);
  /* 顯示的是錯誤畫面（Error.title），不是停在載入中（LoadingState 的 role="status"） */
  expect(host.textContent).toContain("Error.title");
  expect(host.querySelector('[role="status"]')).toBeNull();
});

test("機器不存在（404）時顯示找不到，不連線", async () => {
  await renderTab(Object.assign(new Error("not found"), { status: 404 }));

  expect(consoles()).toHaveLength(0);
  expect(host.textContent).toContain("Error.notFoundTitle");
  expect(host.querySelector('[role="status"]')).toBeNull();
});

/* ── 機器關著：在這裡開機（同我的資源「啟動並進入」的流程），開好畫面自己出現 ── */

const powerOnButton = () => [...host.querySelectorAll("button")].find((b) => b.textContent.includes("ScreenTab.powerOn"));

test("關機中、有開機權限：放「開機」，按了等開機完成後換成畫面", async () => {
  let finish;
  mocks.ensure.mockImplementation(async (_vmid, { onStarting }) => {
    onStarting({ vmid: 105, name: "lab", type: "lxc", status: "stopped" });
    return new Promise((resolve) => { finish = resolve; });
  });
  await renderTab({ type: "lxc", status: "stopped" });

  /* 有下一步就不寫「去清單開機」那句說明 */
  expect(host.textContent).not.toContain("ScreenTab.notRunningDesc");
  await act(async () => powerOnButton().click());
  await flush();

  expect(mocks.ensure).toHaveBeenCalledWith(105, expect.objectContaining({ signal: expect.any(AbortSignal) }));
  expect(host.textContent).toContain("ScreenTab.startingTitle");
  expect(consoles()).toHaveLength(0);

  await act(async () => finish({ vmid: 105, name: "lab", type: "lxc", status: "running" }));
  await flush();
  expect(host.querySelector('[data-testid="terminal-console"]')).not.toBeNull();
});

test("沒有開機權限（例如被共享的人）：不放按鈕，只說明", async () => {
  await renderTab({ type: "lxc", status: "stopped", can_control: false });

  expect(powerOnButton()).toBeUndefined();
  expect(host.textContent).toContain("ScreenTab.notRunningDesc");
});

test("暫停中不是在這裡開機：不放按鈕", async () => {
  await renderTab({ type: "qemu", status: "paused" });

  expect(powerOnButton()).toBeUndefined();
});

test("開機失敗跳錯誤提示，按鈕回到可按", async () => {
  mocks.ensure.mockRejectedValue(new Error("no quota"));
  await renderTab({ type: "lxc", status: "stopped" });

  await act(async () => powerOnButton().click());
  await flush();

  expect(mocks.toast.error).toHaveBeenCalledWith("no quota");
  expect(powerOnButton().disabled).toBe(false);
});

test("等不到執行中、狀態回到未執行時跳提示，按鈕回到可按", async () => {
  mocks.ensure.mockResolvedValue({ vmid: 105, name: "lab", type: "lxc", status: "stopped" });
  await renderTab({ type: "lxc", status: "stopped" });

  await act(async () => powerOnButton().click());
  await flush();

  expect(mocks.toast.info).toHaveBeenCalledWith("ScreenTab.launchStillStarting");
  expect(powerOnButton().disabled).toBe(false);
  expect(consoles()).toHaveLength(0);
});

test("等不到執行中但狀態仍是開機中時不跳提示，維持「機器正在開機」", async () => {
  mocks.ensure.mockResolvedValue({ vmid: 105, name: "lab", type: "lxc", status: "starting" });
  await renderTab({ type: "lxc", status: "stopped" });

  await act(async () => powerOnButton().click());
  await flush();

  expect(mocks.toast.info).not.toHaveBeenCalled();
  expect(host.textContent).toContain("ScreenTab.startingTitle");
  expect(consoles()).toHaveLength(0);
});

test("開機完成後，在途的舊輪詢晚到也不能把主控台拆掉", async () => {
  mocks.ensure.mockImplementation(async (_vmid, { onStarting }) => {
    onStarting({ vmid: 105, name: "lab", type: "lxc", status: "stopped" });
    return { vmid: 105, name: "lab", type: "lxc", status: "running" };
  });
  await renderTab({ type: "lxc", status: "stopped" });

  /* 開機前就送出的那次輪詢還在路上，伺服器讀到的還是未執行 */
  let finishStalePoll;
  mocks.get.mockReturnValueOnce(new Promise((resolve) => { finishStalePoll = resolve; }));
  act(() => { queryClient.refetchQueries({ queryKey: resourceDetailKeys.detail(105) }); });
  await flush();

  await act(async () => powerOnButton().click());
  await flush();
  expect(host.querySelector('[data-testid="terminal-console"]')).not.toBeNull();

  /* 舊輪詢這時才回來（內容是未執行） */
  await act(async () => finishStalePoll({ vmid: 105, name: "lab", type: "lxc", status: "stopped" }));
  await flush();
  expect(host.querySelector('[data-testid="terminal-console"]')).not.toBeNull();
});
