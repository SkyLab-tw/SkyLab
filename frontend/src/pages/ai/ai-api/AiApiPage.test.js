import { describe, expect, test } from "vitest";

import { CALL_TYPE_LABELS, CODE_LANGUAGES, buildAiProxyBaseUrl, buildApiExample, buildModelsCommand, getCredentialState, nextCredentialExpiryDelay, usageErrorDescription } from "./AiApiPage";

describe("AI API 文件", () => {
  test("從公開根網址建立可直接給 OpenAI SDK 使用的 Base URL", () => {
    expect(buildAiProxyBaseUrl("https://api.example.edu/"))
      .toBe("https://api.example.edu/api/v1/ai-proxy");
    expect(buildAiProxyBaseUrl("https://api.example.edu/api/v1"))
      .toBe("https://api.example.edu/api/v1/ai-proxy");
    expect(buildAiProxyBaseUrl("https://api.example.edu/api/v1/ai-proxy"))
      .toBe("https://api.example.edu/api/v1/ai-proxy");
  });

  test.each(CODE_LANGUAGES.map((item) => item.key))(
    "%s 範例包含實際端點與必要替換值",
    (language) => {
      const example = buildApiExample(language, "https://api.example.edu");

      expect(example).toContain("https://api.example.edu/api/v1/ai-proxy");
      expect(example).toContain("YOUR_API_KEY");
      expect(example).toContain("MODEL_NAME");
      expect(example).toContain("INPUT");
      /* 非 JavaScript 語言不能落回 JavaScript 範例（cmd 曾經這樣誤顯示） */
      if (language !== "javascript") expect(example).not.toContain('import OpenAI from');
    },
  );

  test.each(CODE_LANGUAGES.map((item) => item.key))(
    "%s 的 Chat Completions 範例打到 chat 端點，替換值一樣齊全",
    (language) => {
      const example = buildApiExample(language, "https://api.example.edu", "chat");

      expect(example).toContain("https://api.example.edu/api/v1/ai-proxy");
      expect(example).toMatch(/chat[./]completions/);
      expect(example).not.toContain("/responses");
      expect(example).toContain("YOUR_API_KEY");
      expect(example).toContain("MODEL_NAME");
      expect(example).toContain("INPUT");
      if (language !== "javascript") expect(example).not.toContain('import OpenAI from');
    },
  );

  test.each(["responses", "chat"])("CMD %s 範例用 ^ 續行且 JSON 引號已跳脫", (endpoint) => {
    const example = buildApiExample("cmd", "https://api.example.edu", endpoint);
    const lines = example.split("\n");
    expect(lines.slice(0, -1).every((line) => line.endsWith("^"))).toBe(true);
    expect(lines[0]).toContain(endpoint === "chat" ? "/chat/completions" : "/responses");
    const bodyLine = lines.at(-1).trim();
    expect(bodyLine).toMatch(/^-d "\{\\"model\\":/);
    const payload = JSON.parse(bodyLine.slice(4, -1).replace(/\\"/g, '"'));
    expect(payload).toEqual(endpoint === "chat"
      ? { model: "MODEL_NAME", messages: [{ role: "user", content: "INPUT" }] }
      : { model: "MODEL_NAME", input: "INPUT" });
  });

  test.each(["responses", "chat"])("Bash %s 範例保留 JSON 與續行語法", (endpoint) => {
    const example = buildApiExample("bash", "https://api.example.edu", endpoint);
    const [headers, body] = example.split("  -d '");
    expect(headers.split("\n").slice(0, -1).every((line) => line.endsWith("\\"))).toBe(true);
    expect(example).not.toContain("^");
    expect(body.endsWith("'")).toBe(true);
    const payload = JSON.parse(body.slice(0, -1));
    expect(payload).toEqual(endpoint === "chat"
      ? { model: "MODEL_NAME", messages: [{ role: "user", content: "INPUT" }] }
      : { model: "MODEL_NAME", input: "INPUT" });
  });

  test("查模型的指令指向 /models 並帶上金鑰", () => {
    expect(buildModelsCommand("https://api.example.edu"))
      .toBe('curl "https://api.example.edu/api/v1/ai-proxy/models" -H "Authorization: Bearer YOUR_API_KEY"');
  });
});

describe("金鑰到期判斷", () => {
  const now = new Date("2026-09-01T12:00:00Z");
  const item = { id: "exp", request_id: "req-1", created_at: "2026-09-01T00:00:00Z", expires_at: "2026-09-01T13:00:00Z", revoked_at: null };

  test("同一把金鑰依當下時間判斷：到期前使用中、到期後已過期", () => {
    expect(getCredentialState(item, [item], new Date("2026-09-01T12:59:59Z"))).toBe("active");
    expect(getCredentialState(item, [item], new Date("2026-09-01T13:00:01Z"))).toBe("expired");
  });

  test("nextCredentialExpiryDelay 取最近的未來到期時間，已過期與永不過期不排", () => {
    expect(nextCredentialExpiryDelay([
      { expires_at: "2026-09-02T12:00:00Z" },
      { expires_at: "2026-09-01T13:00:00Z" },
      { expires_at: "2026-09-01T11:00:00Z" },
      { expires_at: null },
    ], now)).toBe(3600001);
    expect(nextCredentialExpiryDelay([{ expires_at: "2026-09-01T11:00:00Z" }, { expires_at: null }], now)).toBeNull();
    expect(nextCredentialExpiryDelay([], now)).toBeNull();
  });
});

describe("AI API 用量紀錄的呼叫類型與錯誤說明", () => {
  test("呼叫類型只列後端 GENERATION_ENDPOINTS 會產生的五種，不含模板推薦的 chat／recommend", () => {
    expect(CALL_TYPE_LABELS).toEqual({
      chat_completion: "AiApiPage.callTypeChatCompletion",
      completion: "AiApiPage.callTypeCompletion",
      response: "AiApiPage.callTypeResponse",
      embedding: "AiApiPage.callTypeEmbedding",
      decision: "AiApiPage.callTypeDecision",
    });
  });

  test("已知錯誤代碼歸類成說明，upstream_http_ 帶狀態碼參數", () => {
    expect(usageErrorDescription("queue_timeout")?.key).toBe("AiApiPage.usageErrorQueueTimeout");
    expect(usageErrorDescription("queue_overloaded")?.key).toBe("AiApiPage.usageErrorServerBusy");
    expect(usageErrorDescription("generation_timeout")?.key).toBe("AiApiPage.usageErrorTimeout");
    expect(usageErrorDescription("upstream_http_429")?.key).toBe("AiApiPage.usageErrorRateLimited");
    expect(usageErrorDescription("upstream_http_502")).toEqual({
      key: "AiApiPage.usageErrorUpstreamHttp",
      params: { status: "502" },
    });
    expect(usageErrorDescription("client_disconnected")?.key).toBe("AiApiPage.usageErrorClientDisconnected");
    expect(usageErrorDescription("backend_shutdown")?.key).toBe("AiApiPage.usageErrorBackendShutdown");
    expect(usageErrorDescription("upstream_stream_error")?.key).toBe("AiApiPage.usageErrorUpstreamStream");
    expect(usageErrorDescription("invalid_json")?.key).toBe("AiApiPage.usageErrorInvalidRequest");
  });

  test("未知或空的錯誤訊息只回通用說明或 null", () => {
    expect(usageErrorDescription("free-form exception")).toEqual({
      key: "AiApiPage.usageErrorGeneric",
      generic: true,
    });
    expect(usageErrorDescription("")).toBeNull();
    expect(usageErrorDescription(null)).toBeNull();
  });
});
