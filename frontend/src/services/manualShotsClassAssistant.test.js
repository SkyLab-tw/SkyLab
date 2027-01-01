/**
 * 手冊截圖共用 mock（website/scripts/manual-shots/mocks/class.mjs）的 AI 助手端點。
 *
 * 後端 POST /api/v1/ai/assistant/chat 已改成 Server-Sent Events，前端只認
 * event: final 的事件；共用 mock 若還回一般 JSON，面板就會顯示
 * 「Assistant stream ended without a response」。這裡直接載入共用 mock，
 * 驗證 handler 回的是可被前端 SSE 解析器讀到的 final 事件。
 */
import { describe, expect, test } from "vitest";
import { createMock } from "../../../website/scripts/manual-shots/lib/mock.mjs";
import { installClasses } from "../../../website/scripts/manual-shots/mocks/class.mjs";
import { parseEventBlock } from "./eventStream";

function assistantResponse(lang, { aiAnswer } = {}) {
  const m = createMock(lang);
  installClasses(m);
  if (aiAnswer !== undefined) m.state.aiAnswer = aiAnswer;
  const hit = m.match("POST", "/api/v1/ai/assistant/chat");
  expect(hit).not.toBeNull();
  return hit.handler({ mt: hit.mt, body: {}, query: {}, headers: {}, method: "POST", state: m.state });
}

describe("manual-shots class mock AI assistant", () => {
  test("以 text/event-stream 回傳一個 final 事件，內容是完整的助手回應", () => {
    const res = assistantResponse("zh-TW");

    expect(res.__body).toBeUndefined();
    expect(res.__contentType).toBe("text/event-stream");
    expect(typeof res.__text).toBe("string");

    const parsed = parseEventBlock(res.__text);
    expect(parsed.event).toBe("final");
    expect(parsed.data).toMatchObject({
      request_id: "mock-assistant-1",
      pages: [],
      flow: null,
      plan: null,
      spotlight: null,
      choices: [],
      degraded: false,
    });
    expect(parsed.data.reply).toContain("你目前在第 5 步");
  });

  test("英文介面回英文預設回答，st.aiAnswer 可覆寫回答內容", () => {
    expect(parseEventBlock(assistantResponse("en").__text).data.reply).toContain("You are on step 5");

    const custom = parseEventBlock(assistantResponse("zh-TW", { aiAnswer: "自訂回答" }).__text);
    expect(custom.event).toBe("final");
    expect(custom.data.reply).toBe("自訂回答");
  });
});
