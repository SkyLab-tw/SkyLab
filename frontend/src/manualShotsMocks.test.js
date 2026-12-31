import { describe, expect, test } from "vitest";
import { createMock } from "../../website/scripts/manual-shots/lib/mock.mjs";
import { registerCommon } from "../../website/scripts/manual-shots/mocks/common.mjs";
import { aiApiMocks, myUsageRecords } from "../../website/scripts/manual-shots/mocks/ai.mjs";
import { useBatchReview } from "../../website/scripts/manual-shots/mocks/resadmin.mjs";
import { useAccounts, useGovernance } from "../../website/scripts/manual-shots/mocks/system.mjs";

// Exercises the manual-shots fake backend the way lib/run.mjs does: register the
// shared mocks, then dispatch through m.match() and call the handler directly.
function dispatch(m, method, pathname, opts = {}) {
  const hit = m.match(method, pathname);
  if (!hit) return null;
  return hit.handler({
    mt: hit.mt,
    url: new URL(pathname, "http://mock"),
    body: opts.body,
    query: opts.query ?? {},
    headers: {},
    method,
    state: m.state,
  });
}

function freshMock() {
  const m = createMock("zh-TW");
  registerCommon(m);
  return m;
}

describe("manual-shots batch review (L-009)", () => {
  test("班級審核回傳整個 jobs 陣列，不只第一筆", () => {
    const m = freshMock();
    useBatchReview(m);
    // cls(1) 在 batchJobs() 裡有兩筆 pending_review 的工作。
    const result = dispatch(m, "POST", "/api/v1/batch-provision/class/c1a55000-0000-4000-8000-000000000001/review", {
      body: { decision: "approved", review_comment: "核准" },
    });
    expect(Array.isArray(result)).toBe(true);
    expect(result).toHaveLength(2);
    expect(result.every((job) => job.status === "pending")).toBe(true);
    expect(result.every((job) => job.teaching_class_id === "c1a55000-0000-4000-8000-000000000001")).toBe(true);
    expect(result.every((job) => job.reviewer_id === m.users.admin.id)).toBe(true);
  });

  test("不存在的班級回 404", () => {
    const m = freshMock();
    useBatchReview(m);
    const result = dispatch(m, "POST", "/api/v1/batch-provision/class/c1a55000-0000-4000-8000-000000000099/review", {
      body: { decision: "approved" },
    });
    expect(result).toMatchObject({ __status: 404 });
  });

  test("班級存在但沒有待審核工作回 400（後端只對不存在的班級回 404）", () => {
    const m = freshMock();
    useBatchReview(m);
    // cls(3) 的工作狀態是 running，不是 pending_review。
    const result = dispatch(m, "POST", "/api/v1/batch-provision/class/c1a55000-0000-4000-8000-000000000003/review", {
      body: { decision: "approved" },
    });
    expect(result).toMatchObject({ __status: 400 });
    // 審核完一次後再審同一個班級，也沒有待審核工作了。
    dispatch(m, "POST", "/api/v1/batch-provision/class/c1a55000-0000-4000-8000-000000000001/review", {
      body: { decision: "approved" },
    });
    const again = dispatch(m, "POST", "/api/v1/batch-provision/class/c1a55000-0000-4000-8000-000000000001/review", {
      body: { decision: "approved" },
    });
    expect(again).toMatchObject({ __status: 400 });
  });

  test("後端不存在的單筆審核端點沒有 mock", () => {
    const m = freshMock();
    useBatchReview(m);
    const jobId = m.state.jobs[0].id;
    expect(m.match("POST", `/api/v1/batch-provision/${jobId}/review`)).toBeNull();
    expect(dispatch(m, "POST", `/api/v1/batch-provision/${jobId}/review`, { body: { decision: "approved" } })).toBeNull();
  });
});

describe("manual-shots global quota (L-902)", () => {
  test("useGovernance 的全域配額含三個 AI 額度欄位", () => {
    const m = freshMock();
    useGovernance(m);
    const result = dispatch(m, "GET", "/api/v1/quotas/global");
    expect(result).toMatchObject({
      max_cpu_cores: 8,
      max_memory_mb: 16384,
      max_disk_gb: 100,
      max_instances: 5,
      ai_rpm_student: 20,
      ai_rpm_teacher: 50,
      ai_max_in_progress: 3,
    });
  });

  test("useAccounts 也註冊 GET /quotas/global，預設值與 useGovernance 一致", () => {
    const m = freshMock();
    useAccounts(m);
    const result = dispatch(m, "GET", "/api/v1/quotas/global");
    expect(result).not.toBeNull();
    expect(result).toMatchObject({
      max_cpu_cores: 8,
      max_memory_mb: 16384,
      max_disk_gb: 100,
      max_instances: 5,
      ai_rpm_student: 20,
      ai_rpm_teacher: 50,
      ai_max_in_progress: 3,
    });
  });
});

