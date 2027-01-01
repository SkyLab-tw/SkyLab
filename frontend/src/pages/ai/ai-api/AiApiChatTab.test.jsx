// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import AiApiChatTab from "./AiApiChatTab";
import { loadChatHistory, saveChatHistory } from "./chatHistory";

const mocks = vi.hoisted(() => ({
  userId: "user-a", listModels: vi.fn(), chat: vi.fn(), confirm: vi.fn(), getCredential: vi.fn(),
  credentials: [{ id: "cred-a", api_key_name: "專案金鑰", api_key_prefix: "ccai_a" }],
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: mocks.userId } }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../services/aiApiChat", async (importOriginal) => ({
  ...await importOriginal(),
  AiApiChatService: { listModels: mocks.listModels, chat: mocks.chat },
}));
vi.mock("../../../services/aiApi", () => ({ AiApiService: { getCredential: mocks.getCredential } }));
vi.mock("react-i18next", async (importOriginal) => ({ ...await importOriginal(), useTranslation: () => ({ t: (key) => key }) }));

let host, root, client;
beforeEach(() => {
  vi.resetAllMocks();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  localStorage.clear();
  mocks.userId = "user-a";
  mocks.credentials = [{ id: "cred-a", api_key_name: "專案金鑰", api_key_prefix: "ccai_a" }];
  mocks.getCredential.mockImplementation(async (id) => ({ id, api_key: `secret-${id}` }));
  mocks.listModels.mockResolvedValue(["model-a", "model-b"]);
  mocks.chat.mockResolvedValue("模型回覆");
  mocks.confirm.mockResolvedValue(true);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

/* 先取完整金鑰、再用它查模型，兩段查詢各要等一輪 TanStack Query 的通知（setTimeout 0） */
async function settle() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}
async function render() {
  await act(async () => root.render(withQueryClient(<AiApiChatTab credentials={mocks.credentials} />, client)));
  await settle();
}
async function draft(text) {
  const input = host.querySelector("textarea");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(input, text);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
async function send(text) {
  await draft(text);
  await act(async () => host.querySelector("textarea").closest("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
}
async function emitStorageEvent() {
  const event = new Event("storage");
  Object.defineProperty(event, "key", { value: "campus:api-chat:v1:user-a" });
  Object.defineProperty(event, "newValue", { value: localStorage.getItem("campus:api-chat:v1:user-a") });
  await act(async () => window.dispatchEvent(event));
}

test("切換模型保留上下文；重新掛載恢復對話並依使用者隔離", async () => {
  await render();
  await send("第一句");
  const select = host.querySelector("select");
  await act(async () => { select.value = "model-b"; select.dispatchEvent(new Event("change", { bubbles: true })); });
  await send("第二句");
  expect(mocks.chat.mock.calls[1][0]).toBe("model-b");
  expect(mocks.chat.mock.calls[1][1].map(({ role, content }) => ({ role, content }))).toEqual([
    { role: "user", content: "第一句" }, { role: "assistant", content: "模型回覆" }, { role: "user", content: "第二句" },
  ]);
  expect(loadChatHistory("user-a").conversations[0].messages).toHaveLength(4);
  expect(loadChatHistory("user-b").conversations).toEqual([]);
  await act(async () => root.unmount());
  root = createRoot(host);
  await render();
  expect(host.querySelector('[role="log"]').textContent).toContain("第二句");
  expect(host.querySelector("select").value).toBe("model-b");
  mocks.userId = "user-b";
  await render();
  expect(host.querySelector('[role="log"]').textContent).not.toContain("第一句");
});

test("服務未啟動時保留本機紀錄，按重試載入模型後可送出", async () => {
  saveChatHistory("user-a", { activeId: "existing", conversations: [{ id: "existing", title: "舊對話", model: "model-a", messages: [
    { id: "1", role: "user", content: "保留我的紀錄", createdAt: "2026-09-26T00:00:00Z" },
  ] }] });
  mocks.listModels.mockRejectedValueOnce({ status: 503 });
  await render();
  expect(host.querySelector('[role="alert"] span').textContent).toBe("AiApiChat.unavailable");
  expect(host.querySelector('[role="log"]').textContent).toContain("保留我的紀錄");
  await draft("新訊息");
  expect(host.querySelector('[type="submit"]').disabled).toBe(true);
  // 沒有常駐的「重新載入模型」，錯誤訊息旁才有重試
  expect(host.textContent).not.toContain("AiApiChat.reloadModels");
  await act(async () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.retry")).click());
  await settle();
  expect(mocks.listModels).toHaveBeenCalledTimes(2);
  expect(host.querySelector('[type="submit"]').disabled).toBe(false);
});

test("既有對話只顯示 think 結束後的最終答案", async () => {
  saveChatHistory("user-a", { activeId: "existing", conversations: [{
    id: "existing", title: "舊對話", model: "NVIDIA-Nemotron-Nano-9B-v2-FP8", messages: [
      { id: "1", role: "assistant", content: "不應顯示的推理</think>\n**可見答案**", model: "NVIDIA-Nemotron-Nano-9B-v2-FP8", createdAt: "2026-09-26T00:00:00Z" },
    ],
  }] });
  await render();
  expect(host.querySelector('[role="log"]').textContent).not.toContain("不應顯示的推理");
  expect(host.querySelector('[role="log"]').textContent).toContain("可見答案");
});

test("生成失敗保留輸入，重試不會重複保存使用者訊息", async () => {
  await render();
  mocks.chat.mockRejectedValueOnce({ status: 429 });
  await send("再試一次");
  expect(host.querySelector('[role="alert"]').textContent).toBe("AiApiChat.rateLimited");
  expect(host.querySelector("textarea").value).toBe("再試一次");
  expect(loadChatHistory("user-a").conversations).toEqual([]);
  await send("再試一次");
  expect(loadChatHistory("user-a").conversations[0].messages).toHaveLength(2);
});

test("模型下線的 403 顯示換模型訊息，不說成金鑰失效", async () => {
  await render();
  mocks.chat.mockRejectedValueOnce({ status: 403, code: "model_not_allowed" });
  await send("請回答");
  expect(host.querySelector('[role="alert"]').textContent).toBe("AiApiChat.modelNotAllowed");
  expect(host.querySelector("textarea").value).toBe("請回答");
  expect(loadChatHistory("user-a").conversations).toEqual([]);
});

test("首個 token 前顯示思考中，收到串流內容後即時套用 Markdown", async () => {
  let pushDelta;
  let finish;
  mocks.chat.mockImplementation((_model, _messages, options) => {
    pushDelta = options.onDelta;
    return new Promise((resolve) => { finish = resolve; });
  });
  await render();
  await send("請逐步回答");

  expect(host.textContent).toContain("AiApiChat.thinking");
  await act(async () => pushDelta("**即時**"));
  expect(host.textContent).toContain("AiApiChat.streaming");
  /* 串流中的回覆要真的經 Markdown 渲染：粗體以 <strong> 出現，原文的星號不留在畫面上。
     名稱列的 <strong>（使用者訊息）與回覆內容分開查，避免誤認成粗體已套用 */
  const strongTexts = [...host.querySelectorAll('[role="log"] strong')].map((element) => element.textContent);
  expect(strongTexts).toContain("即時");
  expect(host.querySelector('[role="log"]').textContent).not.toContain("**");

  await act(async () => finish("**即時** 回覆"));
  expect(host.textContent).not.toContain("AiApiChat.thinking");
  expect(loadChatHistory("user-a").conversations[0].messages[1].content).toBe("**即時** 回覆");
  expect(loadChatHistory("user-a").conversations[0].messages[1].stopped).toBeUndefined();
  // 送出期間輸入框停用；回覆結束、輸入框恢復後焦點放回去
  expect(document.activeElement).toBe(host.querySelector("textarea"));
});

test("沒吐出內容就停止：忽略遲到回覆，離開頁面也會取消請求", async () => {
  let resolveChat;
  mocks.chat.mockImplementation(() => new Promise((resolve) => { resolveChat = resolve; }));
  await render();
  await send("等待中");
  const signal = mocks.chat.mock.calls[0][2].signal;
  await act(async () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.stop")).click());
  expect(signal.aborted).toBe(true);
  expect(mocks.chat).toHaveBeenCalledTimes(1);
  expect(host.querySelector("textarea").value).toBe("等待中");
  await act(async () => resolveChat("不應出現的回覆"));
  expect(host.textContent).not.toContain("不應出現的回覆");
  expect(loadChatHistory("user-a").conversations).toEqual([]);
  await send("離開時取消");
  const secondSignal = mocks.chat.mock.calls[1][2].signal;
  await act(async () => root.render(null));
  expect(secondSignal.aborted).toBe(true);
});

test("停止後保留已顯示的回答，遲到的片段不會覆蓋下一輪", async () => {
  let finishFirst;
  mocks.chat.mockImplementationOnce(() => new Promise((resolve) => { finishFirst = resolve; }));
  await render();
  await send("第一題");
  const first = mocks.chat.mock.calls[0][2];
  await act(async () => first.onDelta("部分回答"));
  await act(async () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.stop")).click());
  expect(first.signal.aborted).toBe(true);
  expect(mocks.chat).toHaveBeenCalledTimes(1);
  expect(host.querySelector("textarea").value).toBe("");
  expect(loadChatHistory("user-a").conversations[0].messages.map((m) => m.content)).toEqual(["第一題", "部分回答"]);
  // 半截回覆標「已停止」，重新整理後照樣看得到；焦點回到輸入框
  expect(loadChatHistory("user-a").conversations[0].messages[1].stopped).toBe(true);
  expect(host.querySelector('[role="log"]').textContent).toContain("AiApiChat.stopped");
  expect(document.activeElement).toBe(host.querySelector("textarea"));

  let finishSecond;
  mocks.chat.mockImplementationOnce(() => new Promise((resolve) => { finishSecond = resolve; }));
  await send("第二題");
  expect(mocks.chat.mock.calls[1][1].map((m) => m.content)).toEqual(["第一題", "部分回答", "第二題"]);
  await act(async () => {
    mocks.chat.mock.calls[1][2].onDelta("新的回答");
    first.onDelta("過期片段");
    finishFirst("過期結尾");
  });
  const log = host.querySelector('[role="log"]');
  expect(log.textContent).toContain("新的回答");
  expect(log.textContent).not.toContain("過期");
  expect(log.getAttribute("aria-busy")).toBe("true");
  await act(async () => finishSecond("新的完整回答"));
});

test("停止時還沒吐出可見內容：問題放回輸入框，不存成回覆", async () => {
  mocks.chat.mockImplementationOnce(() => new Promise(() => {}));
  await render();
  await send("先想一下");
  // 串流服務只會把切過推理的文字送進 onDelta，思考中不會有可見內容
  await act(async () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.stop")).click());
  expect(host.querySelector("textarea").value).toBe("先想一下");
  expect(loadChatHistory("user-a").conversations).toEqual([]);
});

test("停止時存下已切好的答案並標記為已停止", async () => {
  mocks.listModels.mockResolvedValue(["NVIDIA-Nemotron-Nano-9B-v2-FP8"]);
  mocks.chat.mockImplementationOnce(() => new Promise(() => {}));
  await render();
  await send("問一個問題");
  // onDelta 給的文字已由串流服務切過推理，停止時直接存下
  await act(async () => mocks.chat.mock.calls[0][2].onDelta("可見答案"));
  await act(async () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.stop")).click());
  expect(host.querySelector("textarea").value).toBe("");
  expect(loadChatHistory("user-a").conversations[0].messages.map((message) => message.content)).toEqual(["問一個問題", "可見答案"]);
  expect(loadChatHistory("user-a").conversations[0].messages[1].stopped).toBe(true);
  expect(host.querySelector('[role="log"]').textContent).toContain("可見答案");
});

test("回覆中斷時保留已寫出的文字並顯示中斷說明", async () => {
  mocks.chat.mockRejectedValueOnce({ status: 502, code: "incomplete_reply", reply: "寫到一半" });
  await render();
  await send("中斷的回覆");
  expect(host.querySelector('[role="alert"]').textContent).toBe("AiApiChat.incompleteReply");
  expect(host.querySelector("textarea").value).toBe("");
  expect(loadChatHistory("user-a").conversations[0].messages.map((message) => message.content)).toEqual(["中斷的回覆", "寫到一半"]);
  expect(loadChatHistory("user-a").conversations[0].messages[1].stopped).toBe(true);
  expect(host.querySelector('[role="log"]').textContent).toContain("寫到一半");
});

test("回覆中斷但沒有可顯示的文字時放回輸入框", async () => {
  // error.reply 已由串流服務切過推理，沒有可顯示的文字時是空字串
  mocks.chat.mockRejectedValueOnce({ status: 502, code: "incomplete_reply", reply: "" });
  await render();
  await send("再試一次");
  expect(host.querySelector('[role="alert"]').textContent).toBe("AiApiChat.incompleteReply");
  expect(host.querySelector("textarea").value).toBe("再試一次");
  expect(loadChatHistory("user-a").conversations).toEqual([]);
});

test("往上捲離開底部時出現「最新訊息」，按了回到最底並恢復跟著回覆捲動", async () => {
  mocks.chat.mockImplementation(() => new Promise(() => {}));
  await render();
  const log = host.querySelector('[role="log"]');
  let height = 600;
  let top = 0;
  Object.defineProperties(log, {
    scrollHeight: { get: () => height },
    clientHeight: { get: () => 200 },
    scrollTop: { get: () => top, set: (value) => { top = Math.min(value, height - 200); } },
  });
  const jumpButton = () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.jumpToLatest"));
  await send("長回答");
  const { onDelta } = mocks.chat.mock.calls[0][2];
  height = 750;
  await act(async () => onDelta("一"));
  expect(jumpButton()).toBeUndefined();
  await act(async () => { log.scrollTop = 100; log.dispatchEvent(new Event("scroll")); });
  expect(jumpButton()).toBeDefined();
  await act(async () => jumpButton().click());
  expect(top).toBe(550);
  expect(jumpButton()).toBeUndefined();
  height = 900;
  await act(async () => onDelta("一二"));
  expect(top).toBe(700);
});

test("每則回覆可以複製整段，程式碼區塊另有複製鈕", async () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  mocks.chat.mockResolvedValue("說明\n\n```bash\nls -la\n```");
  await render();
  await send("怎麼列出檔案");
  const copyReply = host.querySelector('button[aria-label="AiApiChat.copyReply"]');
  await act(async () => copyReply.click());
  expect(writeText).toHaveBeenLastCalledWith("說明\n\n```bash\nls -la\n```");
  expect(copyReply.getAttribute("aria-label")).toBe("CopyButton.copied");
  await act(async () => host.querySelector('button[aria-label="Markdown.copyCode"]').click());
  expect(writeText.mock.calls.at(-1)[0]).toBe("ls -la");
  // 使用者自己的訊息不放複製鈕
  expect(host.querySelector('[role="log"] article').querySelector("button")).toBeNull();
});

test("聊天卡窄時對話清單收成下拉：切換對話、刪除目前對話", async () => {
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(() => ({
    width: 360, height: 700, top: 0, left: 0, right: 360, bottom: 700, x: 0, y: 0, toJSON() {},
  }));
  saveChatHistory("user-a", { activeId: "b", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-12-01T00:00:00Z" }] },
    { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-12-02T00:00:00Z" }] },
  ] });
  await render();
  expect(host.querySelector("aside")).toBeNull();
  const trigger = host.querySelector('[aria-haspopup="listbox"]');
  expect(trigger.textContent).toContain("第二段");
  await act(async () => trigger.click());
  const option = [...document.querySelectorAll('[role="option"]')].find((item) => item.textContent.includes("第一段"));
  expect(option.textContent).toContain("model-a");
  await act(async () => option.click());
  expect(host.querySelector('[role="log"]').textContent).toContain("A 的問題");
  expect(trigger.textContent).toContain("第一段");
  await act(async () => host.querySelector('button[aria-label="AiApiChat.deleteConversation"]').click());
  expect(mocks.confirm).toHaveBeenCalledOnce();
  expect(loadChatHistory("user-a").conversations.map((item) => item.id)).toEqual(["b"]);
  expect(trigger.textContent).toContain("AiApiChat.newChat");
});

test("串流時只在底部跟隨，往上閱讀、回到底部與回覆結束都保留閱讀位置", async () => {
  let finish;
  mocks.chat.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  await render();
  const log = host.querySelector('[role="log"]');
  let height = 600;
  let top = 0;
  Object.defineProperties(log, {
    scrollHeight: { get: () => height },
    clientHeight: { get: () => 200 },
    scrollTop: { get: () => top, set: (value) => { top = Math.min(value, height - 200); } },
  });
  async function scrollTo(position) {
    await act(async () => {
      log.scrollTop = position;
      log.dispatchEvent(new Event("scroll"));
    });
  }
  await send("長回答");
  const { onDelta } = mocks.chat.mock.calls[0][2];
  height = 750;
  await act(async () => onDelta("一"));
  expect(top).toBe(550);
  await scrollTo(120);
  height = 900;
  await act(async () => onDelta("一二"));
  expect(top).toBe(120);
  await scrollTo(700);
  height = 1000;
  await act(async () => onDelta("一二三"));
  expect(top).toBe(800);
  await scrollTo(180);
  await act(async () => finish("一二三四"));
  expect(top).toBe(180);
});

test("中文輸入法確認文字不送出，Enter 送出只呼叫一次", async () => {
  await render();
  await draft("中文輸入");
  await act(async () => host.querySelector("textarea").dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", isComposing: true, bubbles: true, cancelable: true })));
  expect(mocks.chat).not.toHaveBeenCalled();
  await act(async () => host.querySelector("textarea").dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true })));
  expect(mocks.chat).toHaveBeenCalledTimes(1);
});

test("儲存空間已滿時顯示警告，對話仍可繼續；刪除需確認", async () => {
  await render();
  const actualStorage = localStorage;
  vi.stubGlobal("localStorage", {
    getItem: actualStorage.getItem.bind(actualStorage),
    setItem: () => { throw new DOMException("Full", "QuotaExceededError"); },
  });
  await send("儲存失敗");
  expect(host.textContent).toContain("AiApiChat.storageWarning");
  expect(host.querySelector('[role="log"]').textContent).toContain("模型回覆");
  vi.stubGlobal("localStorage", actualStorage);
  await act(async () => host.querySelector('button[aria-label^="AiApiChat.deleteConversation"]').click());
  expect(mocks.confirm).toHaveBeenCalledOnce();
  expect(loadChatHistory("user-a").conversations).toEqual([]);
});

test("沒有已核准金鑰時顯示聊天與空白金鑰欄位，套用後用該金鑰查模型和聊天", async () => {
  mocks.credentials = [];
  await render();
  expect(mocks.getCredential).not.toHaveBeenCalled();
  expect(mocks.listModels).not.toHaveBeenCalled();
  const keyInput = host.querySelector("#api-chat-manual-key");
  expect(keyInput.value).toBe("");
  expect(host.querySelector("#api-chat-input")).not.toBeNull();
  expect(host.querySelector("textarea").closest("form").querySelector('[type="submit"]').disabled).toBe(true);
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(keyInput, "ccai_manual_key");
    keyInput.dispatchEvent(new Event("input", { bubbles: true }));
  });
  expect(mocks.listModels).not.toHaveBeenCalled();
  await act(async () => keyInput.closest("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  await settle();
  expect(mocks.listModels).toHaveBeenCalledWith(expect.objectContaining({ apiKey: "ccai_manual_key" }));
  await send("手動金鑰聊天");
  expect(mocks.chat.mock.calls[0][2]).toEqual(expect.objectContaining({ apiKey: "ccai_manual_key" }));
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(keyInput, "ccai_next_key");
    keyInput.dispatchEvent(new Event("input", { bubbles: true }));
  });
  expect(host.querySelector("textarea").closest("form").querySelector('[type="submit"]').disabled).toBe(true);
  expect(mocks.listModels).toHaveBeenCalledTimes(1);
});

test("本機紀錄格式壞掉時另存備份，開始新紀錄也不會蓋掉它", async () => {
  localStorage.setItem("campus:api-chat:v1:user-a", "{不是 JSON");
  await render();
  expect(host.textContent).toContain("AiApiChat.storageLoadWarning");
  expect(localStorage.getItem("campus:api-chat:v1:user-a:backup")).toBe("{不是 JSON");
  await send("新的開始");
  expect(localStorage.getItem("campus:api-chat:v1:user-a:backup")).toBe("{不是 JSON");
  expect(loadChatHistory("user-a").conversations[0].messages).toHaveLength(2);
});

test("聊天使用登入者自己的金鑰，不讀建置時的共用金鑰", async () => {
  await render();
  expect(mocks.getCredential).toHaveBeenCalledWith("cred-a", { signal: expect.any(AbortSignal) });
  expect(mocks.listModels).toHaveBeenCalledWith(expect.objectContaining({ apiKey: "secret-cred-a" }));
  await send("哈囉");
  expect(mocks.chat.mock.calls[0][2]).toEqual(expect.objectContaining({ apiKey: "secret-cred-a" }));
});

test("有多把金鑰時可切換，切換後改用新金鑰", async () => {
  mocks.credentials = [
    { id: "cred-a", api_key_name: "A", api_key_prefix: "ccai_a" },
    { id: "cred-b", api_key_name: "B", api_key_prefix: "ccai_b" },
  ];
  await render();
  const credentialSelect = host.querySelector("#api-chat-credential");
  expect(credentialSelect.value).toBe("cred-a");
  await act(async () => { credentialSelect.value = "cred-b"; credentialSelect.dispatchEvent(new Event("change", { bubbles: true })); });
  await settle();
  expect(mocks.getCredential).toHaveBeenLastCalledWith("cred-b", { signal: expect.any(AbortSignal) });
  expect(mocks.listModels).toHaveBeenLastCalledWith(expect.objectContaining({ apiKey: "secret-cred-b" }));
  await send("用 B 金鑰");
  expect(mocks.chat.mock.calls[0][2]).toEqual(expect.objectContaining({ apiKey: "secret-cred-b" }));
});

test("取得完整金鑰失敗時顯示錯誤且不能送出", async () => {
  mocks.getCredential.mockRejectedValueOnce({ status: 403 });
  await render();
  expect(mocks.listModels).not.toHaveBeenCalled();
  expect(host.querySelector('[role="alert"] span').textContent).toBe("AiApiChat.keyInvalid");
  await draft("測試");
  expect(host.querySelector('[type="submit"]').disabled).toBe(true);
});

test("備份寫不進去時顯示不同的警告，送出新訊息也不會蓋掉原本的紀錄", async () => {
  const actualStorage = localStorage;
  localStorage.setItem("campus:api-chat:v1:user-a", "{不是 JSON");
  vi.stubGlobal("localStorage", {
    getItem: actualStorage.getItem.bind(actualStorage),
    setItem: (key, value) => {
      if (key.endsWith(":backup")) throw new DOMException("Full", "QuotaExceededError");
      actualStorage.setItem(key, value);
    },
  });
  try {
    await render();
    expect(host.textContent).toContain("AiApiChat.storageBackupFailed");
    expect(host.textContent).not.toContain("AiApiChat.storageLoadWarning");
    expect(localStorage.getItem("campus:api-chat:v1:user-a:backup")).toBeNull();
    await send("新的開始");
    expect(localStorage.getItem("campus:api-chat:v1:user-a")).toBe("{不是 JSON");
    expect(localStorage.getItem("campus:api-chat:v1:user-a:backup")).toBeNull();
    expect(host.textContent).toContain("AiApiChat.storageBackupFailed");
  } finally {
    vi.stubGlobal("localStorage", actualStorage);
  }
});

test("備份失敗後空間恢復，存檔前先備份成功才寫入新紀錄", async () => {
  const actualStorage = localStorage;
  localStorage.setItem("campus:api-chat:v1:user-a", "{不是 JSON");
  vi.stubGlobal("localStorage", {
    getItem: actualStorage.getItem.bind(actualStorage),
    setItem: (key, value) => {
      if (key.endsWith(":backup")) throw new DOMException("Full", "QuotaExceededError");
      actualStorage.setItem(key, value);
    },
  });
  await render();
  expect(host.textContent).toContain("AiApiChat.storageBackupFailed");
  vi.stubGlobal("localStorage", actualStorage);
  await send("新的開始");
  expect(actualStorage.getItem("campus:api-chat:v1:user-a:backup")).toBe("{不是 JSON");
  expect(loadChatHistory("user-a").conversations[0].messages).toHaveLength(2);
});

test("下拉開著時變成寬版，回到窄版不會自動彈出", async () => {
  let width = 360;
  const observers = [];
  const originalResizeObserver = globalThis.ResizeObserver;
  class MockResizeObserver {
    constructor(callback) { this.callback = callback; observers.push(this); }
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  globalThis.ResizeObserver = MockResizeObserver;
  const rectSpy = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(() => ({
    width, height: 700, top: 0, left: 0, right: width, bottom: 700, x: 0, y: 0, toJSON() {},
  }));
  const resizeTo = async (nextWidth) => {
    await act(async () => {
      width = nextWidth;
      for (const observer of observers) observer.callback([], observer);
    });
  };
  try {
    saveChatHistory("user-a", { activeId: "b", conversations: [
      { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-12-01T00:00:00Z" }] },
      { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-12-02T00:00:00Z" }] },
    ] });
    await render();
    const trigger = host.querySelector('[aria-haspopup="listbox"]');
    await act(async () => trigger.click());
    expect(document.querySelector('[role="option"]')).not.toBeNull();
    await resizeTo(900);
    expect(host.querySelector('[aria-haspopup="listbox"]')).toBeNull();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 200)); });
    expect(document.querySelector('[role="option"]')).toBeNull();
    await resizeTo(360);
    await settle();
    const narrowTrigger = host.querySelector('[aria-haspopup="listbox"]');
    expect(narrowTrigger).not.toBeNull();
    expect(narrowTrigger.getAttribute("aria-expanded")).toBe("false");
    expect(document.querySelector('[role="option"]')).toBeNull();
  } finally {
    globalThis.ResizeObserver = originalResizeObserver;
    rectSpy.mockRestore();
  }
});

test("另一分頁新增的對話在存檔時不會被本分頁的舊快照蓋掉", async () => {
  const existing = { id: "existing", title: "既有對話", model: "model-a", messages: [
    { id: "1", role: "user", content: "原本的問題", createdAt: "2026-09-26T00:00:00Z" },
  ] };
  saveChatHistory("user-a", { activeId: "existing", conversations: [existing] });
  await render();
  saveChatHistory("user-a", { activeId: "other", conversations: [
    existing,
    { id: "other", title: "另一分頁的對話", model: "model-b", messages: [
      { id: "2", role: "user", content: "另一分頁的問題", createdAt: "2026-09-27T00:00:00Z" },
    ] },
  ] });
  await send("本分頁的新訊息");
  const saved = loadChatHistory("user-a");
  expect(saved.conversations.map((item) => item.id)).toContain("other");
  expect(saved.conversations.find((item) => item.id === "other").messages[0].content).toBe("另一分頁的問題");
  expect(saved.conversations.find((item) => item.id === "existing").messages.map((message) => message.content))
    .toEqual(["原本的問題", "本分頁的新訊息", "模型回覆"]);
});

test("存檔時合併其他分頁的刪除，本分頁沒動過的對話不會被寫回", async () => {
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "保留", model: "model-a", messages: [{ id: "1", role: "user", content: "保留的問題", createdAt: "2026-09-26T00:00:00Z" }] },
    { id: "b", title: "被刪", model: "model-b", messages: [{ id: "2", role: "user", content: "要刪的問題", createdAt: "2026-09-26T00:00:00Z" }] },
  ] });
  await render();
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "保留", model: "model-a", messages: [{ id: "1", role: "user", content: "保留的問題", createdAt: "2026-09-26T00:00:00Z" }] },
  ] });
  await send("繼續保留");
  expect(loadChatHistory("user-a").conversations.map((item) => item.id)).toEqual(["a"]);
});

