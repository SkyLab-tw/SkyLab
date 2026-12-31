// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import GatewayInstallTab from "./GatewayInstallTab";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { gatewayKeys, INSTALL_POLL_INTERVAL } from "../../../queries/gateway";

const mocks = vi.hoisted(() => ({
  getInstallStatus: vi.fn(),
  startInstall: vi.fn(),
  syncRules: vi.fn(),
  confirm: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/gateway", () => ({
  GatewayService: { getInstallStatus: mocks.getInstallStatus, startInstall: mocks.startInstall },
}));
vi.mock("../../../services/reverseProxy", () => ({
  ReverseProxyService: { syncRules: mocks.syncRules },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../utils/formatDate", () => ({
  formatDateTime: (value) => (value ? `formatted:${value}` : "—"),
}));

let root;
let host;

/* 輪詢間隔走真的 refetchInterval：用假計時器推進時間；TanStack Query 以 macrotask 批次通知，flush 推 0 毫秒 */
async function advance(ms) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

function flush() {
  return advance(0);
}

function deferred() {
  let resolve;
  const promise = new Promise((res) => { resolve = res; });
  return { promise, resolve };
}

const status = (state) => ({
  state,
  root_access: true,
  components: { nginx: true, wireguard: true, ufw: true },
  defaults: {
    ingress_interface: "eth0",
    vm_interface: "eth1",
    snat_address: "10.10.0.2",
    listen_port: 51821,
    forward_port_start: 30000,
    forward_port_end: 39999,
    monitoring_allow_from: [],
  },
  interfaces: [],
  log: "",
  exit_code: state === "failed" ? 1 : null,
  started_at: null,
  finished_at: null,
});

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

function listenPortInput() {
  const label = [...host.querySelectorAll("label")].find((el) =>
    el.textContent.includes("GatewayPage.installListenPort"),
  );
  return label?.querySelector("input");
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.syncRules.mockResolvedValue({ message: "synced" });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.useRealTimers();
});

