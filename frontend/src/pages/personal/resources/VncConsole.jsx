import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { AuthStorage } from "../../../services/auth";
import { useAuth } from "../../../contexts/AuthContext";
import { useToast } from "../../../hooks/useToast";
import { releaseModifiers, textToKeystrokes, typeKeystrokes } from "../../../utils/vncTypeText";
import { recordMachineUse } from "../../../services/recentMachines";
import { ResourcesService } from "../../../services/resources";
import MIcon from "../../../components/MIcon";
import NoVncScreen from "../../../components/NoVncScreen/NoVncScreen";
import { useClassroomTakeover } from "../../../components/Classroom/ClassroomStudentLayer";
import useConsoleKeyboard, { isKeyboardLockSupported } from "../../../hooks/useConsoleKeyboard";
import useDialogPresence from "../../../hooks/useDialogPresence";
import TakeoverOverlay from "../../../components/Classroom/TakeoverOverlay";
import { wsBaseUrl } from "../../../utils/wsUrl";
import styles from "./ConsoleDialog.module.scss";

const CONSOLE_INFO_TIMEOUT_MS = 15000;
/* 焦點借給接收貼上的文字框後，瀏覽器沒觸發貼上（剪貼簿是圖片等）就在這之後還給畫面 */
const PASTE_CATCH_TIMEOUT_MS = 300;

/* 「輸入法請切英文」的提醒：這次開啟網頁只在第一次貼上時跳一次，之後不再打擾 */
let imeTipShown = false;

/* 跟網頁終端機同一組：Ctrl+Shift+V 貼上 */
function isPasteShortcut(event) {
  return event.ctrlKey && event.shiftKey && !event.altKey && !event.metaKey && event.code === "KeyV";
}

/* 接收貼上內容用的文字框：看不見、不佔位，但要能拿焦點（瀏覽器只把貼上內容交給可編輯元素） */
const PASTE_CATCHER_STYLE = {
  position: "absolute",
  width: 1,
  height: 1,
  padding: 0,
  border: 0,
  opacity: 0,
  pointerEvents: "none",
  resize: "none",
};

/**
 * VM 控制台（VNC）的標題列與遠端畫面，不含外框：放進彈出視窗（VncDialog）或詳情頁的「畫面」分頁都可以。
 * 外框要是直欄的 flex 容器並給定高度，遠端畫面會撐滿標題列以下的空間。
 *
 * @param {{ vmid: number, name: string }} resource
 * @param frameRef 外框元素的 ref，全螢幕時整個外框（含標題列）一起放大
 * @param {string} titleId 標題的 id，外框要用 aria-labelledby 指過來時傳
 * @param {() => void} onClose 有傳才顯示 ×（彈出視窗用；分頁沒有關閉這回事）
 */