test("收到其他分頁的 storage 事件時同步清單，但不把本分頁切到另一段對話", async () => {
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
  ] });
  await render();
  saveChatHistory("user-a", { activeId: "b", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
    { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-09-27T00:00:00Z" }] },
  ] });
  await emitStorageEvent();
  expect(host.textContent).toContain("第二段");
  expect(host.querySelector('[role="log"]').textContent).toContain("A 的問題");
  expect(host.querySelector('[role="log"]').textContent).not.toContain("B 的問題");
});

test("其他分頁切換對話時，本分頁的草稿保留，送出後存進原本的對話並用它的模型", async () => {
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
  ] });
  await render();
  await draft("問 A 的草稿");
  saveChatHistory("user-a", { activeId: "b", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
    { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-09-27T00:00:00Z" }] },
  ] });
  await emitStorageEvent();
  expect(host.querySelector("textarea").value).toBe("問 A 的草稿");
  expect(host.querySelector('[role="log"]').textContent).toContain("A 的問題");
  await act(async () => host.querySelector("textarea").closest("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  expect(mocks.chat.mock.calls[0][0]).toBe("model-a");
  const saved = loadChatHistory("user-a");
  expect(saved.activeId).toBe("a");
  expect(saved.conversations.find((item) => item.id === "a").messages.map((message) => message.content))
    .toEqual(["A 的問題", "問 A 的草稿", "模型回覆"]);
  expect(saved.conversations.find((item) => item.id === "b").messages.map((message) => message.content)).toEqual(["B 的問題"]);
});

