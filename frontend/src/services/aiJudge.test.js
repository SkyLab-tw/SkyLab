import { beforeEach, describe, expect, test, vi } from "vitest";
import i18n from "../i18n";
import {
  AiJudgeService,
  RUBRIC_POLISH_PROMPT,
  RUBRIC_REASSESS_PROMPT,
  TEACHER_JUDGE_REQUEST_TIMEOUT_MS,
  TEMPLATE_OPTIONS,
  getTemplateLabel,
  shouldDisplayChatMessage,
} from "./aiJudge";

function fakeStorage() {
  const values = new Map();
  return {
    getItem: (key) => values.get(key) ?? null,
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: (key) => values.delete(key),
  };
}

const jsonResponse = (body = {}) => ({
  ok: true,
  status: 200,
  json: async () => body,
});

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn().mockResolvedValue(jsonResponse());
  vi.stubGlobal("fetch", fetchMock);
});

describe("AiJudgeService persistent sessions", () => {
  test("整組執行保留原批次 ID 與指定學生範圍，供遺失回應後重新確認", async () => {
    const options = { runBatchId: "8ea44e16-56fe-4bb0-aef5-43734ae88fbd", userIds: ["user-1"] };
    await AiJudgeService.createSessionScriptSetRun("class-1", "session-1", "set-1", options);
    await AiJudgeService.createSessionScriptSetRun("class-1", "session-1", "set-1", options);
    const bodies = fetchMock.mock.calls.map(([, init]) => JSON.parse(init.body));
    expect(bodies).toEqual([{
      target_scope: "students", user_ids: ["user-1"], run_batch_id: options.runBatchId,
    }, {
      target_scope: "students", user_ids: ["user-1"], run_batch_id: options.runBatchId,
    }]);
  });
  test("目前核查清單依指定腳本組過濾，歷史查詢可省略", async () => {
    await AiJudgeService.listSessionRuns("class-1", "session-1", "active-set");
    await AiJudgeService.listSessionRunBatches("class-1", "session-1", 10, "active-set");
    await AiJudgeService.listSessionRuns("class-1", "session-1");
    expect(fetchMock.mock.calls[0][0]).toContain("/runs?artifact_set_id=active-set");
    expect(fetchMock.mock.calls[1][0]).toContain("/run-batches?limit=10&artifact_set_id=active-set");
    expect(fetchMock.mock.calls[2][0]).not.toContain("artifact_set_id");
  });
  test("session 清單不帶分頁參數，讓後端回傳全部", async () => {
    await AiJudgeService.listSessions("class-1");

    const [url] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/teaching-classes/class-1/judge/sessions/");
    expect(url).not.toContain("status=");
    expect(url).not.toContain("skip=");
    expect(url).not.toContain("limit=");
  });

  test("評分環境提供 PostgreSQL 模板", () => {
    expect(TEMPLATE_OPTIONS.map((option) => option.key)).toContain("postgresql");
    expect(getTemplateLabel("postgresql")).toBe("PostgreSQL");
  });

  test("Linux 環境名稱在切換語言後依目前語言翻譯", async () => {
    expect(getTemplateLabel("linux")).toBe("一般 Linux/LXC");
    try {
      await i18n.changeLanguage("en");
      expect(getTemplateLabel("linux")).toBe("General Linux/LXC");
    } finally {
      await i18n.changeLanguage("zh-TW");
    }
    expect(getTemplateLabel("linux")).toBe("一般 Linux/LXC");
  });

  test("對話超過一頁時依游標往前讀，較早的訊息不會消失", async () => {
    const latestPage = Array.from({ length: 50 }, (_, index) => ({ id: `m${index + 3}` }));
    const olderPage = [{ id: "m1" }, { id: "m2" }];
    fetchMock
      .mockResolvedValueOnce(jsonResponse(latestPage))
      .mockResolvedValueOnce(jsonResponse(olderPage));

    const rows = await AiJudgeService.listSessionMessages("class-1", "session-1");

    expect(rows.map((row) => row.id)).toEqual(
      Array.from({ length: 52 }, (_, index) => `m${index + 1}`),
    );
    expect(fetchMock.mock.calls[0][0]).toContain("limit=50");
    expect(fetchMock.mock.calls[0][0]).not.toContain("before=");
    expect(fetchMock.mock.calls[1][0]).toContain("before=m3");
    expect(fetchMock.mock.calls[1][0]).toContain("limit=50");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  test("帶 before 只讀一頁較舊的訊息，不再往前翻", async () => {
    const page = Array.from({ length: 50 }, (_, index) => ({ id: `m${index + 1}` }));
    fetchMock.mockResolvedValueOnce(jsonResponse(page));

    const rows = await AiJudgeService.listSessionMessages("class-1", "session-1", "m51");

    expect(rows).toEqual(page);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toContain("before=m51");
  });

  test("已無呼叫端的建立與腳本管理函式不保留在 service 上", () => {
    expect(AiJudgeService.createSession).toBeUndefined();
    expect(AiJudgeService.listScripts).toBeUndefined();
    expect(AiJudgeService.approveScript).toBeUndefined();
    expect(AiJudgeService.deleteScript).toBeUndefined();
    expect(AiJudgeService.renameScript).toBeUndefined();
  });

  test("釘選使用 server-owned is_pinned 欄位", async () => {
    await AiJudgeService.updateSession("class-1", "check-1", { is_pinned: true });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/judge/sessions/check-1");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(init.body)).toEqual({ is_pinned: true });
  });

  test("複製到另一週使用 class-scoped fork endpoint，只帶目標週次", async () => {
    await AiJudgeService.forkSession("class-1", "check-1", { weekId: "week-2" });

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(
      "/api/v1/teaching-classes/class-1/judge/sessions/check-1/fork",
    );
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ teaching_class_week_id: "week-2" });
  });

  test("點到還沒有檢查的週次時用 PUT 確保那週有一個對話", async () => {
    await AiJudgeService.ensureWeekSession("class-1", "week/3");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/judge/sessions/weeks/week%2F3");
    expect(init.method).toBe("PUT");
  });

  test("檢查表保存請求會帶 optimistic revision", async () => {
    const analysis = { items: [], total_items: 0 };
    await AiJudgeService.updateFileAnalysis("class-1", "file-1", analysis, 7);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/judge/files/file-1/analysis");
    expect(JSON.parse(init.body)).toEqual({ analysis, expected_revision: 7 });
  });

  test("清除 session 對話使用 messages DELETE endpoint", async () => {
    await AiJudgeService.clearSessionMessages("class-1", "session-1");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(
      "/api/v1/teaching-classes/class-1/judge/sessions/session-1/messages",
    );
    expect(init.method).toBe("DELETE");
  });

  test("標記為 UI 隱藏的 refine 訊息不會顯示在聊天室", () => {
    expect(shouldDisplayChatMessage({ role: "user", content: "內部提示詞" })).toBe(true);
    expect(shouldDisplayChatMessage({
      role: "user",
      content: "內部提示詞",
      metadata_json: { ui_hidden: true },
    })).toBe(false);
    expect(shouldDisplayChatMessage({ role: "user", content: RUBRIC_POLISH_PROMPT })).toBe(false);
    expect(shouldDisplayChatMessage({ role: "user", content: RUBRIC_REASSESS_PROMPT })).toBe(false);
  });

  test("refine assistant 結果保留為一般可見 Chat 訊息", () => {
    expect(shouldDisplayChatMessage({
      role: "assistant",
      content: "重新核對後還缺少服務 Port。",
      message_type: "chat",
      metadata_json: {
        status: "needs_information",
        script_ready: false,
      },
    })).toBe(true);
  });

  test("只送出一則新訊息，不回傳 client history", async () => {
    await AiJudgeService.sendSessionMessage("class-1", "session-1", "檢查 nginx");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(
      "/api/v1/teaching-classes/class-1/judge/sessions/session-1/messages",
    );
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body)).toEqual({ content: "檢查 nginx" });
  });

  test("聊天室訊息可攜帶已解析附件 ID", async () => {
    await AiJudgeService.sendSessionMessage(
      "class-1",
      "session-1",
      "請依文件補充項目",
      4,
      { attachmentIds: ["attachment-1"] },
    );

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body)).toEqual({
      content: "請依文件補充項目",
      analysis_revision: 4,
      attachment_ids: ["attachment-1"],
    });
  });

  test("聊天室附件上傳使用 session-scoped multipart endpoint", async () => {
    const file = new File(["# requirements"], "requirements.md", { type: "text/markdown" });
    await AiJudgeService.uploadSessionAttachment("class-1", "session-1", file);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(
      "/api/v1/teaching-classes/class-1/judge/sessions/session-1/attachments",
    );
    expect(init.method).toBe("POST");
    expect(init.body).toBeInstanceOf(FormData);
    expect(init.body.get("file").name).toBe("requirements.md");
  });

  test("進頁還原未送出附件時讀取 session 的附件清單", async () => {
    fetchMock.mockResolvedValueOnce(jsonResponse([
      { id: "att-1", original_filename: "notes.md", status: "ready" },
    ]));

    const rows = await AiJudgeService.listPendingAttachments("class-1", "session-1");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(
      "/api/v1/teaching-classes/class-1/judge/sessions/session-1/attachments",
    );
    expect(init.method).toBe("GET");
    expect(rows).toEqual([
      { id: "att-1", original_filename: "notes.md", status: "ready" },
    ]);
  });

  test("AI 提案請求可攜帶目前檢查表 revision", async () => {
    await AiJudgeService.sendSessionMessage("class-1", "check-1", "補充檢查步驟", 4);

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body)).toEqual({
      content: "補充檢查步驟",
      analysis_revision: 4,
    });
  });

  test("潤飾檢查表請求會沿用目前檢查表 revision 並啟用 refine 模式", async () => {
    await AiJudgeService.sendSessionMessage(
      "class-1",
      "check-1",
      RUBRIC_POLISH_PROMPT,
      4,
      { isRefine: true },
    );

    const [, init] = fetchMock.mock.calls[0];
    expect(JSON.parse(init.body)).toEqual({
      content: RUBRIC_POLISH_PROMPT,
      analysis_revision: 4,
      is_refine: true,
    });
  });

  test("Teacher Judge 整輪等待 600 秒，逾時提示先查已保存結果", async () => {
    expect(TEACHER_JUDGE_REQUEST_TIMEOUT_MS).toBe(600_000);
    vi.useFakeTimers();
    let settled = false;
    try {
      fetchMock.mockImplementationOnce((_url, init) => new Promise((_resolve, reject) => {
        init.signal.addEventListener(
          "abort",
          () => reject(new DOMException("aborted", "AbortError")),
          { once: true },
        );
      }));

      const pending = AiJudgeService.sendSessionMessage("class-1", "check-1", "補充檢查");
      pending.catch(() => { settled = true; });

      await vi.advanceTimersByTimeAsync(15_000);
      expect(settled).toBe(false);

      await vi.advanceTimersByTimeAsync(TEACHER_JUDGE_REQUEST_TIMEOUT_MS - 15_000);
      await expect(pending).rejects.toMatchObject({
        status: 408, timeout: true, message: expect.stringContaining("已保存"),
      });
    } finally {
      vi.useRealTimers();
    }
  });

  test("重新評估提示會要求 AI 更新自動檢測支援狀態與評分計劃", () => {
    expect(RUBRIC_REASSESS_PROMPT).toContain("自動檢測支援狀態");
    expect(RUBRIC_REASSESS_PROMPT).toContain("缺少資訊");
    expect(RUBRIC_REASSESS_PROMPT).toContain("評分計劃書");
    expect(RUBRIC_REASSESS_PROMPT).toContain("不改變原始評分目標");
    expect(RUBRIC_REASSESS_PROMPT).toContain("必要的檔案或專案絕對路徑");
    expect(RUBRIC_REASSESS_PROMPT).toContain("主要情境");
    expect(RUBRIC_REASSESS_PROMPT).toContain("其他已啟用的受控能力");
  });

  test.each([RUBRIC_POLISH_PROMPT, RUBRIC_REASSESS_PROMPT])("內部提示只允許必要的絕對路徑，禁止產生 cwd", (prompt) => {
    expect(prompt).toContain("版本、服務狀態、CPU 與一般 pip 套件資訊查詢不需要檔案路徑");
    expect(prompt).toContain("collector.path 或 argv 對應參數使用絕對路徑");
    expect(prompt).toContain("後端只驗證，不會補齊或映射路徑");
    expect(prompt).toContain("不要產生 cwd 欄位，即使是 null 也不允許");
    expect(prompt).not.toContain("collector.cwd 與相對路徑即可");
    expect(prompt).not.toContain("省略 cwd 或填 null");
  });

  test("Finalizer 提示會保留老師目標並要求完整 typed 契約", () => {
    expect(RUBRIC_POLISH_PROMPT).toContain("Finalizer");
    expect(RUBRIC_POLISH_PROMPT).toContain("auto、partial 或 manual");
    expect(RUBRIC_POLISH_PROMPT).not.toContain("success_criteria");
    expect(RUBRIC_POLISH_PROMPT).toContain("fallback");
    expect(RUBRIC_POLISH_PROMPT).toContain("check_steps");
    expect(RUBRIC_POLISH_PROMPT).toContain("legacy flat/template");
    expect(RUBRIC_POLISH_PROMPT).toContain("完整 typed 轉換");
    expect(RUBRIC_POLISH_PROMPT).toContain("不要猜測或改變檢查目標");
    expect(RUBRIC_POLISH_PROMPT).toContain("視為主要情境");
  });

  test("Save/Create 使用 script set endpoint 並只傳目前檢查表 revision", async () => {
    await AiJudgeService.createSessionScriptSet("class-1", "session-1", 9);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(
      "/api/v1/teaching-classes/class-1/judge/sessions/session-1/script-sets",
    );
    expect(JSON.parse(init.body)).toEqual({ analysis_revision: 9 });
  });

  test("腳本產生 request 可超過一般 15 秒 timeout", async () => {
    vi.useFakeTimers();
    try {
      fetchMock.mockImplementationOnce((_url, init) => new Promise((resolve, reject) => {
        const timer = setTimeout(
          () => resolve(jsonResponse({ status: "reviewed" })),
          20_000,
        );
        init.signal.addEventListener(
          "abort",
          () => {
            clearTimeout(timer);
            reject(new DOMException("aborted", "AbortError"));
          },
          { once: true },
        );
      }));

      const pending = AiJudgeService.createSessionScriptSet("class-1", "session-1");
      await vi.advanceTimersByTimeAsync(20_000);

      await expect(pending).resolves.toEqual({ status: "reviewed" });
    } finally {
      vi.useRealTimers();
    }
  });

  test("無 vmid 的核查以學生識別碼呼叫專用 endpoint", async () => {
    await AiJudgeService.updateStudentReview(
      "class-1",
      "session-1",
      "run-1",
      "enrollment/1",
      { feedback: "請確認配置", decisions: {} },
    );

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(
      "/runs/run-1/students/enrollment%2F1/review",
    );
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(init.body)).toEqual({
      feedback: "請確認配置",
      decisions: {},
    });
  });

  test("刪除 session 使用 DELETE endpoint", async () => {
    fetchMock.mockResolvedValue({ ok: true, status: 204 });

    await AiJudgeService.deleteSession("class-1", "session-1");

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain(
      "/api/v1/teaching-classes/class-1/judge/sessions/session-1",
    );
    expect(init.method).toBe("DELETE");
  });
});
