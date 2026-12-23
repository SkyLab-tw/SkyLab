import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  applyStreamEvent,
  cardNote,
  chatErrorKey,
  environmentStepPath,
  historyForAssistant,
  intakeFactsPayload,
  planErrorKey,
  planRequestMessages,
  recentMessages,
  streamStatusKey,
} from "./taskState";

const FACT_KEYS = ["purpose", "gpu", "display", "duration"];
/* 後端一次最多收 50 則、32K 字 */
const BACKEND_MAX_MESSAGES = 50;
const BACKEND_MAX_CHARS = 32 * 1024;

const content = fc.oneof(
  fc.string({ maxLength: 40 }),
  fc.string({ unit: "grapheme", maxLength: 200 }),
  fc.nat({ max: 60_000 }).map((size) => "長".repeat(size)),
);
const message = fc.record({ role: fc.constantFrom("user", "assistant"), content });
const history = fc.array(message, { maxLength: 70 });
const factValue = fc.oneof(fc.constant(undefined), fc.constant(""), fc.string({ maxLength: 30 }), fc.nat({ max: 5_000 }).map((n) => "需".repeat(n)));
const facts = fc.record({
  purpose: factValue,
  gpu: factValue,
  display: factValue,
  duration: factValue,
  inferred: fc.option(fc.subarray([...FACT_KEYS, "bogus", "os"]), { nil: undefined }),
});

const totalChars = (messages) => messages.reduce((sum, item) => sum + String(item.content).length, 0);

describe("recentMessages properties", () => {
  // Regression: 5ea4cbf7 最新一則本身超長時原本整則送出，後端 400、重按幾次都一樣
  // Regression: c25c51f3 長對話整段送出撞到 50 則／32K 字上限
  it("stays within the message and character budget for any history", async () => {
    await fc.assert(
      fc.property(history, fc.integer({ min: 1, max: 20 }), fc.integer({ min: 1, max: 20_000 }), (list, maxMessages, maxChars) => {
        const kept = recentMessages(list, { maxMessages, maxChars });
        expect(kept.length).toBeLessThanOrEqual(maxMessages);
        expect(totalChars(kept)).toBeLessThanOrEqual(maxChars);
        // 有對話就至少留下最新的一則（超長就截斷）
        if (list.length) {
          expect(kept.length).toBeGreaterThanOrEqual(1);
          expect(String(list.at(-1).content).startsWith(kept.at(-1).content)).toBe(true);
        }
      }),
    );
  });

  it("keeps a contiguous, unmodified tail of the conversation (only the newest may be cut)", async () => {
    await fc.assert(
      fc.property(history, (list) => {
        const kept = recentMessages(list);
        const tail = list.slice(list.length - kept.length);
        kept.forEach((item, index) => {
          if (kept.length === 1 && item.content !== tail[0].content) {
            expect(item.content).toHaveLength(12_000);
          } else {
            expect(item).toBe(tail[index]);
          }
        });
      }),
    );
  });

  it("does not modify the history it was given", async () => {
    await fc.assert(
      fc.property(history, (list) => {
        const before = JSON.stringify(list);
        recentMessages(list);
        planRequestMessages(list, { purpose: "x" });
        expect(JSON.stringify(list)).toBe(before);
      }),
      { numRuns: 30 },
    );
  });

  /* 截斷是照 UTF-16 長度切，貼上的內容有表情符號時可能切在代理對中間，留下單獨的半個字元。
     這不是註解寫明的規則，是「截斷後仍是合法文字」的隱含前提；後端收到後會怎樣沒有實測 */
  // 已知不符：最新一則是 11999 個 "a" 加一個 "😀" 時，截斷結果結尾是單獨的高位代理
  it.fails("never cuts a surrogate pair in half when truncating the newest message", async () => {
    await fc.assert(
      fc.property(fc.nat({ max: 20 }), fc.string({ unit: "grapheme", minLength: 1, maxLength: 20 }), (pad, tail) => {
        const text = "a".repeat(12_000 - pad) + tail + "a".repeat(20);
        const [kept] = recentMessages([{ role: "user", content: text }]);
        expect(kept.content).not.toMatch(/[\uD800-\uDBFF]$/);
      }),
    );
  });
});

