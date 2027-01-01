import { useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useAuth } from "../../../contexts/AuthContext";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import MIcon from "../../../components/MIcon";
import EmptyState from "../../../components/EmptyState/EmptyState";
import Markdown from "../../../components/Markdown/Markdown";
import CopyButton from "../../../components/CopyButton/CopyButton";
import ListboxPopover from "../../../components/ListboxPopover/ListboxPopover";
import { useAiCredentialQuery } from "../../../queries/aiApi";
import { useAiModelsQuery } from "../../../queries/aiApiChat";
import useAutoGrowTextarea from "../../../hooks/useAutoGrowTextarea";
import useDialogPresence from "../../../hooks/useDialogPresence";
import useElementWidth from "../../../hooks/useElementWidth";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import { AiApiChatService, stripThinkingContent } from "../../../services/aiApiChat";
import { formatShortDateTime } from "../../../utils/formatDate";
import { randomUuid } from "../../../utils/randomUuid";
import { backupChatHistory, createConversation, loadChatHistory, saveChatHistory } from "./chatHistory";
import styles from "./AiApiChatTab.module.scss";

function errorKey(error) {
  if (error?.code === "missing_api_key") return "noUsableKey";
  if (error?.code === "model_not_allowed") return "modelNotAllowed";
  if (error?.code === "incomplete_reply") return "incompleteReply";
  if (error?.code === "empty_reply" || error?.code === "invalid_response") return "invalidReply";
  if (error?.status === 401 || error?.status === 403) return "keyInvalid";
  if (error?.status === 429) return "rateLimited";
  if (error?.status === 413) return "tooLong";
  if (error?.status === 408) return "timedOut";
  if (error?.status === 400 || error?.status === 404 || error?.status === 422) return "requestRejected";
  return "unavailable";
}

/* 本機紀錄的儲存 key，必須和 chatHistory.js 的 storageKey 一致（storage 事件靠它分辨） */
function chatStorageKey(userId) {
  return `campus:api-chat:v1:${userId}`;
}

function sameConversation(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}

/* 依對話 id 合併本分頁與儲存處的兩份紀錄，以最後一次成功同步的內容為基準：
   只套用本分頁新增、修改與刪除的對話；本分頁沒動過的對話採儲存處的版本，
   儲存處多出來的對話（其他分頁新增）保留、被其他分頁刪掉的也不會被舊快照寫回。
   兩邊都改過同一段對話時，訊息依 id 取聯集再依時間排序（介面沒有刪除單則訊息，
   取聯集不會復活已刪內容），標題與模型以本分頁有改的為準。
   目前選取的對話是各分頁自己的狀態：activeId 一律保留本分頁的值，不看儲存處，
   只有指向的對話已被其他分頁刪掉時才改成 null。 */
function unionMessages(storedMessages, currentMessages) {
  const byId = new Map();
  for (const message of storedMessages) if (!byId.has(message.id)) byId.set(message.id, message);
  for (const message of currentMessages) byId.set(message.id, message);
  return [...byId.values()].sort((a, b) => (a.createdAt < b.createdAt ? -1 : a.createdAt > b.createdAt ? 1 : 0));
}

function mergeConversation(base, current, stored) {
  if (sameConversation(base, current)) return stored;
  if (sameConversation(base, stored)) return current;
  return {
    id: current.id,
    title: current.title !== base.title ? current.title : stored.title,
    model: current.model !== base.model ? current.model : stored.model,
    messages: unionMessages(stored.messages, current.messages),
  };
}

function mergeChatHistories(baseline, current, stored) {
  const baselineById = new Map(baseline.conversations.map((item) => [item.id, item]));
  const storedById = new Map(stored.conversations.map((item) => [item.id, item]));
  const result = [];
  for (const item of current.conversations) {
    const base = baselineById.get(item.id);
    const storedItem = storedById.get(item.id);
    if (!storedItem) {
      // 其他分頁刪掉、本分頁沒動過：不寫回；本分頁改過或新增的仍保留
      if (!base || !sameConversation(base, item)) result.push(item);
      continue;
    }
    if (!base) {
      result.push({ ...item, messages: unionMessages(storedItem.messages, item.messages) });
      continue;
    }
    result.push(mergeConversation(base, item, storedItem));
  }
  const currentIds = new Set(current.conversations.map((item) => item.id));
  for (const item of stored.conversations) {
    if (!currentIds.has(item.id) && !baselineById.has(item.id)) result.push(item);
  }
  const inResult = (id) => result.some((item) => item.id === id);
  const activeId = current.activeId == null || inResult(current.activeId) ? current.activeId : null;
  return { conversations: result, activeId };
}

