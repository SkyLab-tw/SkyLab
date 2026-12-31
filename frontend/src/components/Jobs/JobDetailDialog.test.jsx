// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import JobDetailDialog from "./JobDetailDialog";
import { JOB_KIND_LABEL_KEYS, JOB_STATUS_META_KEYS } from "./JobRow";
import { JobsService } from "../../services/jobs";
import zhTWComponents from "../../locales/zh-TW/components.json";
import enComponents from "../../locales/en/components.json";
import jaComponents from "../../locales/ja/components.json";
import { createTestQueryClient, withQueryClient } from "../../queries/testing";

vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "student" } }) }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock("../../services/jobs", () => ({ JobsService: { detail: vi.fn() } }));

let host;
let root;
let client;

const job = (id, title, status) => ({
  item: { id, title, status, created_at: "2026-09-27T00:00:00Z" },
  extra: {},
});

/* 假時鐘下 query 的通知走 setTimeout 0（query 更新 → 元件訂閱兩層）；
   fake timers 在 tick 期間把 0ms 計時器排到 +1ms，所以推進幾毫秒才會全部送出 */
async function settle() {
  await act(async () => { await vi.advanceTimersByTimeAsync(5); });
}

/* 推進到輪詢時間點後再送出這一輪的結果通知 */
async function advance(ms) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
  await settle();
}

async function render(jobId) {
  await act(async () => {
    root.render(withQueryClient(<JobDetailDialog jobId={jobId} onClose={() => {}} />, client));
  });
  await settle();
}

beforeEach(() => {
  /* reset 而不是 clear：連 mockResolvedValueOnce 排好的回應一起清掉，前一個測試沒用完的不會漏到下一個 */
  vi.resetAllMocks();
  vi.useFakeTimers();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
  vi.useRealTimers();
});

test("keeps polling after a failed background refresh and shows the final status", async () => {
  JobsService.detail
    .mockResolvedValueOnce(job("a", "任務甲", "running"))
    .mockRejectedValueOnce(new Error("502 Bad Gateway"))
    .mockResolvedValueOnce(job("a", "任務甲", "completed"));

  await render("a");
  expect(document.body.textContent).toContain("JobRow.statusRunning");

  await advance(3000);
  /* 背景刷新失敗時不切到錯誤畫面，照舊顯示上一份內容 */
  expect(document.body.textContent).not.toContain("502 Bad Gateway");
  expect(document.body.textContent).toContain("JobRow.statusRunning");

  await advance(6000);
  expect(JobsService.detail).toHaveBeenCalledTimes(3);
  expect(document.body.textContent).not.toContain("502 Bad Gateway");
  expect(document.body.textContent).not.toContain("JobRow.statusRunning");
  expect(document.body.textContent).toContain("JobRow.statusCompleted");

  /* 到終態就不再輪詢 */
  await advance(30_000);
  expect(JobsService.detail).toHaveBeenCalledTimes(3);
});

test("a failed first load shows the error and does not poll", async () => {
  JobsService.detail.mockRejectedValueOnce(new Error("404 Not Found"));

  await render("a");
  expect(document.body.textContent).toContain("404 Not Found");

  await advance(30_000);
  expect(JobsService.detail).toHaveBeenCalledTimes(1);
});

test("switching to another job id never shows the previous job's details", async () => {
  JobsService.detail
    .mockResolvedValueOnce(job("a", "任務甲", "completed"))
    .mockReturnValueOnce(new Promise(() => {}));

  await render("a");
  expect(document.body.textContent).toContain("任務甲");

  await render("b");
  expect(document.body.textContent).not.toContain("任務甲");
  expect(document.body.textContent).toContain("JobDetailDialog.loading");
});

test("closing stops polling while the exit animation keeps the content", async () => {
  JobsService.detail.mockResolvedValue(job("a", "任務甲", "running"));

  await render("a");
  await act(async () => {
    root.render(withQueryClient(<JobDetailDialog jobId={null} onClose={() => {}} />, client));
  });
  /* 離場動畫（150ms）期間內容還在 */
  expect(document.body.textContent).toContain("任務甲");

  await advance(30_000);
  expect(JobsService.detail).toHaveBeenCalledTimes(1);
  expect(document.body.textContent).not.toContain("任務甲");
});