describe("planRequestMessages properties", () => {
  // Regression: 5ea4cbf7 整包規劃請求要穩定低於後端 32K 字
  it("always fits the backend's 50-message / 32K-character limit", async () => {
    await fc.assert(
      fc.property(history, facts, (list, given) => {
        const messages = planRequestMessages(list, given);
        expect(messages.length).toBeLessThanOrEqual(BACKEND_MAX_MESSAGES);
        expect(totalChars(messages)).toBeLessThan(BACKEND_MAX_CHARS);
      }),
    );
  });

  it("appends one requirements message exactly when some fact is known, marking inferred ones as adjustable", async () => {
    await fc.assert(
      fc.property(history, facts, (list, given) => {
        const messages = planRequestMessages(list, given);
        const recent = recentMessages(list);
        const known = FACT_KEYS.filter((key) => given[key]);
        if (!known.length) {
          expect(messages).toEqual(recent);
          return;
        }
        expect(messages.slice(0, -1)).toEqual(recent);
        const last = messages.at(-1);
        expect(last.role).toBe("user");
        expect(last.content.split("\n").slice(1)).toHaveLength(known.length);
        expect((last.content.match(/建議預設，可調整/g) ?? []).length).toBe(known.filter((key) => given.inferred?.includes(key)).length);
      }),
    );
  });
});

describe("intakeFactsPayload properties", () => {
  // Regression: c25c51f3 配置題的答案以結構化欄位送出；推斷清單只能是這四格
  it("sends exactly the four fact slots plus a filtered inferred list, or null when nothing is known", async () => {
    await fc.assert(
      fc.property(fc.option(facts, { nil: null }), (given) => {
        const payload = intakeFactsPayload(given);
        if (!given || !FACT_KEYS.some((key) => given[key])) {
          expect(payload).toBeNull();
          return;
        }
        expect(Object.keys(payload).sort()).toEqual([...FACT_KEYS, "inferred"].sort());
        for (const key of FACT_KEYS) expect(payload[key]).toBe(given[key] ? String(given[key]) : null);
        for (const key of payload.inferred) expect(FACT_KEYS).toContain(key);
      }),
    );
  });
});

describe("streaming state properties", () => {
  const event = fc.oneof(
    fc.record({ type: fc.constant("delta"), text: fc.option(fc.string({ maxLength: 8 }), { nil: undefined }) }),
    fc.constant({ type: "reset" }),
    fc.record({ type: fc.constant("status"), tool: fc.option(fc.constantFrom("read_help", "get_my_requests", "show_pages"), { nil: undefined }) }),
    fc.constantFrom({ type: "final" }, { type: "error" }, undefined, null),
  );

  it("shows the deltas since the last reset and the most recent tool", async () => {
    await fc.assert(
      fc.property(fc.array(event, { minLength: 1, maxLength: 30 }), (events) => {
        const state = events.reduce(applyStreamEvent, null);
        const lastReset = events.map((item) => item?.type).lastIndexOf("reset");
        const text = events.slice(lastReset + 1).filter((item) => item?.type === "delta").map((item) => String(item.text ?? "")).join("");
        const statuses = events.filter((item) => item?.type === "status");
        expect(state).toEqual({ text, tool: statuses.length ? statuses.at(-1).tool ?? null : null });
      }),
    );
  });

  /* 等待時那一行字：認得的工具有自己的說法，其他工具用通用的 */
  it("gives every named tool a status key", async () => {
    await fc.assert(
      fc.property(fc.stringMatching(/^[a-z][a-z_]{0,15}$/).filter((tool) => !["constructor"].includes(tool)), (tool) => {
        expect(streamStatusKey(tool)).toMatch(/^AiFloatingChat\.status[A-Za-z]+$/);
      }),
    );
  });

  /* STREAM_STATUS_KEYS 是一般物件，工具名稱剛好是 Object.prototype 上的名字時查到內建函式，不會退回通用說法 */
  // 修正前的反例：streamStatusKey("constructor") 回傳 Object 建構函式而不是字串
  it("falls back to the generic status for any unknown tool name", async () => {
    await fc.assert(
      fc.property(fc.constantFrom("constructor", "toString", "valueOf", "hasOwnProperty", "__proto__"), (tool) => {
        expect(streamStatusKey(tool)).toBe("AiFloatingChat.statusWriting");
      }),
    );
  });
});

