import { useEffect, useId, useRef, useState } from "react";
import { useLocation } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useAuth } from "../../contexts/AuthContext";
import MIcon from "../MIcon";
import OctoPet from "../OctoPet/OctoPet";
import PageHelpHint from "./PageHelpHint";
import AssistantMessage from "./AssistantMessage";
import useAssistantChat from "./useAssistantChat";
import { pageContextFor } from "./pageContexts";
import { streamStatusKey } from "./taskState";
import { MAX_ASSISTANT_QUESTION_CHARS, clipText } from "../../services/aiAssistant";
import { getRouteGuide, USER_GUIDE_START_EVENT } from "../UserGuide/routeGuides";
import useAutoGrowTextarea from "../../hooks/useAutoGrowTextarea";
import useDialogPresence from "../../hooks/useDialogPresence";
import useBodyScrollLock from "../../hooks/useBodyScrollLock";
import useDialogKeyboard from "../../hooks/useDialogKeyboard";
import { useUnsavedChanges } from "../../contexts/UnsavedChangesContext";
import styles from "./AiFloatingChat.module.scss";

const allowLeave = async () => true;

/** 取得跳離確認；沒有掛 UnsavedChangesProvider（單獨渲染助手的測試）時一律放行。
 *  useUnsavedChanges 內部固定先呼叫 useContext 才丟錯，hook 順序不受 try 影響。 */
function useConfirmLeave() {
  try {
    return useUnsavedChanges().confirmLeave;
  } catch {
    return allowLeave;
  }
}

/* 助手只有一個對話框、一條路：每句話都交給後端的模型判斷要回答、帶路、指給你看還是規劃機器。
   開場把做得到的事列出來，使用者才會用到後面幾個。 */
const CAPABILITIES = [
  "AiFloatingChat.capabilityAnswerTitle",
  "AiFloatingChat.capabilityFindTitle",
  "AiFloatingChat.capabilityPointTitle",
  "AiFloatingChat.capabilityRecommendTitle",
];

function displayName(user, t) {
  return user?.full_name?.trim() || user?.email?.split("@")[0] || t("AiFloatingChat.defaultUserName");
}

/* 回覆中：章魚學士敲筆電，飄出 0 和 1（原本是三個跳動的點）。
   助手用過工具、還要再想一輪時，旁邊多一行字說明它做到哪了（statusKey）。 */
function TypingIndicator({ statusKey = null }) {
  const { t } = useTranslation("components");
  return (
    <div className={styles.typing} role="status" aria-label={t("AiFloatingChat.aiReplyingAriaLabel")}>
      <OctoPet activity="thinking" scale={3} />
      {statusKey && <span className={styles.typingStatus}>{t(statusKey)}</span>}
    </div>
  );
}

/* 低於這個寬度時面板是覆蓋層（蓋住頁面），導覽換頁後要順手收起來 */
const OVERLAY_QUERY = "(max-width: 1439px)";

/* 回覆對齊到訊息區上緣時留的距離：剛好避開上緣的淡出帶（.messages 的 mask） */
const REPLY_TOP_GAP_PX = 16;

/* 面板左側剩下的寬度低於這個值（手機全螢幕抽屜、窄視窗）就不讓位：
   對話框擠不進去，寧可讓面板蓋著 */
const MIN_DIALOG_AREA_PX = 480;

/**
 * forceOverlay：頁面自己有對話欄時（版面 context 的 setAssistantOverlay），寬螢幕也用覆蓋層開啟，不並排。
 */