test("a machine expiry date shows its calendar day plus the local cutoff time", async () => {
  const previousTz = process.env.TZ;
  process.env.TZ = "Asia/Taipei";
  try {
    JobsService.detail.mockResolvedValueOnce({
      ...job("a", "任務甲", "completed"),
      extra: { expiry_date: "2026-10-15" },
    });
    await render("a");
    // 到期界線是 00:00 UTC，台灣是當天 08:00
    /* 日期與時間間的空白依 ICU 版本可能是 U+202F，比對前統一成一般空白 */
    expect(document.body.textContent.replace(/\s/g, " ")).toContain("2026/10/15（08:00 截止）");
  } finally {
    if (previousTz === undefined) delete process.env.TZ;
    else process.env.TZ = previousTz;
  }
});

test("an empty result object is not listed, but a non-empty one is", async () => {
  JobsService.detail.mockResolvedValueOnce({
    ...job("a", "任務甲", "running"),
    extra: { result: {}, payload: { vmid: 101 } },
  });
  await render("a");
  expect(document.body.textContent).not.toContain("JobDetailDialog.extraResult");
  expect(document.body.textContent).not.toContain("{}");
  expect(document.body.textContent).toContain("JobDetailDialog.extraPayload");

  JobsService.detail.mockResolvedValueOnce({
    ...job("b", "任務乙", "completed"),
    extra: { result: { ok: true } },
  });
  await render("b");
  expect(document.body.textContent).toContain("JobDetailDialog.extraResult");
  expect(document.body.textContent).toContain('"ok": true');
});

test("a gpu spec change shows translated labels and card names, not raw JSON", async () => {
  JobsService.detail.mockResolvedValueOnce({
    ...job("a", "規格變更：VMID 101（gpu）", "completed"),
    extra: {
      current_gpus: [
        { mapping_id: "gpu-a", mdev_profile: null, label: "RTX 4090" },
        { mapping_id: "gpu-b", mdev_profile: "nvidia-4", label: "RTX 4090 · NVIDIA H200-4C" },
      ],
      requested_gpus: [{ mapping_id: "gpu-c", mdev_profile: null, label: "H200" }],
      target_node: "pve-b",
    },
  });
  await render("a");
  expect(document.body.textContent).toContain("JobDetailDialog.extraCurrentGpus");
  expect(document.body.textContent).toContain("JobDetailDialog.extraRequestedGpus");
  expect(document.body.textContent).toContain("RTX 4090");
  expect(document.body.textContent).toContain("H200");
  expect(document.body.textContent).toContain("pve-b");
  expect(document.body.textContent).not.toContain('"mapping_id"');
  expect(document.body.textContent).not.toContain("current_gpus");
  expect(zhTWComponents["JobDetailDialog.extraCurrentGpus"]).toBe("目前顯卡");
  expect(zhTWComponents["JobDetailDialog.extraRequestedGpus"]).toBe("申請顯卡");
  expect(enComponents["JobDetailDialog.extraCurrentGpus"]).toBe("Current GPUs");
  expect(enComponents["JobDetailDialog.extraRequestedGpus"]).toBe("Requested GPUs");
  expect(jaComponents["JobDetailDialog.extraCurrentGpus"]).toBe("現在の GPU");
  expect(jaComponents["JobDetailDialog.extraRequestedGpus"]).toBe("申請した GPU");
});

test("an empty requested_gpus list shows the none label instead of hiding the row", async () => {
  JobsService.detail.mockResolvedValueOnce({
    ...job("a", "規格變更：VMID 101（gpu）", "completed"),
    extra: {
      current_gpus: [{ mapping_id: "gpu-a", mdev_profile: null, label: "RTX 4090" }],
      requested_gpus: [],
    },
  });
  await render("a");
  expect(document.body.textContent).toContain("JobDetailDialog.extraRequestedGpus");
  expect(document.body.textContent).toContain("JobDetailDialog.extraGpuNone");
  expect(zhTWComponents["JobDetailDialog.extraGpuNone"]).toBe("無");
  expect(enComponents["JobDetailDialog.extraGpuNone"]).toBe("None");
  expect(jaComponents["JobDetailDialog.extraGpuNone"]).toBe("なし");
});