function Message({ message, t, streaming = false }) {
  const user = message.role === "user";
  // answerOnly 的回覆 content 已在串流與存檔時去除推理，不可再切一次；
  // 沒有標記的舊紀錄仍要依模型切掉開頭的推理內容
  const visibleContent = user || message.answerOnly === true
    ? message.content
    : stripThinkingContent(message.content, message.model);
  return <article className={`${styles.message} ${user ? styles.userMessage : ""}`}>
    <div className={`${styles.avatar} ${user ? styles.userAvatar : styles.assistantAvatar}`} aria-hidden="true">
      <MIcon name={user ? "person" : "support_agent"} size={17} />
    </div>
    <div className={styles.messageBody}>
      <div className={styles.messageMeta}>
        <strong>{user ? t("AiApiChat.you") : message.model}</strong>
        {!streaming && <time dateTime={message.createdAt}>{formatShortDateTime(message.createdAt)}</time>}
        {/* 按停止留下的半截回覆：標出來，不讓人當成完整答案 */}
        {message.stopped && <span className={styles.stoppedTag}><MIcon name="stop_circle" size={14} />{t("AiApiChat.stopped")}</span>}
        {streaming && <span className={styles.streamStatus} role="status">
          <span className={styles.statusDot} />
          {t(visibleContent ? "AiApiChat.streaming" : "AiApiChat.thinking")}
        </span>}
        {!user && !streaming && visibleContent && <CopyButton text={visibleContent} label={t("AiApiChat.copyReply")} />}
      </div>
      <div className={user ? styles.userContent : styles.assistantContent}>
        {/* 使用者自己的模型（trusted）：外部連結可點、圖片照常顯示 */}
        {user ? visibleContent : visibleContent
          ? <Markdown variant="page" trusted copyCode className={streaming ? styles.markdownStreaming : ""}>{visibleContent}</Markdown>
          : <div className={styles.thinking} aria-hidden="true"><span /><span /><span /></div>}
      </div>
    </div>
  </article>;
}

const EMPTY_MODELS = Object.freeze([]);

/* 聊天卡比這窄就改單欄：對話清單收成「本機對話」下拉，整張卡一屏高、輸入框貼底
   （跟原本 767px 以下的版面同一個分界：側欄收起後卡片約 720px 寬） */
const COMPACT_MAX_WIDTH = 720;

function credentialOptionLabel(credential) {
  const prefix = credential.api_key_prefix ? ` (${credential.api_key_prefix}…)` : "";
  return `${credential.api_key_name ?? credential.id}${prefix}`;
}

/* 聊天一律用登入者自己核准的金鑰：完整金鑰只在需要時經擁有者專用的
   憑證詳細端點取得、只留在記憶體。不可再用建置時寫進 bundle 的共用金鑰
   （VITE_* 會公開在靜態 JS 裡，任何人都能拿去繞過審核與用量歸屬）。 */
function useChatApiKey(credentials) {
  const [selectedId, setSelectedId] = useState(null);
  const selected = credentials.find((item) => item.id === selectedId) ?? credentials[0] ?? null;
  const selectedCredentialId = selected?.id ?? null;
  /* 以憑證 id 為 key：重新產生金鑰會換成新的一筆（新 id），切過去就重新取得完整金鑰；
     切換或卸載時請求跟著中止，查詢 gcTime 0，完整金鑰不留在快取 */
  const keyQuery = useAiCredentialQuery(selectedCredentialId, { enabled: selectedCredentialId != null });
  const detail = keyQuery.data;
  const noDetail = detail === undefined;
  const apiKey = noDetail ? "" : String(detail?.api_key ?? "").trim();
  /* 取不到金鑰的錯誤在切回視窗重抓期間維持，不閃回「載入中」（見 useQueryView） */
  const keyView = useQueryView(keyQuery);
  const loadingKey = selectedCredentialId != null && keyView.loading;
  let keyError = null;
  if (selectedCredentialId != null) {
    if (noDetail) {
      if (keyView.error) keyError = errorKey(keyView.error);
    } else if (!apiKey) {
      keyError = "noUsableKey";
    }
  }

  return { selected, selectCredential: setSelectedId, apiKey: apiKey || null, loadingKey, keyError, retryKey: keyView.retry };
}