export default function VncConsole({ resource, frameRef, titleId, onClose }) {
  const { user } = useAuth();
  const { t } = useTranslation("personal");
  const vncRef      = useRef(null);
  const surfaceRef  = useRef(null);
  const mountedRef  = useRef(true);
  const ownTitleId  = useId();
  const [connected, setConnected]       = useState(false);
  const [wsUrl, setWsUrl]               = useState("");
  const [vncTicket, setVncTicket]       = useState("");
  const [error, setError]               = useState("");
  const [isFullscreen, setIsFullscreen] = useState(false);
  const underTakeover = useClassroomTakeover(resource?.vmid);
  // 接管覆蓋層的進出場
  const takeover = useDialogPresence(underTakeover);
  const toast = useToast();
  const pasteCatcherRef = useRef(null);
  const pasteCatchTimerRef = useRef(null);
  const typingAbortRef = useRef(null);
  /* 使用者實際按著的修飾鍵（Ctrl／Shift／Alt 任一）；放開時叫醒等著開始打字的流程 */
  const modifiersHeldRef = useRef(false);
  const releaseWaitersRef = useRef([]);
  /* 打字進度 { sent, total }；null 表示沒在打 */
  const [typing, setTyping] = useState(null);
  const canPaste = connected && !underTakeover;

  /* Ctrl+Shift+V 保留瀏覽器的貼上動作（其他 Ctrl 組合照常擋下交給機器） */
  useConsoleKeyboard(surfaceRef, { active: connected, allowDefault: isPasteShortcut });

  /* 等使用者把 Ctrl／Shift 都放開再打字，不設逾時：按著不放時打出去的字會變成 Ctrl+Shift+字母。
     取消（關掉畫面、按停止）也會結束等待 */
  function waitForModifiersReleased(signal) {
    if (!modifiersHeldRef.current || signal.aborted) return Promise.resolve();
    return new Promise((resolve) => {
      releaseWaitersRef.current.push(resolve);
      signal.addEventListener("abort", resolve, { once: true });
    });
  }

  /* 貼上文字：不走 VNC 剪貼簿（要 PVE 設定＋機器裝 agent），改把文字當鍵盤輸入逐字打進去 */
  async function typeIntoMachine(text, { fromShortcut = false } = {}) {
    const { strokes, skipped } = textToKeystrokes(text);
    if (strokes.length === 0) {
      toast.warning(t(skipped > 0 ? "VncDialog.pasteUnsupported" : "VncDialog.pasteEmpty"));
      return;
    }
    const controller = new AbortController();
    typingAbortRef.current = controller;
    setTyping({ sent: 0, total: strokes.length });
    /* 機器裡開著中文輸入法時字母會變成注音，程式沒辦法替使用者切，第一次貼上時先講 */
    if (!imeTipShown) {
      imeTipShown = true;
      toast.info(t("VncDialog.pasteImeTip"));
    }
    try {
      if (fromShortcut) await waitForModifiersReleased(controller.signal);
      const rfb = vncRef.current?.rfb;
      /* 等待與打字期間使用者的按鍵都被擋下（見下方），noVNC 沒收到 Ctrl／Shift 放開，這裡替它放開 */
      releaseModifiers(rfb);
      await typeKeystrokes(rfb, strokes, {
        signal: controller.signal,
        onProgress: (sent, total) => {
          if (mountedRef.current) setTyping({ sent, total });
        },
      });
    } finally {
      if (typingAbortRef.current === controller) typingAbortRef.current = null;
      if (mountedRef.current) setTyping(null);
    }
    if (!controller.signal.aborted && skipped > 0 && mountedRef.current) {
      toast.warning(t("VncDialog.pasteSkipped", { count: skipped }));
    }
  }

  function stopTyping() {
    typingAbortRef.current?.abort();
  }

  async function handlePasteButton() {
    if (typing) {
      stopTyping();
      return;
    }
    /* 讀剪貼簿只在 HTTPS／localhost 且瀏覽器允許時可用；不行就教使用者改按快捷鍵（那條路不需要權限） */
    let text;
    try {
      if (typeof navigator.clipboard?.readText !== "function") throw new Error("unsupported");
      text = await navigator.clipboard.readText();
    } catch {
      toast.info(t("VncDialog.pasteUseShortcut"));
      vncRef.current?.focus?.();
      return;
    }
    vncRef.current?.focus?.();
    typeIntoMachine(text);
  }

  /* 在畫面上按 Ctrl+Shift+V：把焦點借給看不見的文字框，讓瀏覽器把剪貼簿內容貼到那裡，
     onPaste 拿到文字後立刻把焦點還給畫面。V 這個鍵不讓 noVNC 送進機器 */
  useEffect(() => {
    if (!canPaste) return undefined;

    const releaseWaiters = () => {
      const waiters = releaseWaitersRef.current;
      releaseWaitersRef.current = [];
      waiters.forEach((resolve) => resolve());
    };
    /* 每個按鍵事件都帶著「事件之後還按著哪些修飾鍵」，放開 Ctrl 的 keyup 其 ctrlKey 為 false */
    const trackModifiers = (event) => {
      modifiersHeldRef.current = event.ctrlKey || event.shiftKey || event.altKey;
      if (!modifiersHeldRef.current) releaseWaiters();
    };
    /* 切到別的視窗就收不到 keyup，當成已放開 */
    const onWindowBlur = () => {
      modifiersHeldRef.current = false;
      releaseWaiters();
    };

    const onKey = (event) => {
      trackModifiers(event);
      if (!surfaceRef.current?.contains(event.target)) return;

      /* 打字中（含等待放開修飾鍵）：使用者的按鍵不送進機器，免得混進貼上的內容；
         按著 Shift 的自動重複也不會再把 Shift 送進去 */
      if (typingAbortRef.current) {
        event.stopPropagation();
        event.preventDefault();
        return;
      }

      if (event.type !== "keydown" || !isPasteShortcut(event) || event.repeat) return;
      if (event.target === pasteCatcherRef.current) return;
      event.stopPropagation();
      const catcher = pasteCatcherRef.current;
      if (!catcher) return;
      catcher.value = "";
      catcher.focus({ preventScroll: true });
      window.clearTimeout(pasteCatchTimerRef.current);
      pasteCatchTimerRef.current = window.setTimeout(() => {
        if (document.activeElement === catcher) vncRef.current?.focus?.();
      }, PASTE_CATCH_TIMEOUT_MS);
    };

    window.addEventListener("keydown", onKey, true);
    window.addEventListener("keyup", onKey, true);
    window.addEventListener("blur", onWindowBlur);
    return () => {
      window.removeEventListener("keydown", onKey, true);
      window.removeEventListener("keyup", onKey, true);
      window.removeEventListener("blur", onWindowBlur);
      window.clearTimeout(pasteCatchTimerRef.current);
      releaseWaiters();
    };
  }, [canPaste]);

  /* 關掉對話框或被老師接管就停止打字 */
  useEffect(() => {
    if (!canPaste) typingAbortRef.current?.abort();
  }, [canPaste]);
  useEffect(() => () => typingAbortRef.current?.abort(), []);

  function handleCaughtPaste(event) {
    event.preventDefault();
    window.clearTimeout(pasteCatchTimerRef.current);
    const text = event.clipboardData?.getData("text/plain") ?? "";
    vncRef.current?.focus?.();
    typeIntoMachine(text, { fromShortcut: true });
  }

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const handler = () => setIsFullscreen(!!document.fullscreenElement);
    document.addEventListener("fullscreenchange", handler);
    return () => document.removeEventListener("fullscreenchange", handler);
  }, []);

  useEffect(() => {
    if (!resource?.vmid) return;
    /* vmid 換掉或卸載都會先跑 cleanup 把 cancelled 設為 true，舊請求的回呼就此作廢 */
    let cancelled = false;

    setConnected(false);
    setWsUrl("");
    setVncTicket("");
    setError("");

    const timeoutId = window.setTimeout(() => {
      if (cancelled) return;
      setError(t("VncDialog.timeoutError"));
    }, CONSOLE_INFO_TIMEOUT_MS);

    ResourcesService.getConsole(resource.vmid)
      .then((data) => {
        if (cancelled) return;
        window.clearTimeout(timeoutId);
        const token  = AuthStorage.getAccessToken() ?? "";
        const ticket = data.ticket ?? "";
        const port   = data.port   ?? "";
        if (!ticket) {
          setError(t("VncDialog.connectFailed"));
          return;
        }
        let url = `${wsBaseUrl()}/ws/vnc/${resource.vmid}?token=${encodeURIComponent(token)}&vnc_ticket=${encodeURIComponent(ticket)}`;
        if (port) url += `&vnc_port=${encodeURIComponent(port)}`;
        /* 慢的請求可能在逾時提示出現後才成功：拿到連線資訊就清掉提示，不讓紅字壓在可用的畫面上 */
        setError("");
        setVncTicket(ticket);
        setWsUrl(url);
      })
      .catch((e) => {
        if (cancelled) return;
        window.clearTimeout(timeoutId);
        setError(e.message ?? t("VncDialog.fetchInfoFailed"));
      });

    return () => {
      cancelled = true;
      window.clearTimeout(timeoutId);
    };
  }, [resource?.vmid]);

  function toggleFullscreen() {
    if (!document.fullscreenElement) frameRef?.current?.requestFullscreen?.();
    else document.exitFullscreen?.();
  }

  /* 工具列按鈕用滑鼠按時不搶走遠端畫面的鍵盤焦點：按完直接繼續打字，不必再點畫面 */
  function keepScreenFocus(event) {
    event.preventDefault();
  }

  return (
    <>
      <div className={styles.header}>
        <span className={styles.headerIcon}><MIcon name="desktop_windows" size={18} /></span>
        <span className={styles.headerTitleGroup}>
          <span id={titleId ?? ownTitleId} className={styles.headerTitle}>{t("VncDialog.titlePrefix", { name: resource.name })}</span>
          <span className={`${styles.statusDot} ${connected ? styles.dot_connected : styles.dot_connecting}`} />
          <span className={styles.statusText}>{connected ? t("VncDialog.statusConnected") : t("VncDialog.statusConnecting")}</span>
        </span>
        {connected && (
          <button type="button" className={styles.headerBtn} title="Ctrl+Alt+Del" onMouseDown={keepScreenFocus} onClick={() => vncRef.current?.sendCtrlAltDel?.()}>
            <MIcon name="keyboard" size={16} />
            <span style={{ fontSize: 11 }}>Ctrl+Alt+Del</span>
          </button>
        )}
        {canPaste && (
          <button
            type="button"
            className={styles.headerBtn}
            data-testid="vnc-paste-text"
            title={typing ? t("VncDialog.pasteStop") : t("VncDialog.pasteTextHint")}
            onMouseDown={keepScreenFocus}
            onClick={handlePasteButton}
          >
            <MIcon name={typing ? "stop_circle" : "content_paste"} size={16} />
            <span style={{ fontSize: 11 }}>
              {typing
                ? t("VncDialog.pasteTyping", { percent: Math.floor((typing.sent / typing.total) * 100) })
                : t("VncDialog.pasteText")}
            </span>
          </button>
        )}
        <button type="button" className={styles.headerBtn} title={isFullscreen ? t("VncDialog.exitFullscreen") : t(isKeyboardLockSupported() ? "VncDialog.fullscreenKeyboardHint" : "VncDialog.fullscreen")} onMouseDown={keepScreenFocus} onClick={toggleFullscreen}>
          <MIcon name={isFullscreen ? "fullscreen_exit" : "fullscreen"} size={16} />
        </button>
        {onClose && (
          <button type="button" className={styles.closeBtn} onClick={onClose} aria-label={t("Modal.close", { ns: "common" })}>
            <MIcon name="close" size={18} />
          </button>
        )}
      </div>

      {error && (
        <div className={styles.statusBanner}>
          <MIcon name="error_outline" size={16} />{error}
        </div>
      )}

      {!error && !wsUrl && (
        <div className={styles.statusBanner}>
          <MIcon name="hourglass_empty" size={16} spin />{t("VncDialog.fetchingInfo")}
        </div>
      )}

      {wsUrl && (
        <div className={styles.vncWrap}>
          {takeover.open && <TakeoverOverlay closing={takeover.closing} />}
          <div ref={surfaceRef} className={styles.vncSurface}>
            <textarea
              ref={pasteCatcherRef}
              data-testid="vnc-paste-catcher"
              aria-hidden="true"
              tabIndex={-1}
              style={PASTE_CATCHER_STYLE}
              onPaste={handleCaughtPaste}
              onBlur={() => window.clearTimeout(pasteCatchTimerRef.current)}
            />
            <NoVncScreen
              ref={vncRef}
              url={wsUrl}
              password={vncTicket}
              style={{ width: "100%", height: "100%" }}
              /* 對話框常開在游標底下，連上就主動給焦點；之後點畫面拿焦點，游標離開不收回 */
              onConnect={() => {
                if (!mountedRef.current) return;
                setConnected(true);
                recordMachineUse(user?.id, resource.vmid);
                vncRef.current?.focus?.();
              }}
              onDisconnect={() => mountedRef.current && setConnected(false)}
              scaleViewport
              background="#1e1e1e"
            />
          </div>
        </div>
      )}
    </>
  );
}
