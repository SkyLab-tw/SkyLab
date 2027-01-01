// @vitest-environment happy-dom
import * as fc from "fast-check";
import { afterEach, describe, expect, it, vi } from "vitest";
import { backupChatHistory, clearChatHistoryBackup, createConversation, loadChatHistory, saveChatHistory } from "./chatHistory";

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

  it("keeps the answerOnly mark of assistant replies so the answer is not cut again after reload", () => {
    const user = "answer-only-user";
    saveChatHistory(user, {
      conversations: [{
        id: "chat-1", title: "第一段", model: "NVIDIA-Nemotron-Nano-9B-v2-FP8",
        messages: [
          { id: "m1", role: "user", content: "問題", createdAt: "2026-09-26T00:00:00Z" },
          { id: "m2", role: "assistant", content: "說明：標籤 `</think>` 之後才是答案", model: "NVIDIA-Nemotron-Nano-9B-v2-FP8", createdAt: "2026-09-26T00:01:00Z", answerOnly: true },
          { id: "m3", role: "assistant", content: "舊推理</think>舊答案", model: "NVIDIA-Nemotron-Nano-9B-v2-FP8", createdAt: "2026-09-26T00:02:00Z" },
        ],
      }],
      activeId: "chat-1",
    });
    const loaded = loadChatHistory(user);
    expect(loaded.conversations[0].messages[1].answerOnly).toBe(true);
    expect(loaded.conversations[0].messages[1].content).toBe("說明：標籤 `</think>` 之後才是答案");
    // 沒有標記的舊紀錄不應憑空多出 answerOnly
    expect(loaded.conversations[0].messages[0]).not.toHaveProperty("answerOnly");
    expect(loaded.conversations[0].messages[2]).not.toHaveProperty("answerOnly");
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

  it("removes the backup when saving an empty history, but keeps it for other saves", () => {
    const user = "backup-user";
    const backupKey = `campus:api-chat:v1:${user}:backup`;
    const conversation = {
      id: "chat-1", title: "第一段", model: "model-a",
      messages: [{ id: "m1", role: "user", content: "問題", createdAt: "2026-09-26T00:00:00Z" }],
    };
    localStorage.setItem(`campus:api-chat:v1:${user}`, "{損壞的紀錄");
    backupChatHistory(user);
    expect(localStorage.getItem(backupKey)).toBe("{損壞的紀錄");

    // 損壞紀錄之後存下新對話：備份要留著
    saveChatHistory(user, { conversations: [conversation], activeId: "chat-1" });
    expect(localStorage.getItem(backupKey)).toBe("{損壞的紀錄");

    // 把對話全部刪掉（存檔變成空清單）時，備份也要一併移除
    saveChatHistory(user, { conversations: [], activeId: null });
    expect(localStorage.getItem(backupKey)).toBeNull();
    expect(loadChatHistory(user)).toEqual({ conversations: [], activeId: null });
  });

  it("removes the backup when a save drops a previously stored conversation", () => {
    const user = "delete-one-user";
    const backupKey = `campus:api-chat:v1:${user}:backup`;
    const first = {
      id: "chat-1", title: "第一段", model: "model-a",
      messages: [{ id: "m1", role: "user", content: "問題一", createdAt: "2026-09-26T00:00:00Z" }],
    };
    const second = {
      id: "chat-2", title: "第二段", model: "model-a",
      messages: [{ id: "m2", role: "user", content: "問題二", createdAt: "2026-09-26T00:00:00Z" }],
    };
    saveChatHistory(user, { conversations: [first, second], activeId: "chat-1" });
    localStorage.setItem(backupKey, "{損壞的紀錄");

    // 刪掉一段、還留著另一段時，備份也要清掉
    saveChatHistory(user, { conversations: [second], activeId: "chat-2" });
    expect(localStorage.getItem(backupKey)).toBeNull();
    expect(loadChatHistory(user).conversations.map((item) => item.id)).toEqual(["chat-2"]);
  });

  it("keeps the backup when a save only adds or changes a conversation", () => {
    const user = "keep-backup-user";
    const backupKey = `campus:api-chat:v1:${user}:backup`;
    const first = {
      id: "chat-1", title: "第一段", model: "model-a",
      messages: [{ id: "m1", role: "user", content: "問題", createdAt: "2026-09-26T00:00:00Z" }],
    };
    saveChatHistory(user, { conversations: [first], activeId: "chat-1" });
    localStorage.setItem(backupKey, "{損壞的紀錄");

    saveChatHistory(user, {
      conversations: [{ ...first, messages: [...first.messages, { id: "m2", role: "assistant", content: "回答", createdAt: "2026-09-26T00:01:00Z" }] }],
      activeId: "chat-1",
    });
    expect(localStorage.getItem(backupKey)).toBe("{損壞的紀錄");
  });

  it("clearChatHistoryBackup removes only the backup and tolerates missing keys", () => {
    const user = "clear-backup-user";
    const mainKey = `campus:api-chat:v1:${user}`;
    localStorage.setItem(mainKey, "主紀錄");
    localStorage.setItem(`${mainKey}:backup`, "備份");
    clearChatHistoryBackup(user);
    expect(localStorage.getItem(`${mainKey}:backup`)).toBeNull();
    expect(localStorage.getItem(mainKey)).toBe("主紀錄");
    expect(() => clearChatHistoryBackup(user)).not.toThrow();
    expect(() => clearChatHistoryBackup("")).not.toThrow();
  });

  it("keeps the backup when writing the new history fails", () => {
    const user = "quota-user";
    const actualStorage = localStorage;
    const backupKey = `campus:api-chat:v1:${user}:backup`;
    localStorage.setItem(`campus:api-chat:v1:${user}`, "{損壞的紀錄");
    backupChatHistory(user);
    vi.stubGlobal("localStorage", {
      getItem: actualStorage.getItem.bind(actualStorage),
      setItem: () => { throw new DOMException("Full", "QuotaExceededError"); },
      removeItem: actualStorage.removeItem.bind(actualStorage),
      clear: actualStorage.clear.bind(actualStorage),
    });
    try {
      expect(() => saveChatHistory(user, { conversations: [], activeId: null })).toThrow();
      expect(actualStorage.getItem(backupKey)).toBe("{損壞的紀錄");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("creates a valid UUID v4 conversation id when crypto.randomUUID is unavailable over plain http", () => {
    const realCrypto = globalThis.crypto;
    vi.stubGlobal("crypto", { getRandomValues: (bytes) => realCrypto.getRandomValues(bytes) });
    try {
      const uuidV4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
      const a = createConversation("model-a");
      const b = createConversation("model-a");
      expect(a.id).toMatch(uuidV4);
      expect(b.id).toMatch(uuidV4);
      expect(a.id).not.toBe(b.id);
    } finally {
      vi.unstubAllGlobals();
    }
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
