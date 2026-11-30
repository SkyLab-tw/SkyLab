import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import { WebLinksAddon } from "@xterm/addon-web-links";
import "@xterm/xterm/css/xterm.css";
import { AuthStorage } from "../../../services/auth";
import { useAuth } from "../../../contexts/AuthContext";
import { recordMachineUse } from "../../../services/recentMachines";
import { wsBaseUrl } from "../../../utils/wsUrl";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import useConsoleKeyboard, { isKeyboardLockSupported } from "../../../hooks/useConsoleKeyboard";
import { useToast } from "../../../hooks/useToast";
import styles from "./ConsoleDialog.module.scss";

/* 保留瀏覽器的剪貼簿動作：Ctrl+Shift+V、Shift+Insert 觸發 paste、Ctrl+Insert 觸發 copy，
   xterm 由這兩個事件貼上與複製選取文字 */
function keepsBrowserClipboard(event) {
  if (event.altKey || event.metaKey) return false;
  if (event.key === "Insert") return event.ctrlKey || event.shiftKey;
  return event.ctrlKey && event.shiftKey && event.code === "KeyV";
}

/* 終端機慣例的 Ctrl+Shift+C（Chrome 原本是檢查元素） */
function isCopyShortcut(event) {
  return event.type === "keydown" && event.ctrlKey && event.shiftKey
    && !event.altKey && !event.metaKey && event.code === "KeyC";
}