test("本分頁在新對話時收到其他分頁的 storage 事件，仍停在新對話且草稿保留", async () => {
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
  ] });
  await render();
  await act(async () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.newChat")).click());
  await draft("新對話草稿");
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
    { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-09-27T00:00:00Z" }] },
  ] });
  await emitStorageEvent();
  expect(host.querySelector("textarea").value).toBe("新對話草稿");
  expect(host.querySelector('[role="log"]').textContent).toContain("AiApiChat.emptyTitle");
  expect(host.querySelector('[role="log"]').textContent).not.toContain("A 的問題");
  await act(async () => host.querySelector("textarea").closest("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })));
  const saved = loadChatHistory("user-a");
  const fresh = saved.conversations.find((item) => item.messages.some((message) => message.content === "新對話草稿"));
  expect(fresh.messages.map((message) => message.content)).toEqual(["新對話草稿", "模型回覆"]);
  expect(saved.conversations.find((item) => item.id === "a").messages.map((message) => message.content)).toEqual(["A 的問題"]);
});

test("目前的對話被其他分頁刪除時，改為新對話但草稿保留", async () => {
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
    { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-09-27T00:00:00Z" }] },
  ] });
  await render();
  await draft("保留草稿");
  saveChatHistory("user-a", { activeId: "b", conversations: [
    { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-09-27T00:00:00Z" }] },
  ] });
  await emitStorageEvent();
  expect(host.querySelector("textarea").value).toBe("保留草稿");
  expect(host.textContent).not.toContain("第一段");
  expect(host.querySelector('[role="log"]').textContent).toContain("AiApiChat.emptyTitle");
  expect(host.querySelector('[role="log"]').textContent).not.toContain("B 的問題");
});