function ChatWorkspace({ userId, credentials, credentialsLoading, active }) {
  const { t } = useTranslation("ai");
  const confirm = useConfirm();
  const { selected: selectedCredential, selectCredential, apiKey: credentialKey, loadingKey, keyError, retryKey } = useChatApiKey(credentials);
  const [manualKeyInput, setManualKeyInput] = useState("");
  const [manualApiKey, setManualApiKey] = useState(null);
  const [initial] = useState(() => {
    try { return { ...loadChatHistory(userId), warning: null, backupPending: false, backedUp: false }; }
    catch {
      try {
        backupChatHistory(userId);
        return { conversations: [], activeId: null, warning: "storageLoadWarning", backupPending: false, backedUp: true };
      } catch {
        // 備份也寫不進去時不能假裝已備份：先記下待備份，存檔效果會在寫入前再試一次，
        // 備份成功之前不覆寫原本的 key，舊紀錄才不會不留備份就消失
        return { conversations: [], activeId: null, warning: "storageBackupFailed", backupPending: true, backedUp: false };
      }
    }
  });
  const [conversations, setConversations] = useState(initial.conversations);
  const [activeId, setActiveId] = useState(initial.activeId);
  // 讀取失敗（已備份舊紀錄）與儲存失敗是兩件事，說法不同
  const [storageWarning, setStorageWarning] = useState(initial.warning);
  const [replyError, setReplyError] = useState(null);
  const [draft, setDraft] = useState("");
  const [pending, setPending] = useState(null);
  const [streamedReply, setStreamedReply] = useState("");
  const [selectedModel, setSelectedModel] = useState("");
  /* 送出失敗的 catch 抓不到最新串流狀態，另記一份供中斷時保留已顯示的文字 */
  const streamedReplyRef = useRef("");
  const chatRequestRef = useRef(null);
  /* 送出當下鎖定的目標對話：串流期間畫面可能被其他分頁的變更影響，
     存回覆時一律用這份 id 與模型，不看當下 render 的 conversation */
  const sendTargetRef = useRef(null);
  const inputRef = useRef(null);
  const logRef = useRef(null);
  const followReplyRef = useRef(true);
  /* 回覆結束後要把焦點放回輸入框：送出期間輸入框是停用的，當下 focus() 不會生效，等 pending 清掉再放 */
  const focusAfterReplyRef = useRef(false);
  const [showJump, setShowJump] = useState(false);
  const sectionRef = useRef(null);
  const workspaceWidth = useElementWidth(sectionRef);
  const compact = workspaceWidth !== null && workspaceWidth < COMPACT_MAX_WIDTH;
  const [historyOpen, setHistoryOpen] = useState(false);
  const historyMenu = useDialogPresence(historyOpen && compact, 130);
  /* 變寬後下拉會卸載但狀態還開著，回到窄版會自己彈出並搶走焦點：變寬就一併關掉 */
  useEffect(() => {
    if (!compact) setHistoryOpen(false);
  }, [compact]);
  const historyTriggerRef = useRef(null);
  const historyListId = useId();
  /* 合併基準：最後一次成功同步到儲存處的內容。存檔失敗、備份失敗、讀取失敗時都不可更新，
     否則合併會把沒存進去的對話誤認成被其他分頁刪掉而丟掉；初值是掛載時讀到的內容 */
  const syncedRef = useRef({ conversations: initial.conversations, activeId: initial.activeId });
  /* 這次 render 的內容是否已被存檔效果處理過，避免同一份狀態重複存檔；不是合併基準 */
  const lastRenderedRef = useRef({ conversations: initial.conversations, activeId: initial.activeId });
  const corruptBackupPendingRef = useRef(initial.backupPending);
  const historyBackedUpRef = useRef(initial.backedUp);
  const manualKeyMode = !credentialsLoading && credentials.length === 0;
  const apiKey = manualKeyMode ? manualApiKey : credentialKey;
  const configured = Boolean(apiKey);

  /* 模型清單用目前的金鑰查（TanStack Query，以金鑰指紋為 key）：換金鑰就換一份、
     沒有金鑰時不查；卸載或換金鑰時在途請求跟著中止。背景重抓失敗沿用已載入的清單 */
  const modelsQuery = useAiModelsQuery(apiKey, { enabled: configured });
  const modelsData = configured ? modelsQuery.data : undefined;
  const models = modelsData ?? EMPTY_MODELS;
  /* 首載失敗的錯誤在背景重抓期間維持、不閃回載入中，按重試才回到載入中（見 useQueryView） */
  const modelsView = useQueryView(modelsQuery);
  const loadingModels = configured && modelsView.loading;
  /* 首載失敗，或清單本來就空著時重試又失敗，才顯示錯誤（有可用模型時背景失敗不打斷聊天）。
     已有（空的）清單時 TanStack 重抓期間不會清掉錯誤狀態，錯誤照樣留到下一次結果，不閃成「沒有模型」 */
  const modelsFailure = modelsQuery.data === undefined
    ? modelsView.error
    : modelsQuery.isError ? modelsQuery.error : null;
  const modelError = configured && models.length === 0 && modelsFailure
    ? errorKey(modelsFailure)
    : null;
  const busy = loadingKey || loadingModels;
  const conversation = conversations.find((item) => item.id === activeId);
  const model = conversation?.model || selectedModel;
  const modelAvailable = models.includes(model);

  useEffect(() => {
    if (lastRenderedRef.current.conversations === conversations && lastRenderedRef.current.activeId === activeId) return;
    lastRenderedRef.current = { conversations, activeId };
    if (corruptBackupPendingRef.current) {
      try { backupChatHistory(userId); }
      catch { setStorageWarning("storageBackupFailed"); return; }
      corruptBackupPendingRef.current = false;
      historyBackedUpRef.current = true;
      setStorageWarning((current) => (current === "storageBackupFailed" ? "storageLoadWarning" : current));
    }
    let stored;
    try { stored = loadChatHistory(userId); }
    catch {
      // 原始紀錄還讀不出來：已有備份才可以直接寫新紀錄，否則不覆寫
      if (!historyBackedUpRef.current) { setStorageWarning("storageWarning"); return; }
      stored = null;
    }
    let toSave = { conversations, activeId };
    if (stored && JSON.stringify(stored) !== JSON.stringify(syncedRef.current)) {
      // 其他分頁已經寫入新內容：以最後一次成功同步的內容為基準合併，不用舊快照整份蓋掉
      toSave = mergeChatHistories(syncedRef.current, { conversations, activeId }, stored);
      if (JSON.stringify(toSave) !== JSON.stringify({ conversations, activeId })) {
        lastRenderedRef.current = toSave;
        setConversations(toSave.conversations);
        setActiveId(toSave.activeId);
      }
    }
    try {
      saveChatHistory(userId, toSave);
      syncedRef.current = toSave;
      setStorageWarning((current) => (current === "storageWarning" ? null : current));
    } catch { setStorageWarning("storageWarning"); }
  }, [conversations, activeId, userId]);

  /* 其他分頁寫入後同步清單：沒有未存成功的變更時直接採用儲存處的清單；
     目前選取的對話是各分頁自己的狀態：只同步 conversations，activeId 保留
     本分頁目前的值（新對話的 null 也是），只有指向的對話已被其他分頁刪掉
     時才改成 null；草稿留在元件狀態，不受影響。
     本分頁有沒存成功的變更時不能整份採用：以最後一次成功同步的內容為基準合併，
     未存的對話才不會被儲存處的舊清單蓋掉，合併結果再由上面的存檔效果寫回去 */
  useEffect(() => {
    if (!userId) return;
    const onStorage = (event) => {
      if (event.key !== chatStorageKey(userId) || !event.newValue) return;
      let stored;
      try { stored = loadChatHistory(userId); } catch { return; }
      if (syncedRef.current.conversations !== conversations || syncedRef.current.activeId !== activeId) {
        const merged = mergeChatHistories(syncedRef.current, { conversations, activeId }, stored);
        if (JSON.stringify(merged) !== JSON.stringify({ conversations, activeId })) {
          setConversations(merged.conversations);
          if (merged.activeId !== activeId) setActiveId(merged.activeId);
        }
        return;
      }
      const nextActiveId = activeId == null
        || stored.conversations.some((item) => item.id === activeId) ? activeId : null;
      syncedRef.current = { conversations: stored.conversations, activeId: nextActiveId };
      lastRenderedRef.current = { conversations: stored.conversations, activeId: nextActiveId };
      setConversations(stored.conversations);
      if (nextActiveId !== activeId) setActiveId(nextActiveId);
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [userId, conversations, activeId]);

  /* 清單（重新）載入後，目前選的模型不在清單裡就改選第一個 */
  useEffect(() => {
    if (!modelsData) return;
    setSelectedModel((current) => (modelsData.includes(current) ? current : modelsData[0] ?? ""));
  }, [modelsData]);

  useEffect(() => () => { chatRequestRef.current?.abort(); }, []);

  /* 跟著回覆捲到底；使用者往上捲就停（followReplyRef），切回這個分頁或換版面時再對齊一次 */
  useLayoutEffect(() => {
    const log = logRef.current;
    if (active && log && followReplyRef.current) log.scrollTop = log.scrollHeight;
  }, [active, compact, activeId, conversation?.messages.length, pending, streamedReply]);

  useEffect(() => {
    if (pending || !focusAfterReplyRef.current) return;
    focusAfterReplyRef.current = false;
    // 回覆期間使用者若把焦點移到別處（例如頁首按鈕），不搶回來
    const focused = document.activeElement;
    if (!focused || focused === document.body || sectionRef.current?.contains(focused)) inputRef.current?.focus();
  }, [pending]);

  // 輸入框隨內容長高，到上限（.composer textarea 的 max-height）就停，之後框內捲動
  useAutoGrowTextarea(inputRef, draft);

  function chooseModel(value) {
    setSelectedModel(value);
    setReplyError(null);
    if (conversation) setConversations((items) => items.map((item) => item.id === activeId ? { ...item, model: value } : item));
  }

  function newChat() {
    if (chatRequestRef.current) return;
    followReplyRef.current = true;
    setShowJump(false);
    setActiveId(null);
    setDraft("");
    setReplyError(null);
    setSelectedModel(modelAvailable ? model : models[0] ?? "");
    inputRef.current?.focus();
  }

  function openChat(id) {
    // 再點目前這段對話不算切換：未送出的草稿與錯誤提示留在元件狀態裡，清掉就找不回來
    if (id === activeId) return;
    if (chatRequestRef.current) return;
    followReplyRef.current = true;
    setShowJump(false);
    setActiveId(id);
    setDraft("");
    setReplyError(null);
  }

  async function deleteChat(id) {
    if (chatRequestRef.current) return;
    const ok = await confirm({
      title: t("AiApiChat.deleteTitle"), message: t("AiApiChat.deleteMessage"),
      confirmText: t("AiApiChat.delete"), danger: true,
    });
    if (!ok || chatRequestRef.current) return;
    setConversations((items) => items.filter((item) => item.id !== id));
    if (id === activeId) newChat();
  }

  function saveReply(userMessage, reply, stopped = false) {
    const targetInfo = sendTargetRef.current;
    const fallback = targetInfo ? null : (conversation ?? createConversation(model));
    const targetId = targetInfo?.id ?? fallback.id;
    const base = targetInfo?.base ?? fallback;
    const replyModel = targetInfo?.model ?? model;
    const replyMessage = {
      id: randomUuid(), role: "assistant", content: reply, model: replyModel,
      // content 來自串流服務，已經去除推理；存檔後重新整理也不用再切一次
      createdAt: new Date().toISOString(), answerOnly: true, ...(stopped ? { stopped: true } : {}),
    };
    /* 在 updater 裡以最新 items 的那段對話加上新訊息：串流期間其他分頁
       寫入的變更若已同步進來，就不會被送出當時的舊物件整段覆寫 */
    setConversations((items) => {
      const target = items.find((item) => item.id === targetId) ?? base;
      const updated = {
        ...target, model: replyModel,
        title: target.title || userMessage.content.replace(/\s+/g, " ").slice(0, 40),
        messages: [...target.messages, userMessage, replyMessage],
      };
      return [updated, ...items.filter((item) => item.id !== targetId)];
    });
    setActiveId(targetId);
  }

  async function send(event) {
    event.preventDefault();
    const content = draft.trim();
    if (!content || !modelAvailable || chatRequestRef.current || !configured || busy) return;
    followReplyRef.current = true;
    setShowJump(false);
    const userMessage = { id: randomUuid(), role: "user", content, createdAt: new Date().toISOString() };
    /* 新對話先建立好目標 id，串流期間其他分頁的變更都不影響這次存回哪一段 */
    const targetConversation = conversation ?? createConversation(model);
    sendTargetRef.current = { id: targetConversation.id, base: targetConversation, model };
    const controller = new AbortController();
    chatRequestRef.current = controller;
    setPending(userMessage);
    setStreamedReply("");
    streamedReplyRef.current = "";
    setDraft("");
    setReplyError(null);
    try {
      const reply = await AiApiChatService.chat(model, [...(conversation?.messages ?? []), userMessage], {
        signal: controller.signal,
        onDelta: (text) => {
          if (!controller.signal.aborted) {
            streamedReplyRef.current = text;
            setStreamedReply(text);
          }
        },
        apiKey,
      });
      if (controller.signal.aborted) return;
      saveReply(userMessage, reply);
    } catch (error) {
      if (!controller.signal.aborted) {
        setReplyError(errorKey(error));
        // 回覆中斷時服務會帶回已寫出的文字：保留成半截回覆，不讓使用者看過的內容消失；
        // 沒有可顯示的文字時才把問題放回輸入框重送
        const partialSource = error?.code === "incomplete_reply"
          ? (typeof error.reply === "string" ? error.reply : streamedReplyRef.current)
          : "";
        // partialSource 來自串流服務，已經去除推理，只去空白
        const partial = partialSource ? partialSource.trim() : "";
        if (partial) saveReply(userMessage, partial, true);
        else setDraft(content);
      }
    } finally {
      if (chatRequestRef.current === controller && !controller.signal.aborted) {
        chatRequestRef.current = null;
        focusAfterReplyRef.current = true;
        setPending(null);
        setStreamedReply("");
      }
    }
  }

  function stop(event) {
    // React can reuse this button as the submit button before the click's default action.
    event.preventDefault();
    if (!chatRequestRef.current || !pending) return;
    chatRequestRef.current.abort();
    chatRequestRef.current = null;
    // 串流服務給的文字已經去除推理，只去空白；還沒吐出可見內容時，問題放回輸入框
    const visibleReply = streamedReplyRef.current.trim();
    if (visibleReply) saveReply(pending, visibleReply, true);
    else setDraft(pending.content);
    focusAfterReplyRef.current = true;
    setPending(null);
    setStreamedReply("");
    setReplyError(null);
  }

  function handleLogScroll({ currentTarget: log }) {
    // 分頁切走時訊息區是 display: none，捲動位置歸零也不算使用者往上捲
    if (!log.clientHeight) return;
    const following = log.scrollHeight - log.clientHeight - log.scrollTop <= 2;
    followReplyRef.current = following;
    setShowJump(!following);
  }

  function jumpToLatest() {
    const log = logRef.current;
    if (!log) return;
    followReplyRef.current = true;
    setShowJump(false);
    log.scrollTop = log.scrollHeight;
  }

  // 送出按鈕停用時，把原因寫在按鈕旁（取代鍵盤提示）
  const sendBlockedReason = busy
    ? t("AiApiChat.loadingModels")
    : configured && !modelAvailable ? t("AiApiChat.sendNeedsModel") : null;

  const activeTitle = conversation?.title || t("AiApiChat.newChat");

  return <section ref={sectionRef} className={`${styles.workspace} ${compact ? styles.compact : ""}`} aria-label={t("AiApiPage.tabChat")}>
    {compact ? <div className={styles.historyBar}>
      {/* 窄版：對話清單收成下拉（標題＋第二行模型），刪除的是目前這段對話 */}
      <button type="button" ref={historyTriggerRef} className={styles.historyTrigger}
        aria-haspopup="listbox" aria-expanded={historyOpen} aria-controls={historyOpen ? historyListId : undefined}
        aria-label={t("AiApiChat.historyTrigger", { title: activeTitle })} title={t("AiApiChat.history")}
        disabled={Boolean(pending) || conversations.length === 0}
        onClick={() => setHistoryOpen((open) => !open)}
        onKeyDown={(event) => {
          // 跟原生下拉一樣：上下鍵直接展開
          if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
          event.preventDefault();
          setHistoryOpen(true);
        }}>
        <MIcon name="history" size={18} className={styles.historyTriggerIcon} />
        <span className={styles.historyTitle}>{activeTitle}</span>
        <MIcon name="expand_more" size={18} className={styles.historyTriggerIcon} />
      </button>
      {conversation && <button type="button" className={styles.deleteCurrent} onClick={() => deleteChat(conversation.id)}
        disabled={Boolean(pending)} aria-label={t("AiApiChat.deleteConversation", { title: conversation.title })} title={t("AiApiChat.delete")}>
        <MIcon name="delete_outline" size={18} />
      </button>}
      <button type="button" className={styles.newChatIcon} onClick={newChat} disabled={Boolean(pending)}
        aria-label={t("AiApiChat.newChat")} title={t("AiApiChat.newChat")}>
        <MIcon name="add" size={20} />
      </button>
    </div> : <aside className={styles.history} aria-label={t("AiApiChat.history")}>
      <button type="button" className={styles.newChat} onClick={newChat} disabled={Boolean(pending)}>
        <MIcon name="add" size={18} />{t("AiApiChat.newChat")}
      </button>
      <h2>{t("AiApiChat.history")}</h2>
      {conversations.length === 0 ? <p className={styles.historyEmpty}>{t("AiApiChat.noHistory")}</p>
        : <ul className={styles.historyList}>{conversations.map((item) => <li key={item.id}>
          <button type="button" className={`${styles.historyEntry} ${item.id === activeId ? styles.activeEntry : ""}`}
            aria-current={item.id === activeId ? "true" : undefined} onClick={() => openChat(item.id)} disabled={Boolean(pending)}
            title={item.title || undefined}>
            <span>{item.title || t("AiApiChat.newChat")}</span><small>{item.model}</small>
          </button>
          <button type="button" className={styles.deleteChat} onClick={() => deleteChat(item.id)} disabled={Boolean(pending)}
            aria-label={t("AiApiChat.deleteConversation", { title: item.title })} title={t("AiApiChat.delete")}>
            <MIcon name="delete_outline" size={17} />
          </button>
        </li>)}</ul>}
      <p className={styles.localNotice}>{t("AiApiChat.localNotice")}</p>
      {storageWarning && <p className={styles.warning} role="status">{t(`AiApiChat.${storageWarning}`)}</p>}
    </aside>}
    <div className={styles.chat}>
      <div className={styles.toolbar}>
        {manualKeyMode && <form className={styles.manualKeyControl} onSubmit={(event) => {
          event.preventDefault();
          setManualApiKey(manualKeyInput.trim());
        }}>
          <div className={styles.modelIcon} aria-hidden="true"><MIcon name="key" size={19} /></div>
          <div className={styles.modelField}>
            <label htmlFor="api-chat-manual-key">{t("AiApiChat.manualKey")}</label>
            <input id="api-chat-manual-key" type="password" autoComplete="off" spellCheck={false}
              value={manualKeyInput} placeholder="ccai_…"
              onChange={(event) => { setManualKeyInput(event.target.value); setManualApiKey(null); }} />
          </div>
          <button type="submit" className={styles.retry} disabled={!manualKeyInput.trim() || Boolean(pending)}>
            {t("AiApiChat.applyKey")}
          </button>
        </form>}
        <div className={styles.modelControl}>
          <div className={styles.modelIcon} aria-hidden="true"><MIcon name="model_training" size={19} /></div>
          <div className={styles.modelField}>
            <label className={styles.srOnly} htmlFor="api-chat-model">{t("AiApiChat.model")}</label>
            <select id="api-chat-model" value={model} onChange={(event) => chooseModel(event.target.value)}
              disabled={busy || Boolean(pending) || models.length === 0}>
              {!model && <option value="">{t(busy ? "AiApiChat.loadingModels" : "AiApiChat.chooseModel")}</option>}
              {model && !modelAvailable && <option value={model}>{model} — {t("AiApiChat.modelMissing")}</option>}
              {models.map((id) => <option key={id} value={id}>{id}</option>)}
            </select>
          </div>
        </div>
        {credentials.length > 1 && <div className={styles.modelControl}>
          <div className={styles.modelIcon} aria-hidden="true"><MIcon name="key" size={19} /></div>
          <div className={styles.modelField}>
            <label className={styles.srOnly} htmlFor="api-chat-credential">{t("AiApiChat.credential")}</label>
            <select id="api-chat-credential" value={selectedCredential?.id ?? ""}
              onChange={(event) => { setReplyError(null); selectCredential(event.target.value); }}
              disabled={busy || Boolean(pending)}>
              {credentials.map((item) => <option key={item.id} value={item.id}>{credentialOptionLabel(item)}</option>)}
            </select>
          </div>
        </div>}
      </div>
      {compact && storageWarning && <p className={styles.warning} role="status">{t(`AiApiChat.${storageWarning}`)}</p>}
      {keyError && <div className={styles.error} role="alert">
        <span>{t(`AiApiChat.${keyError}`)}</span>
        {keyError !== "noUsableKey" && <button type="button" className={styles.retry} onClick={() => retryKey()} disabled={Boolean(pending)}>
          <MIcon name="refresh" size={16} />{t("AiApiChat.retry")}
        </button>}
      </div>}
      {/* 讀不到模型或沒有模型時，重試放在說明旁邊，不另外常駐一顆重新載入鈕 */}
      {(modelError || (configured && !busy && models.length === 0)) && <div className={modelError ? styles.error : styles.warning} role={modelError ? "alert" : "status"}>
        <span>{t(modelError ? `AiApiChat.${modelError}` : "AiApiChat.noModels")}</span>
        <button type="button" className={styles.retry} onClick={() => modelsView.retry()} disabled={Boolean(pending)}>
          <MIcon name="refresh" size={16} />{t("AiApiChat.retry")}
        </button>
      </div>}
      <div className={styles.logArea}>
        <div ref={logRef} className={styles.log} role="log" aria-label={t("AiApiChat.messages")} aria-live="polite" aria-busy={Boolean(pending)}
          onScroll={handleLogScroll}>
          {!conversation?.messages.length && !pending
            ? <EmptyState icon="auto_awesome" title={t("AiApiChat.emptyTitle")} />
            : <div className={styles.messages}>
            {conversation?.messages.map((message) => <Message key={message.id} message={message} t={t} />)}
            {pending && <>
              <Message message={pending} t={t} />
              <Message message={{
                id: "streaming-reply", role: "assistant", content: streamedReply, model, createdAt: pending.createdAt,
                // onDelta 給的文字已經去除推理，不可再切一次
                answerOnly: true,
              }} t={t} streaming />
            </>}
          </div>}
        </div>
        {/* 往上捲離開底部時才出現；按了捲到最新並恢復跟著回覆捲動 */}
        {showJump && <button type="button" className={styles.jumpLatest} onClick={jumpToLatest}>
          <MIcon name="arrow_downward" size={16} />{t("AiApiChat.jumpToLatest")}
        </button>}
      </div>
      {replyError && <p className={styles.error} role="alert">{t(`AiApiChat.${replyError}`)}</p>}
      <form className={styles.composer} onSubmit={send}>
        <label className={styles.srOnly} htmlFor="api-chat-input">{t("AiApiChat.inputLabel")}</label>
        <div className={styles.composerSurface}>
          <textarea id="api-chat-input" ref={inputRef} value={draft} onChange={(event) => setDraft(event.target.value)}
            rows={1} disabled={Boolean(pending)} placeholder={t("AiApiChat.placeholder")}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) send(event);
            }} />
          <div className={styles.composerActions}>
            <span>{pending ? t("AiApiChat.streamingHint") : sendBlockedReason ?? t("AiApiChat.keyboardHint")}</span>
            {pending ? <button type="button" className={styles.stop} onClick={stop}><MIcon name="stop" size={17} />{t("AiApiChat.stop")}</button>
              : <button type="submit" className={styles.send} disabled={!draft.trim() || !configured || Boolean(sendBlockedReason)}>
                <MIcon name="arrow_upward" size={18} />{t("AiApiChat.send")}
              </button>}
          </div>
        </div>
      </form>
    </div>
    {historyMenu.open && <ListboxPopover
      id={historyListId}
      anchorRef={historyTriggerRef}
      ariaLabel={t("AiApiChat.history")}
      options={conversations.map((item) => ({ value: item.id, label: item.title || t("AiApiChat.newChat"), description: item.model }))}
      value={activeId}
      onSelect={openChat}
      onClose={() => setHistoryOpen(false)}
      closing={historyMenu.closing}
    />}
  </section>;
}

/**
 * @param {object[]} credentials        登入者目前可用（未撤銷、未過期）的金鑰清單
 * @param {boolean}  credentialsLoading 清單是否仍在載入
 * @param {boolean}  active             分頁目前看得到（切走時保持掛著、只隱藏，草稿與進行中的回覆都還在）
 */
export default function AiApiChatTab({ credentials = [], credentialsLoading = false, active = true }) {
  const { user } = useAuth();
  return <ChatWorkspace key={user?.id ?? "anonymous"} userId={user?.id}
    credentials={credentials} credentialsLoading={credentialsLoading} active={active} />;
}