describe("manual-shots ai-model-limits (L-010)", () => {
  test("GET 回傳 AIModelLimitPublic 形狀的陣列", () => {
    const m = freshMock();
    useGovernance(m);
    const result = dispatch(m, "GET", "/api/v1/quotas/ai-model-limits");
    expect(Array.isArray(result)).toBe(true);
    expect(result.length).toBeGreaterThan(0);
    for (const row of result) {
      expect(typeof row.model).toBe("string");
      expect(row.user_rpm === null || typeof row.user_rpm === "number").toBe(true);
      expect(row.capacity_rpm === null || typeof row.capacity_rpm === "number").toBe(true);
      expect(typeof row.online).toBe("boolean");
    }
    expect(result.some((row) => row.online)).toBe(true);
  });

  test("PUT 整批取代並回傳合併後的清單：改上限、新增模型、未列到的上線模型回到預設 20", () => {
    const m = freshMock();
    useGovernance(m);
    const before = dispatch(m, "GET", "/api/v1/quotas/ai-model-limits");
    const onlineRows = before.filter((row) => row.online);
    expect(onlineRows.length).toBeGreaterThan(1);
    const [first, ...rest] = onlineRows;
    const result = dispatch(m, "PUT", "/api/v1/quotas/ai-model-limits", {
      body: [
        { model: first.model, user_rpm: 7 },
        { model: "brand-new-model", user_rpm: null },
      ],
    });
    expect(Array.isArray(result)).toBe(true);
    expect(result.find((row) => row.model === first.model)).toMatchObject({ user_rpm: 7, online: true });
    expect(result.find((row) => row.model === "brand-new-model")).toMatchObject({
      user_rpm: null,
      capacity_rpm: null,
      online: false,
    });
    for (const row of rest) {
      expect(result.find((r) => r.model === row.model)).toMatchObject({ user_rpm: 20 });
    }
    // 之後的 GET 看到的是 PUT 後的狀態。
    expect(dispatch(m, "GET", "/api/v1/quotas/ai-model-limits")).toEqual(result);
  });

  test("GET 依後端合併順序回傳：上線模型依名稱排序、下線模型在後", () => {
    const m = freshMock();
    useGovernance(m);
    const result = dispatch(m, "GET", "/api/v1/quotas/ai-model-limits");
    expect(result.map((row) => row.model)).toEqual([
      "qwen3-32b",
      "qwen3-coder-30b",
      "text-embedding",
      "retired-model",
    ]);
  });

  test("PUT 不依送入順序回傳：上線模型依名稱排序、下線模型依名稱排序在後", () => {
    const m = freshMock();
    useGovernance(m);
    const result = dispatch(m, "PUT", "/api/v1/quotas/ai-model-limits", {
      body: [
        { model: "text-embedding", user_rpm: null },
        { model: "retired-model", user_rpm: 0 },
        { model: "aaa-offline", user_rpm: 3 },
        { model: "qwen3-coder-30b", user_rpm: 20 },
        { model: "qwen3-32b", user_rpm: 6 },
      ],
    });
    expect(result.map((row) => row.model)).toEqual([
      "qwen3-32b",
      "qwen3-coder-30b",
      "text-embedding",
      "aaa-offline",
      "retired-model",
    ]);
  });
});

describe("manual-shots ai-api usage records (L-903)", () => {
  // myUsageRecords 固定把第 3 筆（i === 2）與第 18 筆（i === 17）做成失敗（status: "error"），
  // 其餘都是 "success"，所以失敗筆數恆為 2。
  const records = (m, query) => dispatch(m, "GET", "/api/v1/ai-api/usage/records/my", { query });

  test("status=failed 只回失敗的紀錄，count 是篩選後的總數", () => {
    const m = freshMock();
    aiApiMocks(m);
    const result = records(m, { status: "failed", skip: 0, limit: 10 });
    expect(result.count).toBe(2);
    expect(result.data).toHaveLength(2);
    expect(result.data.every((r) => r.status === "error")).toBe(true);
    // 先篩選再切片：跳過第一筆失敗後只剩第二筆，count 仍是篩選後的總數。
    const second = records(m, { status: "failed", skip: 1, limit: 10 });
    expect(second.count).toBe(2);
    expect(second.data).toHaveLength(1);
    expect(second.data[0]).toEqual(result.data[1]);
  });

  test("status=success 只回成功的紀錄，count 扣掉失敗的筆數", () => {
    const m = freshMock();
    aiApiMocks(m);
    const total = myUsageRecords(m).length;
    const result = records(m, { status: "success", skip: 0, limit: 10 });
    expect(result.count).toBe(total - 2);
    expect(result.data).toHaveLength(10);
    expect(result.data.every((r) => r.status === "success")).toBe(true);
    // 先篩選再切片：跳過第一筆成功後，第二筆是原清單的第 2 筆（i === 1），
    // 而不是失敗的第 3 筆（i === 2）。
    const skipped = records(m, { status: "success", skip: 1, limit: 10 });
    expect(skipped.count).toBe(total - 2);
    expect(skipped.data[0].id).toBe(myUsageRecords(m)[1].id);
  });

  test("不帶 status 回全部紀錄，count 是未篩選的總數", () => {
    const m = freshMock();
    aiApiMocks(m);
    const total = myUsageRecords(m).length;
    const result = records(m, { skip: 0, limit: 10 });
    expect(result.count).toBe(total);
    expect(result.data).toHaveLength(10);
    // 前 10 筆含一筆失敗（i === 2），其餘 9 筆成功。
    expect(result.data.filter((r) => r.status !== "success")).toHaveLength(1);
    expect(result.data.filter((r) => r.status === "success")).toHaveLength(9);
  });
});
