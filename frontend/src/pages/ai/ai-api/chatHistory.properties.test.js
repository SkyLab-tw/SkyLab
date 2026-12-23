// @vitest-environment happy-dom
import * as fc from "fast-check";
import { afterEach, describe, expect, it } from "vitest";
import { backupChatHistory, createConversation, loadChatHistory, saveChatHistory } from "./chatHistory";

afterEach(() => localStorage.clear());

const text = fc.string({ unit: "grapheme", maxLength: 30 });
const userMessage = fc.record({ id: fc.uuid(), role: fc.constant("user"), content: text, createdAt: fc.date({ noInvalidDate: true, min: new Date(0), max: new Date(Date.UTC(2100, 0, 1)) }).map((date) => date.toISOString()) });
const assistantMessage = fc.record(
  {
    id: fc.uuid(),
    role: fc.constant("assistant"),
    content: text,
    createdAt: fc.date({ noInvalidDate: true, min: new Date(0), max: new Date(Date.UTC(2100, 0, 1)) }).map((date) => date.toISOString()),
    model: fc.string({ maxLength: 20 }),
    stopped: fc.constant(true),
  },
  { requiredKeys: ["id", "role", "content", "createdAt"] },
);
const conversation = fc.record({
  id: fc.uuid(),
  title: text,
  model: fc.string({ maxLength: 20 }),
  messages: fc.array(fc.oneof(userMessage, assistantMessage), { maxLength: 6 }),
});
const history = fc
  .uniqueArray(conversation, { maxLength: 5, selector: (item) => item.id })
  .chain((conversations) =>
    fc.record({
      conversations: fc.constant(conversations),
      activeId: conversations.length ? fc.constantFrom(...conversations.map((item) => item.id)) : fc.constant(null),
    }),
  );
const userId = fc.stringMatching(/^[a-z0-9-]{1,12}$/);

/* 存進去的物件不一定是「乾淨」的（null 原型、多餘欄位）；讀回來要是一般物件 */
const plain = (value) => JSON.parse(JSON.stringify(value));

describe("chatHistory properties", () => {
  // Regression: 4ef720b4 按停止留下的半截回覆要標「已停止」並存進本機紀錄；讀回來時要保留這個標記與模型名稱
  it("reads back exactly what was saved, including the stopped mark and model of assistant replies", async () => {
    await fc.assert(
      fc.property(userId, history, (user, saved) => {
        saveChatHistory(user, saved);
        expect(loadChatHistory(user)).toEqual(plain(saved));
      }),
    );
  });

  it("drops fields that do not belong to a message instead of carrying them along", async () => {
    await fc.assert(
      fc.property(userId, history, fc.string({ maxLength: 10 }), (user, saved, junk) => {
        const dirty = {
          ...saved,
          conversations: saved.conversations.map((item) => ({
            ...item,
            extra: junk,
            messages: item.messages.map((message) => ({ ...message, junk, ...(message.role === "user" ? { stopped: true, model: "m" } : {}) })),
          })),
        };
        saveChatHistory(user, dirty);
        const loaded = loadChatHistory(user);
        expect(loaded).toEqual(plain(saved));
      }),
    );
  });

  it("falls back to the first conversation when the saved active id is unknown", async () => {
    await fc.assert(
      fc.property(userId, history, fc.option(fc.uuid(), { nil: undefined }), (user, saved, stray) => {
        const activeId = saved.conversations.some((item) => item.id === stray) ? undefined : stray;
        saveChatHistory(user, { ...saved, activeId });
        expect(loadChatHistory(user).activeId).toBe(saved.conversations[0]?.id ?? null);
      }),
    );
  });

  it("keeps every user's history separate", async () => {
    await fc.assert(
      fc.property(userId, userId, history, history, (a, b, first, second) => {
        fc.pre(a !== b);
        saveChatHistory(a, first);
        saveChatHistory(b, second);
        expect(loadChatHistory(a)).toEqual(plain(first));
        expect(loadChatHistory(b)).toEqual(plain(second));
        localStorage.clear();
      }),
    );
  });

  /* 格式壞掉要丟錯讓呼叫端備份原文，不能默默讀成空的（下一次儲存就把它蓋掉了） */
  it("throws instead of silently dropping a message with an unknown role", async () => {
    await fc.assert(
      fc.property(userId, history, fc.string().filter((role) => role !== "user" && role !== "assistant"), (user, saved, role) => {
        const broken = plain(saved);
        const target = broken.conversations.find((item) => item.messages.length);
        fc.pre(Boolean(target));
        target.messages[0] = { ...target.messages[0], role };
        saveChatHistory(user, broken);
        expect(() => loadChatHistory(user)).toThrow();
        backupChatHistory(user);
        expect(localStorage.getItem(`campus:api-chat:v1:${user}:backup`)).toBe(JSON.stringify(broken));
      }),
      { numRuns: 50 },
    );
  });

  it("starts empty without a user or without stored data, and creates distinct new conversations", async () => {
    await fc.assert(
      fc.property(fc.constantFrom("", null, undefined), userId, fc.string({ maxLength: 10 }), (missing, user, model) => {
        expect(loadChatHistory(missing)).toEqual({ conversations: [], activeId: null });
        expect(loadChatHistory(user)).toEqual({ conversations: [], activeId: null });
        const a = createConversation(model);
        const b = createConversation(model);
        expect(a.id).not.toBe(b.id);
        expect(a).toEqual({ id: a.id, title: "", model, messages: [] });
      }),
    );
  });
});