test("串流途中收到其他分頁的 storage 事件，按停止仍存回送出時的對話", async () => {
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
    { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-09-27T00:00:00Z" }] },
  ] });
  mocks.chat.mockImplementation(() => new Promise(() => {}));
  await render();
  await send("給A");
  await act(async () => mocks.chat.mock.calls[0][2].onDelta("半截"));
  saveChatHistory("user-a", { activeId: "b", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
    { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-09-27T00:00:00Z" }] },
  ] });
  await emitStorageEvent();
  expect(host.querySelector('[role="log"]').textContent).toContain("給A");
  expect(host.querySelector('[role="log"]').textContent).toContain("半截");
  await act(async () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.stop")).click());
  const saved = loadChatHistory("user-a");
  expect(saved.activeId).toBe("a");
  const inA = saved.conversations.find((item) => item.id === "a");
  expect(inA.messages.map((message) => message.content)).toEqual(["A 的問題", "給A", "半截"]);
  expect(inA.messages[2].stopped).toBe(true);
  expect(saved.conversations.find((item) => item.id === "b").messages.map((message) => message.content)).toEqual(["B 的問題"]);
});

test("兩個分頁同時寫同一段對話時，存檔合併兩邊的新訊息依時間排序", async () => {
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [
      { id: "1", role: "user", content: "原本的問題", createdAt: "2026-09-26T00:00:00Z" },
    ] },
  ] });
  let finish;
  mocks.chat.mockImplementation(() => new Promise((resolve) => { finish = resolve; }));
  await render();
  await send("本分頁問題");
  saveChatHistory("user-a", { activeId: "a", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [
      { id: "1", role: "user", content: "原本的問題", createdAt: "2026-09-26T00:00:00Z" },
      { id: "other-1", role: "user", content: "另一分頁新訊息", createdAt: "2026-09-26T01:00:00Z" },
    ] },
  ] });
  await act(async () => finish("本分頁回覆"));
  const saved = loadChatHistory("user-a");
  expect(saved.conversations.find((item) => item.id === "a").messages.map((message) => message.content))
    .toEqual(["原本的問題", "另一分頁新訊息", "本分頁問題", "本分頁回覆"]);
});

