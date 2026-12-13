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
import { backupChatHistory, createConversation, loadChatHistory, saveChatHistory } from "./chatHistory";
import styles from "./AiApiChatTab.module.scss";

function errorKey(error) {
  if (error?.code === "missing_api_key") return "noUsableKey";
  if (error?.code === "empty_reply" || error?.code === "invalid_response") return "invalidReply";
  if (error?.status === 401 || error?.status === 403) return "keyInvalid";
  if (error?.status === 429) return "rateLimited";
  if (error?.status === 413) return "tooLong";
  if (error?.status === 408) return "timedOut";
  if (error?.status === 400 || error?.status === 404 || error?.status === 422) return "requestRejected";
  return "unavailable";
}

function Message({ message, t, streaming = false }) {
  const user = message.role === "user";
  const visibleContent = user ? message.content : stripThinkingContent(message.content);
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

  return { selected, selectCredential: setSelectedId, apiKey: apiKey || null, loadingKey, keyError };
}

function ChatWorkspace({ userId, credentials, credentialsLoading, active }) {
  const { t } = useTranslation("ai");
  const confirm = useConfirm();
  const { selected: selectedCredential, selectCredential, apiKey: credentialKey, loadingKey, keyError } = useChatApiKey(credentials);
  const [manualKeyInput, setManualKeyInput] = useState("");
  const [manualApiKey, setManualApiKey] = useState(null);
  const [initial] = useState(() => {
    try { return { ...loadChatHistory(userId), warning: null }; }
    catch {
      try { backupChatHistory(userId); } catch { /* 連備份都寫不進去，下面的提示照樣會出現 */ }
      return { conversations: [], activeId: null, warning: "storageLoadWarning" };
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
  const chatRequestRef = useRef(null);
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
  const historyTriggerRef = useRef(null);
  const historyListId = useId();
  const lastSavedRef = useRef({ conversations, activeId });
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
    if (lastSavedRef.current.conversations === conversations && lastSavedRef.current.activeId === activeId) return;
    lastSavedRef.current = { conversations, activeId };
    try {
      saveChatHistory(userId, { conversations, activeId });
      setStorageWarning((current) => (current === "storageWarning" ? null : current));
    } catch { setStorageWarning("storageWarning"); }
  }, [conversations, activeId, userId]);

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
    const target = conversation ?? createConversation(model);
    const updated = {
      ...target, model, title: target.title || userMessage.content.replace(/\s+/g, " ").slice(0, 40),
      messages: [...target.messages, userMessage, {
        id: crypto.randomUUID(), role: "assistant", content: reply, model, createdAt: new Date().toISOString(),
        ...(stopped ? { stopped: true } : {}),
      }],
    };
    setConversations((items) => [updated, ...items.filter((item) => item.id !== target.id)]);
    setActiveId(target.id);
  }

  async function send(event) {
    event.preventDefault();
    const content = draft.trim();
    if (!content || !modelAvailable || chatRequestRef.current || !configured || busy) return;
    followReplyRef.current = true;
    setShowJump(false);
    const userMessage = { id: crypto.randomUUID(), role: "user", content, createdAt: new Date().toISOString() };
    const controller = new AbortController();
    chatRequestRef.current = controller;
    setPending(userMessage);
    setStreamedReply("");
    setDraft("");
    setReplyError(null);
    try {
      const reply = await AiApiChatService.chat(model, [...(conversation?.messages ?? []), userMessage], {
        signal: controller.signal,
        onDelta: (text) => {
          if (!controller.signal.aborted) setStreamedReply(text);
        },
        apiKey,
      });
      if (controller.signal.aborted) return;
      saveReply(userMessage, reply);
    } catch (error) {
      if (!controller.signal.aborted) { setReplyError(errorKey(error)); setDraft(content); }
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
    // 已經吐出看得到的字才存成（標「已停止」的）回覆；只有思考內容或還沒開始，問題放回輸入框
    if (stripThinkingContent(streamedReply).trim()) saveReply(pending, streamedReply, true);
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
      {keyError && <p className={styles.error} role="alert">{t(`AiApiChat.${keyError}`)}</p>}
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