export default function TerminalDialog({ resource, onClose }) {
  const { user } = useAuth();
  const { t } = useTranslation("personal");
  const toast = useToast();
  const [status, setStatus]       = useState("connecting");
  const [error, setError]         = useState("");
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [closing, setClosing] = useState(false);
  /* 終端目前的格數是別人調的：畫面可能比自己的視窗大，外框要能捲動 */
  const [sharedSize, setSharedSize] = useState(false);

  // 先播放離場動畫，再通知父層卸載
  function handleClose() {
    if (closing) return;
    setClosing(true);
    setTimeout(onClose, 150);
  }
  const termDivRef  = useRef(null);
  const termRef     = useRef(null);
  const dialogRef   = useRef(null);
  const titleId     = useId();

  useConsoleKeyboard(termDivRef, { active: status === "connected", allowDefault: keepsBrowserClipboard });

  useEffect(() => {
    const handler = () => setIsFullscreen(!!document.fullscreenElement);
    document.addEventListener("fullscreenchange", handler);
    return () => document.removeEventListener("fullscreenchange", handler);
  }, []);

  function toggleFullscreen() {
    if (!document.fullscreenElement) dialogRef.current?.requestFullscreen?.();
    else document.exitFullscreen?.();
  }

  useEffect(() => {
    const el = termDivRef.current;
    if (!el || !resource?.vmid) return;

    let isAlive = true;
    let pingInterval = null;
    let isReady = false;
    /* 套用別人調的大小、或自己正要明講大小時，不讓 onResize 再送一次 */
    let quietResize = false;
    /* 目前的格數是別人調的（跟自己視窗放得下的不同） */
    let foreignSize = false;

    const term = new Terminal({
      cursorBlink: true,
      fontSize: 14,
      fontFamily: 'Menlo, Monaco, "Courier New", monospace',
      theme: { background: "#1e1e1e", foreground: "#d4d4d4", cursor: "#ffffff" },
      scrollback: 5000,
      convertEol: true,
    });

    const fitAddon = new FitAddon();
    term.loadAddon(fitAddon);
    term.loadAddon(new WebLinksAddon());
    term.open(el);

    term.attachCustomKeyEventHandler((event) => {
      if (!isCopyShortcut(event)) return true;
      if (term.hasSelection()) {
        const text = term.getSelection();
        /* 非 https 沒有 Clipboard API；明講複製失敗，Ctrl+Insert 走 copy 事件不受限 */
        if (!navigator.clipboard?.writeText) toast.error(t("TerminalDialog.copyFailed"));
        else navigator.clipboard.writeText(text).catch(() => toast.error(t("TerminalDialog.copyFailed")));
      }
      return false;
    });

    termRef.current = term;

    /* 還沒連上、也還沒收到別人的大小時，先照自己的視窗排好 */
    setTimeout(() => {
      if (isReady || foreignSize) return;
      try { fitAddon.fit(); } catch {}
    }, 100);

    /* events=1：告訴後端這個頁面看得懂控制事件（別人調了終端大小），後端才會送 */
    const token   = AuthStorage.getAccessToken() ?? "";
    const ws      = new WebSocket(`${wsBaseUrl()}/ws/terminal/${resource.vmid}?token=${encodeURIComponent(token)}&events=1`);
    ws.binaryType = "arraybuffer";

    function markForeignSize(value) {
      foreignSize = value;
      setSharedSize(value);
      /* 別人的畫面比視窗大時外框可以捲；換回自己的大小後外框不能捲，
         捲過的位置要歸零，否則整個終端會停在歪掉的位置 */
      if (!value) {
        el.scrollTop = 0;
        el.scrollLeft = 0;
      }
    }

    /* 跟著別人的大小之後畫面可能比視窗大：把外框捲到看得到游標那一列的位置 */
    function revealCursor() {
      const screen = el.querySelector(".xterm-screen");
      if (!isAlive || !foreignSize || !screen) return;
      const rowHeight = screen.offsetHeight / term.rows;
      const cursorBottom = (term.buffer.active.cursorY + 1) * rowHeight;
      el.scrollLeft = 0;
      el.scrollTop = Math.max(0, cursorBottom - el.clientHeight);
    }

    function sendSize() {
      if (ws.readyState === WebSocket.OPEN && isReady) ws.send(`1:${term.cols}:${term.rows}:`);
    }

    /* 一台機器的終端只有一個大小，以最後調整的人為準：
       把終端排成自己視窗放得下的大小，並告訴後端（後端會通知其他正在看的人） */
    function claimSize() {
      quietResize = true;
      try { fitAddon.fit(); } catch {}
      quietResize = false;
      markForeignSize(false);
      sendSize();
    }

    /* 別人調了大小：跟著改成一樣的格數，排版才會跟對方一致；這不算自己調的，不回報 */
    function followSize(cols, rows) {
      if (cols !== term.cols || rows !== term.rows) {
        quietResize = true;
        try { term.resize(cols, rows); } catch {}
        quietResize = false;
      }
      const own = fitAddon.proposeDimensions();
      markForeignSize(!own || own.cols !== cols || own.rows !== rows);
      /* 等 xterm 照新的格數排好版面再算位置 */
      requestAnimationFrame(revealCursor);
    }

    /* 文字框如果是控制事件（帶 type 的 JSON 物件）就處理掉並回 true；不是就回 false */
    function handleEvent(text) {
      if (text[0] !== "{") return false;
      let event;
      try { event = JSON.parse(text); } catch { return false; }
      if (typeof event?.type !== "string") return false;
      /* 看不懂的事件略過不印：後端之後加新事件時，舊頁面不該把它印到終端上 */
      if (event.type === "size") {
        const { cols, rows } = event;
        if (Number.isInteger(cols) && Number.isInteger(rows) && cols > 0 && rows > 0) followSize(cols, rows);
      }
      return true;
    }

    ws.onopen = () => {
      pingInterval = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN && isReady) ws.send("2");
      }, 30000);
    };

    ws.onmessage = (e) => {
      if (!isAlive) return;
      /* 後端的終端輸出一律是二進位框，控制事件才用文字框。
         不是控制事件的文字框照樣當輸出，相容把輸出當文字送的伺服器（截圖與影片用的假後端） */
      const isText = typeof e.data === "string";
      if (isText && handleEvent(e.data)) return;
      const data = isText ? e.data : new Uint8Array(e.data);
      const isOK = isText ? data.startsWith("OK") : (data[0] === 79 && data[1] === 75);
      if (isReady || !isOK) {
        term.write(data);
        return;
      }

      isReady = true;
      setStatus("connected");
      recordMachineUse(user?.id, resource.vmid);
      const takeOver = () => requestAnimationFrame(() => requestAnimationFrame(() => {
        if (!isAlive) return;
        term.focus();
        claimSize();
      }));
      /* OK 後面跟著後端替這台機器保留的輸出（關掉視窗前的畫面）。
         它是照當時的終端大小印的，要等畫完才換成自己的大小，否則排版會亂 */
      const replay = data.slice(2);
      if (replay.length) term.write(replay, takeOver);
      else takeOver();
    };

    ws.onerror = () => { if (isAlive) { setStatus("error"); setError(t("TerminalDialog.connectFailed")); } };
    ws.onclose = (e) => { if (isAlive) { setStatus("disconnected"); setError(e.code === 1000 ? t("TerminalDialog.connectionClosed") : t("TerminalDialog.connectionLost")); } };

    term.onData((d) => {
      if (ws.readyState !== WebSocket.OPEN || !isReady) return;
      /* 別人調過大小之後自己開始打字：換回自己視窗的大小 */
      if (foreignSize) claimSize();
      ws.send(`0:${new TextEncoder().encode(d).length}:${d}`);
    });

    term.onResize(() => {
      if (quietResize) return;
      markForeignSize(false);
      sendSize();
    });

    let resizeTimer = null;
    const onResize = () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => { try { fitAddon.fit(); } catch {} }, 50);
    };
    window.addEventListener("resize", onResize);
    const ro = new ResizeObserver(onResize);
    ro.observe(el);

    return () => {
      isAlive = false;
      clearTimeout(resizeTimer);
      clearInterval(pingInterval);
      window.removeEventListener("resize", onResize);
      ro.disconnect();
      term.dispose();
      ws.close();
    };
  }, [resource?.vmid]);

  return (
    /* 畫面型：蓋過 AI 助手，鍵盤全部交給終端機（Tab 補全、vim 的 Esc），所以 Esc 不關；
       點到視窗旁邊也不關（誤點會打斷正在做的事），只能按標題列的 × */
    <Modal
      ref={dialogRef}
      bare
      layer="screen"
      backdropClose={false}
      size="lg"
      className={styles.dialog}
      closing={closing}
      onClose={handleClose}
      aria-labelledby={titleId}
    >
      <div className={styles.header}>
        <span className={styles.headerIcon}><MIcon name="terminal" size={18} /></span>
        <span className={styles.headerTitleGroup}>
          <span id={titleId} className={styles.headerTitle}>{t("TerminalDialog.titlePrefix", { name: resource.name })}</span>
          <span className={`${styles.statusDot} ${styles[`dot_${status}`]}`} />
          <span className={styles.statusText}>{t(STATUS_LABEL[status])}</span>
        </span>
        {status === "connected" && (
          <>
            <button type="button" className={`${styles.headerBtn} ${styles.headerBtnDanger}`} title={t("TerminalDialog.clear")} onClick={() => termRef.current?.clear()}>
              <MIcon name="delete_sweep" size={16} />
            </button>
            <button type="button" className={`${styles.headerBtn} ${styles.headerBtnDanger}`} title={t("TerminalDialog.reset")} onClick={() => termRef.current?.reset()}>
              <MIcon name="restart_alt" size={16} />
            </button>
          </>
        )}
        <button type="button" className={styles.headerBtn} title={isFullscreen ? t("TerminalDialog.exitFullscreen") : t(isKeyboardLockSupported() ? "TerminalDialog.fullscreenKeyboardHint" : "TerminalDialog.fullscreen")} onClick={toggleFullscreen}>
          <MIcon name={isFullscreen ? "fullscreen_exit" : "fullscreen"} size={16} />
        </button>
        <button type="button" className={styles.closeBtn} onClick={handleClose} aria-label={t("Modal.close", { ns: "common" })}>
          <MIcon name="close" size={18} />
        </button>
      </div>

      <div className={styles.terminalArea}>
        <div ref={termDivRef} className={styles.terminalWrap} data-shared-size={sharedSize ? "" : undefined} />
        {status !== "connected" && (
          <div className={styles.terminalOverlay}>
            {status === "connecting" && (
              <>
                <span className={styles.terminalOverlayIcon}><MIcon name="terminal" size={40} /></span>
                <span className={styles.terminalOverlayTitle}>{t("TerminalDialog.connecting")}</span>
                <span className={styles.terminalOverlayDesc}>{t("TerminalDialog.connectingDesc", { name: resource.name })}</span>
              </>
            )}
            {status === "error" && (
              <>
                <span className={`${styles.terminalOverlayIcon} ${styles.terminalOverlayIconError}`}><MIcon name="error_outline" size={40} /></span>
                <span className={styles.terminalOverlayTitle}>{t("TerminalDialog.connectFailedTitle")}</span>
                <span className={styles.terminalOverlayDesc}>{error}</span>
              </>
            )}
            {status === "disconnected" && (
              <>
                <span className={`${styles.terminalOverlayIcon} ${styles.terminalOverlayIconMuted}`}><MIcon name="link_off" size={40} /></span>
                <span className={styles.terminalOverlayTitle}>{t("TerminalDialog.disconnectedTitle")}</span>
                <span className={styles.terminalOverlayDesc}>{error}</span>
              </>
            )}
          </div>
        )}
      </div>
    </Modal>
  );
}

const STATUS_LABEL = {
  connecting:   "TerminalDialog.statusConnecting",
  connected:    "TerminalDialog.statusConnected",
  disconnected: "TerminalDialog.statusDisconnected",
  error:        "TerminalDialog.statusError",
};