test("再點目前這段對話不會清掉未送出的草稿，真的切換才清", async () => {
  saveChatHistory("user-a", { activeId: "b", conversations: [
    { id: "a", title: "第一段", model: "model-a", messages: [{ id: "1", role: "user", content: "A 的問題", createdAt: "2026-09-26T00:00:00Z" }] },
    { id: "b", title: "第二段", model: "model-b", messages: [{ id: "2", role: "user", content: "B 的問題", createdAt: "2026-09-27T00:00:00Z" }] },
  ] });
  await render();
  await draft("未送出的草稿");
  const currentEntry = [...host.querySelectorAll("aside button")].find((button) => button.textContent.includes("第二段"));
  await act(async () => currentEntry.click());
  expect(host.querySelector("textarea").value).toBe("未送出的草稿");
  const otherEntry = [...host.querySelectorAll("aside button")].find((button) => button.textContent.includes("第一段"));
  await act(async () => otherEntry.click());
  expect(host.querySelector("textarea").value).toBe("");
  expect(host.querySelector('[role="log"]').textContent).toContain("A 的問題");
});

test("送出失敗放回輸入框後，再點目前這段對話不會清掉草稿與錯誤", async () => {
  saveChatHistory("user-a", { activeId: "existing", conversations: [{
    id: "existing", title: "既有對話", model: "model-a", messages: [
      { id: "1", role: "user", content: "保留我的紀錄", createdAt: "2026-09-26T00:00:00Z" },
    ],
  }] });
  mocks.chat.mockRejectedValueOnce({ status: 503 });
  await render();
  await send("再試一次");
  expect(host.querySelector("textarea").value).toBe("再試一次");
  expect(host.querySelector('[role="alert"]').textContent).toBe("AiApiChat.unavailable");
  const currentEntry = [...host.querySelectorAll("aside button")].find((button) => button.textContent.includes("既有對話"));
  await act(async () => currentEntry.click());
  expect(host.querySelector("textarea").value).toBe("再試一次");
  expect(host.querySelector('[role="alert"]').textContent).toBe("AiApiChat.unavailable");
});

