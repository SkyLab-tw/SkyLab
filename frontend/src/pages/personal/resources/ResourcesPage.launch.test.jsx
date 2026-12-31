// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import ResourcesPage from "./ResourcesPage";
import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  get: vi.fn(),
  start: vi.fn(),
  listMySessions: vi.fn(),
  listRequests: vi.fn(),
  t: (key) => key,
}));

vi.mock("../../../services/resources", () => ({
  ResourcesService: { list: mocks.list, get: mocks.get, start: mocks.start },
}));
vi.mock("../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: mocks.listMySessions } }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: { list: mocks.listRequests } }));
vi.mock("react-router-dom", () => ({ useNavigate: () => vi.fn() }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "student" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));
vi.mock("./TerminalDialog", () => ({ default: ({ resource }) => <div data-dialog="terminal">{resource.name}</div> }));
vi.mock("./VncDialog", () => ({ default: ({ resource }) => <div data-dialog="vnc">{resource.name}</div> }));

let root;
let host;

async function flush() {
  await act(async () => {
    /* TanStack Query 以 macrotask 批次通知，先等一個 timer tick */
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage(resources) {
  mocks.list.mockResolvedValue(resources);
  await act(async () => { root.render(withQueryClient(<ResourcesPage />)); });
  await flush();
}

function launchButton(name) {
  const row = [...host.querySelectorAll("tr")].find((tr) => tr.textContent.includes(name));
  return row.querySelector('[data-guide="resource-console"]');
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.listMySessions.mockResolvedValue([]);
  mocks.listRequests.mockResolvedValue({ data: [] });
  mocks.start.mockResolvedValue({});
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("ResourcesPage 操作欄主鈕", () => {
  test("文字跟著機器狀態換：執行中進入、關機啟動並進入、開機中正在啟動", async () => {
    await renderPage([
      { vmid: 101, name: "vm-running", type: "qemu", status: "running", request_id: 1 },
      { vmid: 102, name: "ct-stopped", type: "lxc", status: "stopped", request_id: 2 },
      { vmid: 103, name: "vm-starting", type: "qemu", status: "starting", request_id: 3 },
    ]);

    /* textContent 含 MIcon 的 ligature 名稱：圖示與文字一起驗 */
    const running = launchButton("vm-running");
    expect(running.textContent).toBe("desktop_windowsResourceRow.launchEnter");
    expect(running.disabled).toBe(false);
    expect(running.title).toBe("ResourceRow.enterTitleVm");

    const stopped = launchButton("ct-stopped");
    expect(stopped.textContent).toBe("play_arrowResourceRow.launchStartAndEnter");
    expect(stopped.disabled).toBe(false);

    const starting = launchButton("vm-starting");
    expect(starting.textContent).toBe("hourglass_topResourceRow.launchStarting");
    expect(starting.disabled).toBe(true);
  });

  test("使用時段已結束時停用，滑過去看得到原因", async () => {
    await renderPage([
      { vmid: 104, name: "vm-ended", type: "qemu", status: "stopped", request_id: 4, start_blocked_reason: "window_ended" },
    ]);
    const button = launchButton("vm-ended");
    expect(button.disabled).toBe(true);
    expect(button.title).toBe("ResourceRow.windowEnded");
  });

  test("已到期時停用，滑過去看得到原因", async () => {
    await renderPage([
      { vmid: 108, name: "vm-expired", type: "qemu", status: "stopped", request_id: 8, start_blocked_reason: "expired" },
    ]);
    const button = launchButton("vm-expired");
    expect(button.disabled).toBe(true);
    expect(button.title).toBe("ResourceRow.expired");
  });

  test("執行中直接打開終端機，不送開機", async () => {
    await renderPage([{ vmid: 105, name: "ct-running", type: "lxc", status: "running", request_id: 5 }]);
    await act(async () => { launchButton("ct-running").click(); });
    expect(document.querySelector('[data-dialog="terminal"]')?.textContent).toBe("ct-running");
    expect(mocks.start).not.toHaveBeenCalled();
  });

  test("關機中按「啟動並進入」：先開機，開好後自動打開控制台", async () => {
    await renderPage([{ vmid: 106, name: "vm-stopped", type: "qemu", status: "stopped", request_id: 6 }]);
    mocks.get
      .mockResolvedValueOnce({ vmid: 106, status: "stopped" })
      .mockResolvedValueOnce({ vmid: 106, status: "running" });

    await act(async () => { launchButton("vm-stopped").click(); });
    await flush();

    expect(mocks.start).toHaveBeenCalledWith(106);
    expect(document.querySelector('[data-dialog="vnc"]')?.textContent).toBe("vm-stopped");
  });

  test("開機已送出但之後查詢失敗時，會重抓清單以實際狀態為準", async () => {
    await renderPage([{ vmid: 109, name: "vm-poll-failed", type: "qemu", status: "stopped", request_id: 9 }]);
    mocks.get
      .mockResolvedValueOnce({ vmid: 109, status: "stopped" })
      .mockRejectedValueOnce(new Error("502"));
    const listCallsBefore = mocks.list.mock.calls.length;

    await act(async () => { launchButton("vm-poll-failed").click(); });
    await flush();
    await flush();

    expect(mocks.start).toHaveBeenCalledWith(109);
    /* 寫回開機前狀態後必須重抓清單：start 可能已成功，輪詢的 502 不能讓列停在錯誤的關機狀態 */
    expect(mocks.list.mock.calls.length).toBeGreaterThan(listCallsBefore);
    expect(launchButton("vm-poll-failed").disabled).toBe(false);
  });

  test("開機被拒時列回到關機狀態，不停在開機中", async () => {
    await renderPage([{ vmid: 107, name: "vm-rejected", type: "qemu", status: "stopped", request_id: 7 }]);
    mocks.get.mockResolvedValue({ vmid: 107, status: "stopped" });
    mocks.start.mockRejectedValueOnce(new Error("開機被拒"));

    await act(async () => { launchButton("vm-rejected").click(); });
    await flush();
    await flush();

    const button = launchButton("vm-rejected");
    expect(button.textContent).toBe("play_arrowResourceRow.launchStartAndEnter");
    expect(button.disabled).toBe(false);
  });
});
