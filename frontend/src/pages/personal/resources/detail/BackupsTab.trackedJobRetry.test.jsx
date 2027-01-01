// @vitest-environment happy-dom
/**
 * 備份分頁追蹤剛送出任務時，用真的 queries/jobs：
 * 第一次查詳情失敗（502）也要繼續輪詢，查到終態才解鎖並重抓清單。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import BackupsTab from "./BackupsTab";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";

const mocks = vi.hoisted(() => ({
  getResource: vi.fn(),
  listBackups: vi.fn(),
  createBackup: vi.fn(),
  restoreBackup: vi.fn(),
  deleteBackup: vi.fn(),
  listJobs: vi.fn(),
  jobDetail: vi.fn(),
  confirm: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  t: (key) => key,
}));
vi.mock("../../../../services/resources", () => ({
  ResourcesService: {
    get: mocks.getResource,
    listBackups: mocks.listBackups,
    createBackup: mocks.createBackup,
    restoreBackup: mocks.restoreBackup,
    deleteBackup: mocks.deleteBackup,
  },
}));
vi.mock("../../../../services/jobs", () => ({
  JobsService: { list: mocks.listJobs, detail: mocks.jobDetail },
}));
vi.mock("../../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../../components/Jobs/JobsProvider", () => ({ useJobs: () => ({ items: [] }) }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const OLD = { volid: "pbs:backup/ct/105/2026-09-10T00:00:00Z", created_at: 1789000000, size: 5832173897, description: null };
const NEW = { volid: "pbs:backup/ct/105/2026-09-20T00:00:00Z", created_at: 1790000000, size: 300 * 1024 ** 2, description: "升級前" };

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
      <BackupsTab
        vmid={105}
        toolbar={toolbar}
        capability={{ available: true, requires_shutdown: false, max_count: 3 }}
        onOperationFailed={vi.fn()}
      />,
      client,
    ));
  });
  await flush();
}

const buttonsByText = (scope, text) =>
  [...scope.querySelectorAll("button")].filter((b) => b.textContent.includes(text));
const createButton = () => buttonsByText(toolbar, "BackupsTab.createBackup")[0];
const rows = () => [...host.querySelectorAll("tbody tr")];

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  vi.useFakeTimers();
  client = createTestQueryClient();
  mocks.getResource.mockResolvedValue({ access_role: "owner", can_manage: true });
  mocks.listBackups.mockResolvedValue([NEW, OLD]);
  mocks.confirm.mockResolvedValue(true);
  mocks.restoreBackup.mockResolvedValue({ message: "ok", task_id: "t2" });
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
});

describe("BackupsTab 追蹤任務詳情第一次失敗", () => {
  test("詳情第一次回 502 時保持鎖定，輪詢到完成後解鎖並重抓清單", async () => {
    mocks.jobDetail
      .mockRejectedValueOnce({ status: 502, message: "Bad Gateway" })
      .mockResolvedValue({ item: { id: "resource_restore:t2", status: "completed" } });
    await renderTab();

    await act(async () => buttonsByText(rows()[1], "BackupsTab.restore")[0].click());
    await flush();

    expect(mocks.restoreBackup).toHaveBeenCalledWith(105, OLD.volid);
    expect(mocks.jobDetail).toHaveBeenCalledTimes(1);
    expect(mocks.jobDetail).toHaveBeenCalledWith("resource_restore:t2");
    expect(host.textContent).toContain("BackupsTab.inProgress");
    expect(createButton().disabled).toBe(true);
    expect(mocks.listBackups).toHaveBeenCalledTimes(1);

    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });

    expect(mocks.jobDetail).toHaveBeenCalledTimes(2);
    expect(host.textContent).not.toContain("BackupsTab.inProgress");
    expect(createButton().disabled).toBe(false);
    expect(mocks.listBackups).toHaveBeenCalledTimes(2);
  });

  test("詳情回 404（任務紀錄已不存在）時清除追蹤並解鎖，不再輪詢", async () => {
    mocks.jobDetail.mockRejectedValue({ status: 404, message: "Not Found" });
    await renderTab();

    await act(async () => buttonsByText(rows()[1], "BackupsTab.restore")[0].click());
    await flush();

    expect(mocks.jobDetail).toHaveBeenCalledTimes(1);
    expect(host.textContent).not.toContain("BackupsTab.inProgress");
    expect(createButton().disabled).toBe(false);

    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(mocks.jobDetail).toHaveBeenCalledTimes(1);
  });
});