test("a message identical to the error is shown only once, under Error", async () => {
  JobsService.detail.mockResolvedValueOnce({
    item: {
      id: "a",
      title: "任務甲",
      status: "failed",
      message: "PVE 錯誤",
      created_at: "2026-09-27T00:00:00Z",
    },
    error: "PVE 錯誤",
    extra: {},
  });
  await render("a");
  expect(document.body.textContent).toContain("JobDetailDialog.error");
  expect(document.body.textContent).not.toContain("JobDetailDialog.message");
  expect(document.body.textContent.split("PVE 錯誤")).toHaveLength(2);
});

test("a message different from the error is shown alongside it", async () => {
  JobsService.detail.mockResolvedValueOnce({
    item: {
      id: "a",
      title: "任務甲",
      status: "failed",
      message: "等待中",
      created_at: "2026-09-27T00:00:00Z",
    },
    error: "PVE 錯誤",
    extra: {},
  });
  await render("a");
  expect(document.body.textContent).toContain("JobDetailDialog.message");
  expect(document.body.textContent).toContain("等待中");
  expect(document.body.textContent).toContain("JobDetailDialog.error");
  expect(document.body.textContent).toContain("PVE 錯誤");
});

test("a failed first load keeps the error during a refetch instead of flashing the loading state", async () => {
  JobsService.detail.mockRejectedValueOnce(new Error("404 Not Found"));
  await render("a");
  expect(document.body.textContent).toContain("404 Not Found");

  /* 切回視窗會重抓；重抓期間請求還沒回來時，錯誤畫面應維持，不閃回載入中 */
  JobsService.detail.mockReturnValueOnce(new Promise(() => {}));
  await act(async () => {
    void client.refetchQueries({ queryKey: ["jobs", "detail", "a"] });
  });
  await settle();
  expect(document.body.textContent).toContain("404 Not Found");
  expect(document.body.textContent).not.toContain("JobDetailDialog.loading");
});

test("job detail locales carry no keys for fields no detail returns", () => {
  /* 後端四個詳情函式都不回傳這些 extra 鍵或 output，對話框也不再讀它們 */
  const deadKeys = [
    "JobDetailDialog.extraAttemptCount",
    "JobDetailDialog.extraAvailableAt",
    "JobDetailDialog.extraClaimedAt",
    "JobDetailDialog.extraClaimedBy",
    "JobDetailDialog.extraMigrationStatus",
    "JobDetailDialog.extraProgressText",
    "JobDetailDialog.extraRebalanceEpoch",
    "JobDetailDialog.extraRequestId",
    "JobDetailDialog.extraRequestedAt",
    "JobDetailDialog.extraSourceNode",
    "JobDetailDialog.extraTaskId",
    "JobDetailDialog.extraTemplateSlug",
    "JobDetailDialog.output",
  ];
  for (const catalog of [zhTWComponents, enComponents, jaComponents]) {
    for (const key of deadKeys) expect(key in catalog).toBe(false);
    /* GPU 規格變更的詳情仍回傳 target_node，標籤要留 */
    expect("JobDetailDialog.extraTargetNode" in catalog).toBe(true);
  }
});

test("job rows carry no migration kind and do have a rejected status", () => {
  /* 後端 JobKind 沒有 migration；駁回是獨立狀態，不能顯示成失敗 */
  expect("migration" in JOB_KIND_LABEL_KEYS).toBe(false);
  expect(JOB_STATUS_META_KEYS.rejected?.labelKey).toBe("JobRow.statusRejected");
  /* 駁回照申請審核頁的樣式用危險色，不跟已取消一樣用灰色 */
  expect(JOB_STATUS_META_KEYS.rejected?.tone).toBe("toneDanger");
  for (const catalog of [zhTWComponents, enComponents, jaComponents]) {
    expect("JobRow.kindMigration" in catalog).toBe(false);
    expect("JobRow.statusRejected" in catalog).toBe(true);
  }
});