describe("history and error properties", () => {
  it("drops locally generated messages and keeps the rest in order with their card notes", async () => {
    const shown = fc.record({
      role: fc.constantFrom("user", "assistant"),
      content: fc.string({ maxLength: 20 }),
      note: fc.option(fc.string({ minLength: 1, maxLength: 20 }), { nil: undefined }),
      omit: fc.option(fc.boolean(), { nil: undefined }),
    });
    await fc.assert(
      fc.property(fc.array(shown, { maxLength: 15 }), (messages) => {
        const sent = historyForAssistant(messages);
        const kept = messages.filter((item) => !item.omit);
        expect(sent).toHaveLength(kept.length);
        sent.forEach((item, index) => {
          expect(Object.keys(item).sort()).toEqual(["content", "role"]);
          expect(item.role).toBe(kept[index].role);
          expect(item.content.startsWith(kept[index].content)).toBe(true);
          if (kept[index].note) expect(item.content.endsWith(`\n${kept[index].note}`)).toBe(true);
        });
      }),
    );
  });

  it("writes a card note only when cards were attached, naming every page and step", async () => {
    const title = fc.stringMatching(/^[A-Za-z一-龥]{1,6}$/);
    await fc.assert(
      fc.property(fc.array(fc.record({ title }), { maxLength: 4 }), fc.option(fc.record({ title, steps: fc.array(fc.record({ title }), { maxLength: 4 }) }), { nil: null }), (pages, flow) => {
        const note = cardNote({ pages, flow });
        const attached = pages.length > 0 || Boolean(flow?.steps?.length);
        expect(note === "").toBe(!attached);
        for (const page of pages) expect(note).toContain(page.title);
        if (flow?.steps?.length) for (const item of flow.steps) expect(note).toContain(item.title);
      }),
    );
  });

  it("maps any error to one of the documented messages, timeouts first", async () => {
    const error = fc.option(
      fc.record({ status: fc.option(fc.oneof(fc.constantFrom(400, 408, 413, 422, 429, 500, 502, 503), fc.integer({ min: 100, max: 599 })), { nil: undefined }), timeout: fc.option(fc.boolean(), { nil: undefined }) }, { requiredKeys: [] }),
      { nil: undefined },
    );
    await fc.assert(
      fc.property(error, (err) => {
        const plan = planErrorKey(err);
        const chat = chatErrorKey(err);
        expect(["AiFloatingChat.planTimedOut", "AiFloatingChat.planRateLimited", "AiFloatingChat.planTooLong", "AiFloatingChat.planFailed"]).toContain(plan);
        expect(["AiFloatingChat.chatTimedOut", "AiFloatingChat.chatRateLimited", "AiFloatingChat.chatTooLong", "AiFloatingChat.genericErrorFallback"]).toContain(chat);
        if (err?.timeout) {
          expect(plan).toBe("AiFloatingChat.planTimedOut");
          expect(chat).toBe("AiFloatingChat.chatTimedOut");
        }
      }),
    );
  });
});

describe("environmentStepPath properties", () => {
  const envId = fc.stringMatching(/^[A-Za-z0-9_-]{1,12}$/);
  const paramName = fc.stringMatching(/^[a-z]{1,8}$/).filter((name) => name !== "tab");
  const paramValue = fc.string({ unit: "grapheme", maxLength: 12 });
  const queryOf = (entries) => new URLSearchParams(entries).toString();

  // Regression: 7eff6f11 流程步驟只換編輯頁的分頁：要留在原本的環境、保留回到班級的網址
  it("only switches the tab of the environment being edited and keeps every other query parameter", async () => {
    await fc.assert(
      fc.property(envId, fc.array(fc.tuple(paramName, paramValue), { maxLength: 4 }), fc.constantFrom("basic", "machines", "other"), fc.option(fc.string(), { nil: undefined }), (id, entries, tab, resume) => {
        const unique = [...new Map(entries).entries()];
        const current = `/course-template-management/${id}${unique.length ? `?${queryOf(unique)}` : ""}`;
        const target = environmentStepPath(current, resume, tab);
        const [pathname, search] = target.split("?");
        const params = new URLSearchParams(search);
        expect(pathname).toBe(`/course-template-management/${id}`);
        expect(params.get("tab")).toBe(tab === "machines" ? "machines" : "basic");
        for (const [name, value] of unique) expect(params.get(name)).toBe(value);
      }),
    );
  });

  it("returns to the class being set up with its id intact, whatever characters the id has", async () => {
    await fc.assert(
      fc.property(fc.string({ unit: "grapheme", minLength: 1, maxLength: 12 }), fc.constantFrom("basic", "machines"), (classId, tab) => {
        const current = `/class-setup?${new URLSearchParams({ classId, step: "2" })}`;
        const target = environmentStepPath(current, undefined, tab);
        const [pathname, search] = target.split("?");
        expect(pathname).toBe("/course-template-management/new");
        const back = new URLSearchParams(search).get("returnTo");
        const [backPath, backSearch] = back.split("?");
        expect(backPath).toBe("/class-setup");
        expect(new URLSearchParams(backSearch).get("classId")).toBe(classId);
        expect(new URLSearchParams(backSearch).get("step")).toBe("3");
      }),
    );
  });
});