test("沒有 crypto.randomUUID 時，既有對話仍可送出並保存回覆", async () => {
  const realCrypto = globalThis.crypto;
  vi.stubGlobal("crypto", { getRandomValues: (bytes) => realCrypto.getRandomValues(bytes) });
  saveChatHistory("user-a", { activeId: "existing", conversations: [{
    id: "existing", title: "既有對話", model: "model-a", messages: [
      { id: "1", role: "user", content: "先前的問題", createdAt: "2026-09-26T00:00:00Z" },
    ],
  }] });
  await render();
  await send("非安全環境的問題");
  expect(mocks.chat).toHaveBeenCalledTimes(1);
  const uuidV4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
  expect(mocks.chat.mock.calls[0][1][1].id).toMatch(uuidV4);
  const saved = loadChatHistory("user-a").conversations[0];
  expect(saved.messages.map((message) => message.content)).toEqual(["先前的問題", "非安全環境的問題", "模型回覆"]);
  expect(saved.messages[1].id).toMatch(uuidV4);
  expect(saved.messages[2].id).toMatch(uuidV4);
});

test("取得完整金鑰失敗時錯誤旁有重試鈕，重試成功後可送出", async () => {
  mocks.getCredential.mockRejectedValueOnce({ status: 503 });
  await render();
  expect(host.querySelector('[role="alert"] span').textContent).toBe("AiApiChat.unavailable");
  expect(mocks.listModels).not.toHaveBeenCalled();
  const retry = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.retry"));
  expect(retry).toBeDefined();
  await act(async () => retry.click());
  await settle();
  expect(mocks.getCredential).toHaveBeenCalledTimes(2);
  expect(host.querySelector('[role="alert"]')).toBeNull();
  await draft("重試後");
  expect(host.querySelector('[type="submit"]').disabled).toBe(false);
});