export default function AiFloatingChat({ open = false, onOpenChange = () => {}, forceOverlay = false }) {
  // 關閉時先播放離場動畫再卸載面板
  const presence = useDialogPresence(open, 180);
  /* <1440px 時面板是覆蓋層（fixed + backdrop），開啟期間鎖住底下頁面捲動；
     寬螢幕的並排停靠模式不鎖。頁面要求覆蓋（forceOverlay）時寬螢幕也一樣 */
  const [narrowViewport, setNarrowViewport] = useState(
    () => window.matchMedia(OVERLAY_QUERY).matches,
  );
  useEffect(() => {
    const mq = window.matchMedia(OVERLAY_QUERY);
    const onChange = (event) => setNarrowViewport(event.matches);
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  const overlayMode = narrowViewport || forceOverlay;
  useBodyScrollLock(presence.open && overlayMode);
  /* 面板佔掉的右側寬度寫進 --ai-panel-inset，對話框遮罩（dialog-overlay-avoid-ai）
     據此改在左側剩餘空間置中。量 root 而非 panel：panel 有 translateX 進場動畫，
     root 則有寬度轉場，轉場每一格都會觸發 ResizeObserver，對話框跟著平滑讓位 */
  const rootRef = useRef(null);
  const panelOpen = presence.open && !presence.closing;
  useEffect(() => {
    const docEl = document.documentElement;
    const el = rootRef.current;
    if (!panelOpen || !el) {
      docEl.style.removeProperty("--ai-panel-inset");
      return undefined;
    }
    const update = () => {
      const left = el.getBoundingClientRect().left;
      const inset = left >= MIN_DIALOG_AREA_PX ? Math.max(0, docEl.clientWidth - left) : 0;
      docEl.style.setProperty("--ai-panel-inset", `${Math.round(inset)}px`);
    };
    update();
    const ro = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(update);
    ro?.observe(el);
    window.addEventListener("resize", update);
    return () => {
      ro?.disconnect();
      window.removeEventListener("resize", update);
      docEl.style.removeProperty("--ai-panel-inset");
    };
  }, [panelOpen]);

  const location = useLocation();
  const confirmLeave = useConfirmLeave();
  const { user } = useAuth();
  const { t } = useTranslation("components");
  /* 關掉時焦點在面板裡，就還給重新出現的章魚按鈕（面板開著時按鈕不在畫面上，沒辦法交給 Modal 那套還原） */
  const fabRef = useRef(null);
  const refocusFabRef = useRef(false);
  const close = () => {
    refocusFabRef.current = Boolean(rootRef.current?.contains(document.activeElement));
    onOpenChange(false);
  };
  useEffect(() => {
    if (presence.open || !refocusFabRef.current) return;
    refocusFabRef.current = false;
    /* 關掉之後焦點已經被別的東西接走（例如導覽指到的欄位）就不搶 */
    const current = document.activeElement;
    if (!current || current === document.body) fabRef.current?.focus({ preventScroll: true });
  }, [presence.open]);
  /* 覆蓋模式蓋住整頁，行為跟對話框一樣：Esc 關閉、Tab 鎖在面板裡。
     並排停靠時頁面還在旁邊可以用，不鎖。焦點由下方的輸入框與章魚按鈕自己管 */
  const panelRef = useRef(null);
  const trapKeys = useDialogKeyboard(panelRef, {
    active: panelOpen && overlayMode,
    onEscape: close,
    manageFocus: false,
  });
  const assistant = useAssistantChat({ overlayMode, onClose: close, confirmLeave });
  const { messages, loading, streaming, failedRef, activeSurface, activeSurfaceId } = assistant;
  /* 回答邊寫邊顯示：寫出字之前是敲筆電的章魚，有字之後就是一則正在變長的回覆。
     排在對話的最後一格，寫完時由完整的回應原地接手（同一個 key，不會重播進場動畫）。 */
  const writingText = loading ? streaming?.text ?? "" : "";
  const shownMessages = writingText
    ? [...messages, { role: "assistant", content: writingText }]
    : messages;
  const [input, setInput] = useState("");
  const limitHintId = useId();

  const inputRef = useRef(null);
  /* 浮動按鈕的章魚要知道：面板關著時回覆好了（或出錯）還沒被看到，就冒對話泡泡提醒。
     面板開著就把游標還給輸入框——等回覆的期間它是停用的，要等重新啟用之後才接得住焦點 */
  const [fabNotice, setFabNotice] = useState(null);
  const wasLoadingRef = useRef(false);
  useEffect(() => {
    if (!loading && wasLoadingRef.current) {
      if (open) {
        /* 並排停靠時頁面還在用：焦點已被頁面上的欄位接走就不要搶，
           只在焦點掉到頁面外或還在面板內時才把游標還給輸入框 */
        const current = document.activeElement;
        if (!current || current === document.body || rootRef.current?.contains(current)) {
          inputRef.current?.focus();
        }
      } else setFabNotice(failedRef.current ? "error" : "done");
    }
    wasLoadingRef.current = loading;
  }, [loading, open, failedRef]);
  useEffect(() => {
    if (open) setFabNotice(null);
  }, [open]);
  const fabActivity = loading ? "thinking" : fabNotice ?? "idle";

  /* 只有最新一則回覆旁的章魚會動；AI 正在回覆時下方已有敲筆電的章魚，這時全部回覆都用靜態頭像 */
  let liveReplyIndex = -1;
  if (!loading) {
    for (let i = messages.length - 1; i >= 0; i--) {
      if (messages[i].role !== "user") { liveReplyIndex = i; break; }
    }
  }

  const scrollRef = useRef(null);

  const pageContext = pageContextFor(location.pathname);
  /* 頁名優先用畫面定義的標題：它涵蓋每一頁，pageContexts 只列了一部分。
     兩邊都查不到就不顯示「正在查看」：寫「SkyLab」等於沒講。 */
  const currentPageName = activeSurface?.title ?? (pageContext.titleKey ? t(pageContext.titleKey) : null);
  /* 最後一句提問之前的回覆，晶片已經接不上現在的對話 */
  let lastUserIndex = -1;
  for (let i = shownMessages.length - 1; i >= 0; i--) {
    if (shownMessages[i].role === "user") { lastUserIndex = i; break; }
  }

  useEffect(() => {
    if (open) window.setTimeout(() => inputRef.current?.focus(), 120);
  }, [open]);

  // 輸入框從兩行開始，隨內容長高；到上限（.composer textarea 的 max-height）就停，之後框內捲動。
  // 助手打開、輸入框出現後才量
  useAutoGrowTextarea(inputRef, input, presence.open);

  /* 自己送出的訊息與「回覆中」捲到底；助手回覆出來時，改把「剛問的那句＋回覆開頭」對齊到
     訊息區上緣——長回答（頁面說明、流程步驟）要從第一行讀起，不是停在結尾。
     回覆比訊息區矮時，瀏覽器會把捲動位置夾在最底，效果等同捲到底。
     回覆是邊寫邊長高的：寫的期間只往下補到定位點，不把已經往下讀的人拉回來；寫完時
     位置已經對好，不再動。 */
  const anchoredWhileWritingRef = useRef(false);
  const wasPanelOpenRef = useRef(false);
  useEffect(() => {
    /* 面板關著時訊息區整個卸載，重開後是全新的、scrollTop 為 0；
       依賴沒有 presence.open 時效果不會重跑，畫面就停在對話最上面。
       由關變開時把寫作中的定位旗標清掉，讓下面重新對齊到最後一輪問答 */
    const reopened = presence.open && !wasPanelOpenRef.current;
    wasPanelOpenRef.current = presence.open;
    if (reopened) anchoredWhileWritingRef.current = false;
    const box = scrollRef.current;
    if (!box) return;
    const last = messages[messages.length - 1];
    const writing = Boolean(writingText);
    if (!last || (!writing && (loading || last.role === "user"))) {
      box.scrollTop = box.scrollHeight;
      anchoredWhileWritingRef.current = false;
      return;
    }
    const reply = box.lastElementChild;
    const askedMessage = writing ? last : messages[messages.length - 2];
    const asked = askedMessage?.role === "user" ? reply?.previousElementSibling : null;
    const anchor = asked ?? reply;
    // offsetTop 不受進場動畫的位移與捲動中的位置影響；兩者同一個 offsetParent（面板）
    const target = anchor ? Math.max(0, anchor.offsetTop - box.offsetTop - REPLY_TOP_GAP_PX) : box.scrollHeight;
    if (writing) {
      if (box.scrollTop < target) box.scrollTop = target;
      anchoredWhileWritingRef.current = true;
      return;
    }
    if (anchoredWhileWritingRef.current) {
      anchoredWhileWritingRef.current = false;
      return;
    }
    box.scrollTop = target;
  }, [messages, loading, writingText, presence.open]);

  function clearChat() {
    assistant.clearChat();
    setInput("");
    inputRef.current?.focus();
  }

  /* 輸入框、建議問題、快速回覆晶片都走這裡：沒有分流，就是把這句話交給助手。
     只有送出的是輸入框裡的字才清掉輸入框；晶片、建議問題與頁面導覽帶的是外部句子，
     使用者打到一半的草稿不在這次送出裡，應該原樣留著 */
  async function dispatchQuestion(value, clearComposer) {
    // 畫面上留下的那一句就是送出去的那一句，所以在這裡就裁到上限（正常情況下早就在上限內）
    const text = clipText(String(value).trim(), MAX_ASSISTANT_QUESTION_CHARS);
    if (!text || loading) return;
    if (clearComposer) setInput("");
    await assistant.send(text);
  }

  async function submit(value = input) {
    await dispatchQuestion(value, true);
  }

  function submitExternal(value) {
    return dispatchQuestion(value, false);
  }

  /* 頁面導覽按鈕、建議晶片與提示泡泡：這一頁有前端導覽就關掉助手、一步步帶著看；
     沒有導覽的頁面才替使用者問「這個頁面怎麼用？」。使用者自己打字問的一律交給助手，不在前端猜意圖 */
  const pageTourId = getRouteGuide(location.pathname)?.id ?? null;
  const hasPageTour = Boolean(pageTourId);
  function startPageTour() {
    onOpenChange(false);
    window.dispatchEvent(new CustomEvent(USER_GUIDE_START_EVENT));
  }
  function showPageGuide() {
    if (hasPageTour) startPageTour();
    else submitExternal(t("AiFloatingChat.pageGuideQuestion"));
  }
  const canShowPageGuide = hasPageTour || Boolean(activeSurfaceId);

  /* 一次最多問 MAX_ASSISTANT_QUESTION_CHARS 個字。打字與貼上由輸入框的 maxLength 擋；
     這裡再裁一次，接住不經過它的來源（語音輸入、擴充功能直接改值、不擋輸入法的瀏覽器）。
     注音、倉頡還在選字時不動它——這時改值會打斷輸入法——選完字再裁。 */
  function handleChange(event) {
    const value = event.target.value;
    setInput(event.nativeEvent.isComposing ? value : clipText(value, MAX_ASSISTANT_QUESTION_CHARS));
  }
  function handleCompositionEnd(event) {
    setInput(clipText(event.currentTarget.value, MAX_ASSISTANT_QUESTION_CHARS));
  }

  function handleKeyDown(event) {
    // 注音、倉頡選字時按 Enter 是確認選字，不是送出；Safari 會先發 compositionend
    // 再發確認用的 Enter，此時 isComposing 已是 false，只剩 keyCode 229 能辨識
    if (
      event.key === "Enter" && !event.shiftKey
      && !event.nativeEvent.isComposing && event.keyCode !== 229 && event.nativeEvent.keyCode !== 229
    ) {
      event.preventDefault();
      submit();
    }
  }

  return (
    <div
      ref={rootRef}
      className={[styles.root, presence.open ? styles.rootOpen : "", forceOverlay ? styles.rootOverlay : ""].filter(Boolean).join(" ")}
      /* 助手浮在對話框之上時，在這裡按的鍵（Esc、Enter…）只屬於助手：
         對話框的 Esc 關閉監聽掛在 window/document，不擋會把底下的對話框一起關掉。
         所以覆蓋模式的 Esc 在這裡直接關助手（選字中的 Esc 是取消選字，不關） */
      onKeyDown={(e) => {
        if (overlayMode && e.key === "Escape" && !e.defaultPrevented && !e.nativeEvent.isComposing) {
          e.preventDefault();
          close();
        } else {
          trapKeys(e);
        }
        e.stopPropagation();
      }}
    >
      {presence.open && (
        <button
          type="button"
          className={`${styles.backdrop} ${presence.closing ? styles.backdropOut : ""}`}
          onClick={close}
          /* 鍵盤有 × 與 Esc，遮罩不必再排進 Tab 順序 */
          tabIndex={-1}
          aria-label={t("AiFloatingChat.closeAssistantAriaLabel")}
        />
      )}

      {presence.open && (
        <aside
          ref={panelRef}
          className={`${styles.panel} ${presence.closing ? styles.panelOut : ""}`}
          aria-label={t("AiFloatingChat.assistantName")}
          /* 覆蓋模式是對話框：告訴輔助科技底下的頁面暫時不能用；點到面板空白處焦點也留在面板 */
          {...(overlayMode ? { role: "dialog", "aria-modal": "true", tabIndex: -1 } : {})}
          data-guide="request-ai-helper-panel"
        >
          <header className={styles.header}>
            {/* 標頭只放名稱：原本的副標「SkyLab 智慧協作」只是標語，不帶資訊 */}
            <div className={styles.headerText}>
              <strong>{t("AiFloatingChat.assistantName")}</strong>
            </div>
            <button type="button" onClick={clearChat} disabled={loading} title={t("AiFloatingChat.newChatLabel")} aria-label={t("AiFloatingChat.newChatLabel")}>
              <MIcon name="add_comment" size={19} />
            </button>
            <button type="button" onClick={close} title={t("AiFloatingChat.closeLabel")} aria-label={t("AiFloatingChat.closeLabel")}>
              <MIcon name="close" size={21} />
            </button>
          </header>

          {(currentPageName || canShowPageGuide) && (
            <div className={styles.contextRow}>
              {/* 一行小字說明助手看得到哪一頁（不是徽章、不是內容區塊，不加底色） */}
              {currentPageName && (
                <p className={styles.contextLine}>
                  <MIcon name="web_asset" size={15} />
                  <span>{t("AiFloatingChat.contextViewingPage", { page: currentPageName })}</span>
                </p>
              )}
              {/* 隨時可以叫出這一頁的導覽 */}
              {canShowPageGuide && (
                <button type="button" className={styles.pageGuideBtn} onClick={showPageGuide} disabled={loading}>
                  <MIcon name="tour" size={16} />
                  {t("AiFloatingChat.pageGuideButton")}
                </button>
              )}
            </div>
          )}

          <div className={styles.messages} ref={scrollRef}>
            {messages.length === 0 ? (
              <div className={styles.emptyState}>
                <h2>{displayName(user, t)}{t("AiFloatingChat.greetingSuffix")}</h2>
                <p>{t("AiFloatingChat.emptyStatePrompt")}</p>
                {/* 能力要講出來，不然沒有人知道可以叫它指給你看、幫忙填表。
                    但它只是說明、不能點：做成一般的圓點清單，可點的只有下方建議問題
                    （原本白底細框的樣子像按鈕，常被誤點） */}
                <ul className={styles.capabilities}>
                  {CAPABILITIES.map((key) => (
                    <li key={key}>{t(key)}</li>
                  ))}
                </ul>
                {(canShowPageGuide || pageContext.suggestionKeys.length > 0) && (
                  <p className={styles.suggestionsLead}>{t("AiFloatingChat.suggestionsLead")}</p>
                )}
                <div className={styles.suggestions}>
                  {canShowPageGuide && (
                    <button type="button" onClick={showPageGuide}>
                      {t("AiFloatingChat.pageGuideQuestion")}
                    </button>
                  )}
                  {pageContext.suggestionKeys.map((key) => (
                    <button key={key} type="button" onClick={() => submitExternal(t(key))}>
                      {t(key)}
                    </button>
                  ))}
                </div>
              </div>
            ) : (
              shownMessages.map((message, index) => (
                <AssistantMessage
                  key={`${message.role}-${index}`}
                  message={message}
                  live={index === liveReplyIndex}
                  stale={index < lastUserIndex}
                  currentPath={location.pathname}
                  busy={loading}
                  onSend={submitExternal}
                  onOpenPage={assistant.openPage}
                  onFlowStep={assistant.openFlowStep}
                  onPointAt={assistant.pointAt}
                />
              ))
            )}
            {loading && !writingText && (
              <div className={`${styles.message} ${styles.messageAssistant}`}>
                <TypingIndicator statusKey={streamStatusKey(streaming?.tool)} />
              </div>
            )}
          </div>

          <footer className={styles.composerWrap}>
            <div className={styles.composer}>
              <textarea
                ref={inputRef}
                value={input}
                onChange={handleChange}
                onCompositionEnd={handleCompositionEnd}
                onKeyDown={handleKeyDown}
                placeholder={t("AiFloatingChat.composerPlaceholder")}
                rows={2}
                maxLength={MAX_ASSISTANT_QUESTION_CHARS}
                aria-describedby={limitHintId}
                disabled={loading}
              />
              {/* 已經打了幾個字，放在送出鈕旁邊；打滿時變色，讓人知道為什麼打不進去了 */}
              <span
                className={`${styles.composerCount} ${input.length >= MAX_ASSISTANT_QUESTION_CHARS ? styles.composerCountFull : ""}`}
                aria-hidden="true"
              >
                {input.length}/{MAX_ASSISTANT_QUESTION_CHARS}
              </span>
              <button type="button" onClick={() => submit()} disabled={loading || !input.trim()} aria-label={t("AiFloatingChat.sendMessageAriaLabel")}>
                <MIcon name="arrow_upward" size={20} />
              </button>
            </div>
            <small>{t("AiFloatingChat.aiDisclaimer")}</small>
            {/* 螢幕閱讀器在輸入框上唸的是這句固定的話，不是每打一個字就變的數字 */}
            <span id={limitHintId} className={styles.srOnly}>
              {t("AiFloatingChat.composerLimitHint", { max: MAX_ASSISTANT_QUESTION_CHARS })}
            </span>
          </footer>
        </aside>
      )}

      <PageHelpHint
        enabled={hasPageTour && !presence.open && !loading && !fabNotice}
        pageKey={pageTourId}
        userId={user?.id}
        onActivate={startPageTour}
      />

      {!presence.open && (
        /* 章魚學士本身就是按鈕：點擊只負責打開助手，章魚只回應游標移上去與摸頭 */
        <button
          ref={fabRef}
          type="button"
          className={styles.fab}
          onClick={() => onOpenChange(true)}
          title={t("AiFloatingChat.assistantName")}
          aria-label={t(fabNotice ? "AiFloatingChat.openAssistantUnreadAriaLabel" : "AiFloatingChat.openAssistantAriaLabel")}
          data-guide="request-ai-helper-button"
        >
          {/* 待機時偶爾往左走幾步（最多 8 格 = 24px）；整隻章魚一起移動，走到哪點到哪都會打開助手 */}
          <OctoPet activity={fabActivity} walkRange={8} className={styles.fabOcto} />
        </button>
      )}
    </div>
  );
}
