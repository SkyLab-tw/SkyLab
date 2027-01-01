// @vitest-environment happy-dom
/**
 * 快照分頁追蹤剛送出的重設任務時，用真的 queries/jobs：
 * 第一次查詳情失敗（502）也要繼續輪詢，查到終態才使 GPU 快取失效。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import SnapshotsTab from "./SnapshotsTab";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";
import { resourceDetailKeys } from "../../../../queries/resourceDetail";

const mocks = vi.hoisted(() => ({
  getResource: vi.fn(),
  listSnapshots: vi.fn(),
  deleteSnapshot: vi.fn(),
  rollbackSnapshot: vi.fn(),
  resetToInit: vi.fn(),
  createSnapshot: vi.fn(),
  listJobs: vi.fn(),
  jobDetail: vi.fn(),
  confirm: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  user: { id: "u1", role: "student" },
  t: (key) => key,
}));
vi.mock("../../../../services/resources", () => ({
  ResourcesService: {
    get: mocks.getResource,
    listSnapshots: mocks.listSnapshots,
    deleteSnapshot: mocks.deleteSnapshot,
    rollbackSnapshot: mocks.rollbackSnapshot,
    resetToInit: mocks.resetToInit,
    createSnapshot: mocks.createSnapshot,
  },
}));
vi.mock("../../../../services/jobs", () => ({
  JobsService: { list: mocks.listJobs, detail: mocks.jobDetail },
}));
vi.mock("../../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: mocks.user }) }));
vi.mock("../../../../components/Jobs/JobsProvider", () => ({ useJobs: () => ({ items: [] }) }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const OWN = { name: "before-upgrade", description: "升級前", snaptime: 1790000000 };
const INIT = { name: "skylab-init", description: null, snaptime: 1789000000 };

let host;
let toolbar;
let root;
let client;

async function flush() {
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
}

async function renderTab() {
  await act(async () => {
    root.render(withQueryClient(
      <SnapshotsTab vmid={105} toolbar={toolbar} onOperationFailed={vi.fn()} />,
      client,
    ));
  });
  await flush();
}

const buttonsByText = (scope, text) =>
  [...scope.querySelectorAll("button")].filter((b) => b.textContent.includes(text));

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  vi.useFakeTimers();
  client = createTestQueryClient();
  mocks.user = { id: "u1", role: "student" };
  mocks.getResource.mockResolvedValue({ access_role: "owner", can_manage: true });
  mocks.listSnapshots.mockResolvedValue([OWN, INIT]);
  mocks.confirm.mockResolvedValue(true);
  mocks.resetToInit.mockResolvedValue({ message: "ok", task_id: "reset-1" });
  mocks.listJobs.mockResolvedValue({ items: [] });
  host = document.createElement("div");
  toolbar = document.createElement("div");
  document.body.append(host, toolbar);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  toolbar.remove();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("SnapshotsTab 追蹤重設任務詳情第一次失敗", () => {
  test("詳情第一次回 502 時不因時間解鎖，輪詢到完成後才使 GPU 快取失效", async () => {
    const invalidate = vi.spyOn(client, "invalidateQueries");
    mocks.jobDetail
      .mockRejectedValueOnce({ status: 502, message: "Bad Gateway" })
      .mockResolvedValue({ item: { id: "resource_reset:reset-1", status: "completed" } });
    await renderTab();

    await act(async () => buttonsByText(toolbar, "SnapshotsTab.oneClickReset")[0].click());
    await flush();

    expect(mocks.resetToInit).toHaveBeenCalledWith(105);
    expect(mocks.jobDetail).toHaveBeenCalledTimes(1);
    expect(mocks.jobDetail).toHaveBeenCalledWith("resource_reset:reset-1");
    /* 送出時的失效先清掉，任務還沒查到終態時不要再失效 */
    invalidate.mockClear();

    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });

    expect(mocks.jobDetail).toHaveBeenCalledTimes(2);
    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(105));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(105));
  });

  test("詳情回 404（任務紀錄已不存在）時清除追蹤，不再輪詢", async () => {
    const invalidate = vi.spyOn(client, "invalidateQueries");
    mocks.jobDetail.mockRejectedValue({ status: 404, message: "Not Found" });
    await renderTab();

    await act(async () => buttonsByText(toolbar, "SnapshotsTab.oneClickReset")[0].click());
    await flush();

    expect(mocks.resetToInit).toHaveBeenCalledWith(105);
    expect(mocks.jobDetail).toHaveBeenCalledTimes(1);
    /* 送出時的失效（2 次）加上清除追蹤後由進行中轉為結束的失效（2 次） */
    expect(invalidate).toHaveBeenCalledTimes(4);
    const keys = invalidate.mock.calls.map(([filters]) => filters.queryKey);
    expect(keys).toContainEqual(resourceDetailKeys.gpus(105));
    expect(keys).toContainEqual(resourceDetailKeys.gpuOptions(105));

    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(mocks.jobDetail).toHaveBeenCalledTimes(1);
    expect(invalidate).toHaveBeenCalledTimes(4);
  });
});