describe("GatewayInstallTab", () => {
  test("a Refresh result that lands after Start install is ignored; sync runs once when it really finishes", async () => {
    const staleRefresh = deferred();
    mocks.getInstallStatus
      .mockResolvedValueOnce(status("succeeded"))
      .mockReturnValueOnce(staleRefresh.promise)
      .mockResolvedValueOnce(status("running"))
      .mockResolvedValueOnce(status("succeeded"));
    mocks.startInstall.mockResolvedValue(status("running"));
    mocks.confirm.mockResolvedValue(true);

    await act(async () => { root.render(withQueryClient(<GatewayInstallTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();
    expect(host.textContent).toContain("GatewayPage.installState_succeeded");

    // 已經裝好、不在安裝中：不輪詢
    await advance(INSTALL_POLL_INTERVAL);
    expect(mocks.getInstallStatus).toHaveBeenCalledTimes(1);

    // 手動重新整理還在路上時按下重新安裝
    await act(async () => { buttonByText("GatewayPage.installRefresh").click(); });
    await act(async () => { buttonByText("GatewayPage.installReinstall").click(); });
    await flush();
    expect(mocks.startInstall).toHaveBeenCalledTimes(1);
    expect(host.textContent).toContain("GatewayPage.installState_running");

    // 安裝前的舊狀態（succeeded）晚回來：不能誤報成功、不能同步規則、不能停止輪詢
    await act(async () => { staleRefresh.resolve(status("succeeded")); });
    await flush();
    expect(mocks.toast.success).not.toHaveBeenCalledWith("GatewayPage.toastInstallSucceeded");
    expect(mocks.syncRules).not.toHaveBeenCalled();
    expect(host.textContent).toContain("GatewayPage.installState_running");

    // 安裝中每 3 秒問一次
    await advance(INSTALL_POLL_INTERVAL);
    expect(mocks.getInstallStatus).toHaveBeenCalledTimes(3);
    expect(mocks.syncRules).not.toHaveBeenCalled();

    // 真的裝完：提示一次成功並同步規則一次
    await advance(INSTALL_POLL_INTERVAL);
    expect(mocks.getInstallStatus).toHaveBeenCalledTimes(4);
    expect(mocks.toast.success).toHaveBeenCalledWith("GatewayPage.toastInstallSucceeded");
    expect(mocks.syncRules).toHaveBeenCalledTimes(1);

    // 裝完就不再輪詢
    await advance(INSTALL_POLL_INTERVAL * 2);
    expect(mocks.getInstallStatus).toHaveBeenCalledTimes(4);
    expect(mocks.syncRules).toHaveBeenCalledTimes(1);
  });

  test("a background poll failure keeps the last status on screen", async () => {
    mocks.getInstallStatus
      .mockResolvedValueOnce(status("running"))
      .mockRejectedValueOnce(new Error("ssh timeout"));

    await act(async () => { root.render(withQueryClient(<GatewayInstallTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();
    await advance(INSTALL_POLL_INTERVAL);

    expect(mocks.getInstallStatus).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("GatewayPage.installState_running");
    expect(host.textContent).not.toContain("GatewayPage.installConnectErrorTitle");
  });

  test("a first-load failure shows the error with a retry button", async () => {
    mocks.getInstallStatus
      .mockRejectedValueOnce(new Error("ssh refused"))
      .mockResolvedValueOnce(status("idle"));

    await act(async () => { root.render(withQueryClient(<GatewayInstallTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();
    expect(host.textContent).toContain("ssh refused");

    await act(async () => { buttonByText("GatewayPage.installRetry").click(); });
    await flush();
    expect(host.textContent).toContain("GatewayPage.installState_idle");
  });

  test("started and finished times go through the locale-aware formatter", async () => {
    mocks.getInstallStatus.mockResolvedValueOnce({
      ...status("succeeded"),
      started_at: "2026-12-23T15:05:00.000Z",
      finished_at: "2026-12-23T15:07:00.000Z",
    });

    await act(async () => { root.render(withQueryClient(<GatewayInstallTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();

    expect(host.textContent).toContain("formatted:2026-12-23T15:05:00.000Z");
    expect(host.textContent).toContain("formatted:2026-12-23T15:07:00.000Z");
  });

  test("a manual refresh failure with a status on screen shows a toast and keeps the status", async () => {
    mocks.getInstallStatus
      .mockResolvedValueOnce(status("succeeded"))
      .mockRejectedValueOnce(new Error("ssh timeout"));

    await act(async () => { root.render(withQueryClient(<GatewayInstallTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();
    expect(host.textContent).toContain("GatewayPage.installState_succeeded");

    await act(async () => { buttonByText("GatewayPage.installRefresh").click(); });
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledWith("ssh timeout");
    expect(host.textContent).toContain("GatewayPage.installState_succeeded");
  });

  test("a first-seen succeeded state reminds to sync rules until a manual sync succeeds", async () => {
    mocks.getInstallStatus.mockResolvedValueOnce(status("succeeded"));

    await act(async () => { root.render(withQueryClient(<GatewayInstallTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();

    expect(mocks.syncRules).not.toHaveBeenCalled();
    expect(host.textContent).toContain("GatewayPage.installSyncReminder");

    await act(async () => { buttonByText("GatewayPage.installSyncRules").click(); });
    await flush();

    expect(mocks.syncRules).toHaveBeenCalledTimes(1);
    expect(host.textContent).not.toContain("GatewayPage.installSyncReminder");
  });

  test("a stale cached status whose first fetch after mount fails is not used to fill the form", async () => {
    const client = createTestQueryClient();
    client.setQueryData(gatewayKeys.installStatus, status("succeeded"));
    mocks.getInstallStatus.mockRejectedValueOnce(new Error("ssh timeout"));

    await act(async () => { root.render(withQueryClient(<GatewayInstallTab gatewayReady onGoToConnection={() => {}} />, client)); });
    await flush();

    expect(host.textContent).toContain("GatewayPage.installConnectErrorTitle");
    expect(host.textContent).toContain("ssh timeout");
    expect(host.textContent).not.toContain("GatewayPage.installOptionsTitle");
  });

  test("the form is filled from the fresh fetch after mount, not from a stale cached status", async () => {
    const client = createTestQueryClient();
    client.setQueryData(gatewayKeys.installStatus, status("succeeded"));
    mocks.getInstallStatus.mockResolvedValueOnce({
      ...status("idle"),
      defaults: {
        ...status("idle").defaults,
        ingress_interface: "ens18",
        vm_interface: "ens19",
        snat_address: "10.20.0.2",
      },
    });

    await act(async () => { root.render(withQueryClient(<GatewayInstallTab gatewayReady onGoToConnection={() => {}} />, client)); });
    await flush();

    expect(host.querySelectorAll("select")[0].value).toBe("ens18");
    expect(host.querySelectorAll("select")[1].value).toBe("ens19");
  });

  test("the listen port is read-only and sent as the backend default", async () => {
    mocks.getInstallStatus.mockResolvedValueOnce({
      ...status("idle"),
      defaults: { ...status("idle").defaults, listen_port: 51900 },
    });
    mocks.startInstall.mockResolvedValue(status("running"));
    mocks.confirm.mockResolvedValue(true);

    await act(async () => { root.render(withQueryClient(<GatewayInstallTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();

    const input = listenPortInput();
    expect(input).not.toBeNull();
    expect(input.readOnly).toBe(true);
    expect(input.value).toBe("51900");

    await act(async () => { buttonByText("GatewayPage.installReinstall").click(); });
    await flush();

    expect(mocks.startInstall).toHaveBeenCalledTimes(1);
    expect(mocks.startInstall).toHaveBeenCalledWith(expect.objectContaining({ listen_port: 51900 }));
  });
});
