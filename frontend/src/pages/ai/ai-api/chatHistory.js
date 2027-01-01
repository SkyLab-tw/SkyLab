import { randomUuid } from "../../../utils/randomUuid";

function storageKey(userId) {
  return `campus:api-chat:v1:${userId}`;
}

function backupStorageKey(userId) {
  return `${storageKey(userId)}:backup`;
}

export function createConversation(model = "") {
  return { id: randomUuid(), title: "", model, messages: [] };
}

export function loadChatHistory(userId) {
  if (!userId) return { conversations: [], activeId: null };
  const raw = localStorage.getItem(storageKey(userId));
  if (!raw) return { conversations: [], activeId: null };
  const data = JSON.parse(raw);
  if (!Array.isArray(data?.conversations)) throw new Error("Invalid chat history");
  const conversations = data.conversations.map((conversation) => {
    if (typeof conversation?.id !== "string" || typeof conversation.title !== "string"
      || typeof conversation.model !== "string" || !Array.isArray(conversation.messages)) {
      throw new Error("Invalid conversation");
    }
    return {
      id: conversation.id, title: conversation.title, model: conversation.model,
      messages: conversation.messages.map((message) => {
        if (typeof message?.id !== "string" || !["user", "assistant"].includes(message.role)
          || typeof message.content !== "string" || typeof message.createdAt !== "string") {
          throw new Error("Invalid message");
        }
        return {
          id: message.id, role: message.role, content: message.content, createdAt: message.createdAt,
          ...(message.role === "assistant" && typeof message.model === "string" ? { model: message.model } : {}),
          // 按停止留下的半截回覆
          ...(message.role === "assistant" && message.stopped === true ? { stopped: true } : {}),
          // content 已去除推理：重新整理後仍不可再切一次
          ...(message.role === "assistant" && message.answerOnly === true ? { answerOnly: true } : {}),
        };
      }),
    };
  });
  return { conversations, activeId: conversations.some((item) => item.id === data.activeId) ? data.activeId : conversations[0]?.id ?? null };
}

/* 本機紀錄格式壞掉讀不出來時，把原文另存一份再重新開始；下一次儲存才不會把它直接蓋掉 */
export function backupChatHistory(userId) {
  if (!userId) return;
  const raw = localStorage.getItem(storageKey(userId));
  if (raw) localStorage.setItem(backupStorageKey(userId), raw);
}

/* 備份是損壞紀錄的原文，使用者刪掉對話後備份也要清掉，否則刪掉的對話還留在瀏覽器裡 */
export function clearChatHistoryBackup(userId) {
  if (!userId) return;
  localStorage.removeItem(backupStorageKey(userId));
}

/* 存檔前先記下原本的對話 id，寫入成功後才能分辨這次存檔是不是刪掉了對話。
   原本的內容讀不出來（例如剛備份過的損壞紀錄）時回傳 null，不影響這次存檔 */
function storedConversationIds(userId) {
  const raw = localStorage.getItem(storageKey(userId));
  if (!raw) return null;
  let data;
  try {
    data = JSON.parse(raw);
  } catch {
    return null;
  }
  if (!Array.isArray(data?.conversations)) return null;
  return new Set(data.conversations.filter((item) => typeof item?.id === "string").map((item) => item.id));
}

export function saveChatHistory(userId, history) {
  if (!userId) return;
  const previousIds = storedConversationIds(userId);
  localStorage.setItem(storageKey(userId), JSON.stringify(history));
  if (Array.isArray(history?.conversations)) {
    const currentIds = new Set(
      history.conversations.filter((item) => typeof item?.id === "string").map((item) => item.id),
    );
    const removedConversation = history.conversations.length === 0
      || (previousIds !== null && [...previousIds].some((id) => !currentIds.has(id)));
    if (removedConversation) clearChatHistoryBackup(userId);
  }
}
