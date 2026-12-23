// @vitest-environment happy-dom
import * as fc from "fast-check";
import { beforeEach, describe, expect, it } from "vitest";
import {
  MAX_STORED_MESSAGES,
  clearAssistantChats,
  loadAssistantChat,
  saveAssistantChat,
} from "./assistantChatStorage";

const PREFIX = "skylab:ai-assistant:chat:";

beforeEach(() => {
  sessionStorage.clear();
});

/* 一則訊息：角色、內容，回答可能帶頁面按鈕這類可以存成 JSON 的附加資料 */
const messageArb = fc.record(
  {
    role: fc.constantFrom("user", "assistant"),
    content: fc.string({ unit: "binary", maxLength: 20 }),
    pages: fc.array(fc.record({ title: fc.string({ maxLength: 6 }), path: fc.constantFrom("/firewall", "/my-resources") }), { maxLength: 2 }),
  },
  { requiredKeys: ["role", "content"] },
);
const messagesArb = fc.array(messageArb, { maxLength: 60 });
const userIdArb = fc.oneof(fc.uuid(), fc.integer({ min: 1, max: 1e6 }), fc.string({ minLength: 1, maxLength: 10 }));

const allStorage = () => Object.fromEntries(
  Array.from({ length: sessionStorage.length }, (_, i) => sessionStorage.key(i)).map((key) => [key, sessionStorage.getItem(key)]),
);

describe("assistant chat storage properties", () => {
  it("loads back the most recent messages that were saved, and the planned flag", async () => {
    await fc.assert(
      fc.property(userIdArb, messagesArb, fc.anything(), (userId, messages, planned) => {
        sessionStorage.clear();
        saveAssistantChat(userId, { messages, planned });
        const loaded = loadAssistantChat(userId);
        expect(loaded.messages).toEqual(messages.slice(-MAX_STORED_MESSAGES));
        expect(loaded.planned).toBe(messages.length ? Boolean(planned) : false);
        /* 空對話不留空殼 */
        expect(sessionStorage.length).toBe(messages.length ? 1 : 0);
      }),
    );
  });

  it("is idempotent: saving what was loaded changes nothing", async () => {
    await fc.assert(
      fc.property(userIdArb, messagesArb, fc.boolean(), (userId, messages, planned) => {
        sessionStorage.clear();
        saveAssistantChat(userId, { messages, planned });
        const first = loadAssistantChat(userId);
        saveAssistantChat(userId, first);
        expect(loadAssistantChat(userId)).toEqual(first);
      }),
    );
  });

  it("keeps each user's conversation apart", async () => {
    await fc.assert(
      fc.property(userIdArb, userIdArb, messagesArb, messagesArb, (a, b, first, second) => {
        if (String(a) === String(b)) return;
        sessionStorage.clear();
        saveAssistantChat(a, { messages: first });
        saveAssistantChat(b, { messages: second });
        expect(loadAssistantChat(a).messages).toEqual(first.slice(-MAX_STORED_MESSAGES));
        expect(loadAssistantChat(b).messages).toEqual(second.slice(-MAX_STORED_MESSAGES));
      }),
    );
  });

  it("never throws on whatever is stored under the key and only returns well-formed messages", async () => {
    const stored = fc.oneof(
      fc.string({ unit: "binary", maxLength: 40 }),
      fc.jsonValue().map((value) => JSON.stringify(value)),
      fc.record({
        v: fc.constantFrom(1, 0, "1", undefined),
        messages: fc.array(fc.oneof(messageArb, fc.jsonValue()), { maxLength: 50 }),
        planned: fc.jsonValue(),
      }).map((value) => JSON.stringify(value)),
    );
    await fc.assert(
      fc.property(userIdArb, stored, (userId, raw) => {
        sessionStorage.clear();
        sessionStorage.setItem(`${PREFIX}${userId}`, raw);
        const loaded = loadAssistantChat(userId);
        expect(typeof loaded.planned).toBe("boolean");
        expect(loaded.messages.length).toBeLessThanOrEqual(MAX_STORED_MESSAGES);
        for (const message of loaded.messages) {
          expect(["user", "assistant"]).toContain(message.role);
          expect(typeof message.content).toBe("string");
        }
      }),
    );
  });

  it("does nothing without a user id", async () => {
    await fc.assert(
      fc.property(fc.constantFrom(null, undefined, ""), messagesArb, (userId, messages) => {
        sessionStorage.clear();
        sessionStorage.setItem("skylab:other", "keep");
        saveAssistantChat(userId, { messages });
        expect(allStorage()).toEqual({ "skylab:other": "keep" });
        expect(loadAssistantChat(userId)).toEqual({ messages: [], planned: false });
      }),
    );
  });

  it("clears every assistant conversation and leaves every other key as it was", async () => {
    await fc.assert(
      fc.property(
        /* happy-dom 的 Storage 存不進 "__proto__" 這個 key（瀏覽器可以），測試環境的限制，排除 */
        fc.dictionary(fc.string({ maxLength: 12 }).filter((key) => key !== "__proto__"), fc.string({ maxLength: 8 }), { maxKeys: 6 }),
        fc.uniqueArray(userIdArb, { maxLength: 5, selector: String }),
        (others, users) => {
          sessionStorage.clear();
          Object.entries(others).forEach(([key, value]) => sessionStorage.setItem(key, value));
          users.forEach((user) => saveAssistantChat(user, { messages: [{ role: "user", content: "hi" }] }));
          clearAssistantChats();
          const expected = Object.fromEntries(Object.entries(others).filter(([key]) => !key.startsWith(PREFIX)));
          expect(allStorage()).toEqual(expected);
        },
      ),
    );
  });
});