test("存檔失敗時切到新對話不會丟掉未存成功的對話", async () => {
  await render();
  const actualStorage = localStorage;
  vi.stubGlobal("localStorage", {
    getItem: actualStorage.getItem.bind(actualStorage),
    setItem: () => { throw new DOMException("Full", "QuotaExceededError"); },
    removeItem: actualStorage.removeItem.bind(actualStorage),
  });
  await send("儲存失敗");
  expect(host.textContent).toContain("AiApiChat.storageWarning");
  await act(async () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.newChat")).click());
  // 存檔一直失敗時，未存成功的對話仍留在清單上，不被誤認成被其他分頁刪掉
  expect(host.querySelectorAll('button[aria-label^="AiApiChat.deleteConversation"]')).toHaveLength(1);
  const entry = [...host.querySelectorAll("aside button")].find((button) => button.textContent.includes("儲存失敗"));
  await act(async () => entry.click());
  expect(host.querySelector('[role="log"]').textContent).toContain("儲存失敗");
});

test("存檔失敗時收到其他分頁的 storage 事件，未存成功的對話仍保留並與新對話合併", async () => {
  await render();
  const actualStorage = localStorage;
  vi.stubGlobal("localStorage", {
    getItem: actualStorage.getItem.bind(actualStorage),
    setItem: () => { throw new DOMException("Full", "QuotaExceededError"); },
    removeItem: actualStorage.removeItem.bind(actualStorage),
  });
  await send("未存成功的對話");
  expect(host.textContent).toContain("AiApiChat.storageWarning");
  vi.stubGlobal("localStorage", actualStorage);
  saveChatHistory("user-a", { activeId: "b", conversations: [
    { id: "b", title: "另一分頁的對話", model: "model-b", messages: [
      { id: "2", role: "user", content: "B 的問題", createdAt: "2026-09-27T00:00:00Z" },
    ] },
  ] });
  await emitStorageEvent();
  const aside = host.querySelector("aside");
  expect(aside.textContent).toContain("未存成功的對話");
  expect(aside.textContent).toContain("另一分頁的對話");
  expect(host.querySelector('[role="log"]').textContent).toContain("未存成功的對話");
});

test("行內推理模型已切好的答案串流與存檔後都完整顯示", async () => {
  const answer = "說明：標籤 `</think>` 之後才是答案";
  mocks.listModels.mockResolvedValue(["NVIDIA-Nemotron-Nano-9B-v2-FP8"]);
  let pushDelta;
  let finish;
  mocks.chat.mockImplementation((_model, _messages, options) => {
    pushDelta = options.onDelta;
    return new Promise((resolve) => { finish = resolve; });
  });
  await render();
  await send("請回答");
  await act(async () => pushDelta(answer));
  expect(host.querySelector('[role="log"]').textContent).toContain("說明：標籤");
  await act(async () => finish(answer));
  const saved = loadChatHistory("user-a").conversations[0].messages[1];
  expect(saved.content).toBe(answer);
  expect(saved.answerOnly).toBe(true);
  expect(host.querySelector('[role="log"]').textContent).toContain("說明：標籤");
});

test("停止行內推理模型的回覆時，已切好的答案完整存下", async () => {
  const answer = "說明：標籤 `</think>` 之後才是答案";
  mocks.listModels.mockResolvedValue(["NVIDIA-Nemotron-Nano-9B-v2-FP8"]);
  mocks.chat.mockImplementation(() => new Promise(() => {}));
  await render();
  await send("問一個問題");
  await act(async () => mocks.chat.mock.calls[0][2].onDelta(answer));
  await act(async () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("AiApiChat.stop")).click());
  const saved = loadChatHistory("user-a").conversations[0].messages;
  expect(saved.map((message) => message.content)).toEqual(["問一個問題", answer]);
  expect(saved[1].stopped).toBe(true);
  expect(host.querySelector('[role="log"]').textContent).toContain("說明：標籤");
});
