import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import { WebLinksAddon } from "@xterm/addon-web-links";
import "@xterm/xterm/css/xterm.css";
import { AuthStorage } from "../../../services/auth";
import { useAuth } from "../../../contexts/AuthContext";
import { recordMachineUse } from "../../../services/recentMachines";
import { wsBaseUrl } from "../../../utils/wsUrl";
import ConsoleHeader from "../../../components/Console/ConsoleHeader";
import ConsoleOverlay from "../../../components/Console/ConsoleOverlay";
import useConsoleKeyboard, { isKeyboardLockSupported } from "../../../hooks/useConsoleKeyboard";
import { useToast } from "../../../hooks/useToast";
import { copyText } from "../../../utils/copyText";
import styles from "./ConsoleDialog.module.scss";

/* 保留瀏覽器的剪貼簿動作：Ctrl+Shift+V、Shift+Insert 觸發 paste、Ctrl+Insert 觸發 copy，
   xterm 由這兩個事件貼上與複製選取文字 */
function keepsBrowserClipboard(event) {
  if (event.altKey || event.metaKey) return false;
  if (event.key === "Insert") return event.ctrlKey || event.shiftKey;
  return event.ctrlKey && event.shiftKey && event.code === "KeyV";
}

/* xterm 的配色要在程式裡給：從色票讀，跟程式碼區塊同一組深底（亮暗主題都一樣） */
function codeTheme() {
  const css = getComputedStyle(document.documentElement);
  const token = (name) => css.getPropertyValue(name).trim() || undefined;
  return {
    background: token("--color-code-bg"),
    foreground: token("--color-code-text"),
    cursor: token("--color-code-text"),
  };
}

/* 終端機慣例的 Ctrl+Shift+C（Chrome 原本是檢查元素） */
function isCopyShortcut(event) {
  return event.type === "keydown" && event.ctrlKey && event.shiftKey
    && !event.altKey && !event.metaKey && event.code === "KeyC";
}

/* xterm 收到終端查詢時自動產生的回應：裝置屬性（…c）、游標位置（…R）、
   裝置狀態（…n）、模式查詢回報（…$y），以及 DCS／OSC 回應。
   這些不是使用者打字：多人共用時不該搶終端大小，但仍要送給容器，
   只有一個用戶端連線時程式還需要收到回應。整段資料都要是這種
   回應才算，混入一般輸入就照使用者輸入處理。帶修飾鍵的 F3 會送
   \x1b[1;2R 這種和游標位置回報一樣的形狀，所以也只略過搶大小、不丟資料。 */
function isTerminalAutoResponse(data) {
  if (typeof data !== "string" || data.length === 0) return false;
  let index = 0;
  while (index < data.length) {
    if (data[index] !== "\x1b") return false;
    const next = data[index + 1];
    if (next === "[") {
      /* CSI：參數位元組都小於 0x40，終止位元組在 0x40～0x7e */
      let end = index + 2;
      while (end < data.length && !(data.charCodeAt(end) >= 0x40 && data.charCodeAt(end) <= 0x7e)) end += 1;
      if (end >= data.length) return false;
      const params = data.slice(index + 2, end);
      const final = data[end];
      if (final === "c") {
        /* 裝置屬性回報：\x1b[?1;2c、\x1b[>0;276;0c 等 */
      } else if (final === "R" && /^\??\d+(;\d+)?$/.test(params)) {
        /* 游標位置回報：\x1b[1;1R、\x1b[?1;1R */
      } else if (final === "n" && /^\d+$/.test(params)) {
        /* 裝置狀態回報：\x1b[0n */
      } else if (final === "y" && /^\??\d+(;\d+)?\$$/.test(params)) {
        /* 模式查詢回報：\x1b[?25;1$y */
      } else {
        return false;
      }
      index = end + 1;
    } else if (next === "P") {
      /* DCS 回應，以 ST（\x1b\\）結尾；沒結尾時整段剩下的都算這一個回應 */
      const terminator = data.indexOf("\x1b\\", index + 2);
      if (terminator === -1) return true;
      index = terminator + 2;
    } else if (next === "]") {
      /* OSC 回應，以 BEL 或 ST 結尾；沒結尾時整段剩下的都算這一個回應 */
      const bel = data.indexOf("\x07", index + 2);
      const terminator = data.indexOf("\x1b\\", index + 2);
      if (bel === -1 && terminator === -1) return true;
      if (terminator === -1 || (bel !== -1 && bel < terminator)) index = bel + 1;
      else index = terminator + 2;
    } else {
      return false;
    }
  }
  return index > 0;
}

/**
 * LXC 終端機的標題列與終端本體，不含外框：放進彈出視窗（TerminalDialog）或詳情頁的「畫面」分頁都可以。
 * 外框要是直欄的 flex 容器並給定高度，終端會撐滿標題列以下的空間。
 *
 * @param {{ vmid: number, name: string }} resource
 * @param frameRef 外框元素的 ref，全螢幕時整個外框（含標題列）一起放大
 * @param {string} titleId 標題的 id，外框要用 aria-labelledby 指過來時傳
 * @param {() => void} onClose 有傳才顯示 ×（彈出視窗用；分頁沒有關閉這回事）
 */
export default function TerminalConsole({ resource, frameRef, titleId, onClose }) {
  const { user } = useAuth();
  const { t, i18n } = useTranslation("personal");
  const toast = useToast();
  const [status, setStatus]       = useState("connecting");
  const [error, setError]         = useState("");
  const [isFullscreen, setIsFullscreen] = useState(false);
  /* 每按一次「重新連線」加一，連線的 effect 跟著重跑 */
  const [attempt, setAttempt] = useState(0);
  /* 終端目前的格數是別人調的：畫面可能比自己的視窗大，外框要能捲動 */
  const [sharedSize, setSharedSize] = useState(false);
  /* 全螢幕期間全站通知在全螢幕元素外、看不到，複製失敗的提示改畫在終端裡 */
  const [copyNotice, setCopyNotice] = useState(null);
  const copyNoticeTimerRef = useRef(null);
  const mountedRef = useRef(true);

  const termDivRef  = useRef(null);
  const areaRef     = useRef(null);
  const termRef     = useRef(null);

  useConsoleKeyboard(termDivRef, { active: status === "connected", allowDefault: keepsBrowserClipboard });

  useEffect(() => {
    const handler = () => setIsFullscreen(!!document.fullscreenElement);
    document.addEventListener("fullscreenchange", handler);
    return () => document.removeEventListener("fullscreenchange", handler);
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      window.clearTimeout(copyNoticeTimerRef.current);
    };
  }, []);

  /* 複製失敗的提示：全螢幕時全站通知在全螢幕元素外看不到，改畫在終端裡（跟全站通知一樣 4 秒消失）；
     非全螢幕照舊用全站通知 */
  function showCopyFailed() {
    if (!document.fullscreenElement) {
      toast.error(t("TerminalDialog.copyFailed"));
      return;
    }
    if (!mountedRef.current) return;
    setCopyNotice(t("TerminalDialog.copyFailed"));
    window.clearTimeout(copyNoticeTimerRef.current);
    copyNoticeTimerRef.current = window.setTimeout(() => {
      if (mountedRef.current) setCopyNotice(null);
    }, 4000);
  }

  function toggleFullscreen() {
    if (!document.fullscreenElement) frameRef?.current?.requestFullscreen?.();
    else document.exitFullscreen?.();
  }

  useEffect(() => {
    const el = termDivRef.current;
    if (!el || !resource?.vmid) return;

    let isAlive = true;
    setStatus("connecting");
    setError("");
    let pingInterval = null;
    let isReady = false;
    /* 重播保留的輸出還在畫的時候：xterm 會回答裡面的終端查詢，這些回應不是使用者輸入，
       不能送進容器，否則發問的程式早就結束了，回應會變成打在提示字元上的亂碼 */
    let replaying = false;
    /* 套用別人調的大小、或自己正要明講大小時，不讓 onResize 再送一次 */
    let quietResize = false;
    /* 目前的格數是別人調的（跟自己視窗放得下的不同） */
    let foreignSize = false;

    /* 資料來自 PVE termproxy 的真 PTY，換行轉換由 PTY（termios）處理：不要開 convertEol，
       否則全螢幕程式用單獨的 LF 往下移一列時，游標會被拉回行首 */
    const term = new Terminal({
      cursorBlink: true,
      fontSize: 14,
      fontFamily: 'Menlo, Monaco, "Courier New", monospace',
      theme: codeTheme(),
      scrollback: 5000,
    });

    const fitAddon = new FitAddon();
    term.loadAddon(fitAddon);
    term.loadAddon(new WebLinksAddon());
    term.open(el);

    term.attachCustomKeyEventHandler((event) => {
      if (!isCopyShortcut(event)) return true;
      if (term.hasSelection()) {
        const text = term.getSelection();
        /* 非 https 沒有 Clipboard API 時改走舊式複製，Ctrl+Insert 走 copy 事件不受限 */
        copyText(text).then((copied) => {
          if (!copied) showCopyFailed();
        });
      }
      return false;
    });

    termRef.current = term;

    /* 還沒連上、也還沒收到別人的大小時，先照自己的視窗排好 */
    setTimeout(() => {
      if (isReady || foreignSize) return;
      try { fitAddon.fit(); } catch {}
    }, 100);

    /* events=1：告訴後端這個頁面看得懂控制事件（別人調了終端大小），後端才會送。
       lang 是使用者選的介面語言（瀏覽器 WebSocket 不能自訂 Accept-Language
       標頭），後端關線原因等文字才會用選的語言 */
    const token   = AuthStorage.getAccessToken() ?? "";
    const ws      = new WebSocket(`${wsBaseUrl()}/ws/terminal/${resource.vmid}?token=${encodeURIComponent(token)}&events=1&lang=${encodeURIComponent(i18n.language ?? "zh-TW")}`);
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
      if (replay.length) {
        replaying = true;
        term.write(replay, () => { replaying = false; takeOver(); });
      } else takeOver();
    };

    /* 還沒連上就斷：當成連不上；連上之後才斷：斷線（後端會替機器保留畫面，重新連線會接回來） */
    ws.onerror = () => { if (isAlive && !isReady) { setStatus("error"); setError(t("TerminalDialog.connectFailed")); } };
    ws.onclose = (e) => {
      if (!isAlive) return;
      if (!isReady) {
        setStatus("error");
        setError(t("TerminalDialog.connectFailed"));
        return;
      }
      setStatus("disconnected");
      setError(e.code === 1000 ? t("TerminalDialog.connectionClosed") : t("TerminalDialog.connectionLost"));
    };

    term.onData((d) => {
      if (ws.readyState !== WebSocket.OPEN || !isReady || replaying) return;
      /* 別人調過大小之後自己開始打字：換回自己視窗的大小。
         xterm 自動回答終端查詢時不是打字，不搶大小，但回應仍要送給容器 */
      if (foreignSize && !isTerminalAutoResponse(d)) claimSize();
      ws.send(`0:${new TextEncoder().encode(d).length}:${d}`);
    });

    term.onResize(() => {
      if (quietResize) return;
      markForeignSize(false);
      sendSize();
    });

    /* 觀察外層 .terminalArea，不要觀察 .terminalWrap：跟著別人的較大格數時 .terminalWrap
       會出現捲軸，捲軸會縮小它的 content box，觀察它就會誤判成視窗變小，把大小搶回自己的。
       外層不出現捲軸，只有視窗真的變大變小，外層的寬高才會變 */
    const area = areaRef.current;
    let lastAreaSize = null;
    let resizeTimer = null;
    const onResize = () => {
      clearTimeout(resizeTimer);
      resizeTimer = setTimeout(() => {
        if (area) {
          const size = `${area.offsetWidth}x${area.offsetHeight}`;
          if (size === lastAreaSize) return;
          lastAreaSize = size;
        }
        try { fitAddon.fit(); } catch {}
      }, 50);
    };
    window.addEventListener("resize", onResize);
    const ro = new ResizeObserver(onResize);
    if (area) ro.observe(area);

    return () => {
      isAlive = false;
      clearTimeout(resizeTimer);
      clearInterval(pingInterval);
      window.removeEventListener("resize", onResize);
      ro.disconnect();
      term.dispose();
      ws.close();
    };
    /* 語言變了要重連：舊連線的 lang 還是切換前的語言 */
  }, [resource?.vmid, attempt, i18n.language]);

  /* 清掉、重設之後焦點留在終端，可以直接繼續打字 */
  function clearScreen() {
    termRef.current?.clear();
    termRef.current?.focus();
  }

  function resetTerminal() {
    termRef.current?.reset();
    termRef.current?.focus();
  }

  const actions = [
    status === "connected" && {
      key: "clear", icon: "delete_sweep", label: t("TerminalDialog.clear"), title: t("TerminalDialog.clearHint"),
      collapsible: true, danger: true, onClick: clearScreen,
    },
    status === "connected" && {
      key: "reset", icon: "restart_alt", label: t("TerminalDialog.reset"), title: t("TerminalDialog.resetHint"),
      collapsible: true, danger: true, onClick: resetTerminal,
    },
    {
      key: "fullscreen",
      icon: isFullscreen ? "fullscreen_exit" : "fullscreen",
      label: t(isFullscreen ? "TerminalDialog.exitFullscreen" : "TerminalDialog.fullscreen"),
      title: isFullscreen ? undefined : t(isKeyboardLockSupported() ? "TerminalDialog.fullscreenKeyboardHint" : "TerminalDialog.fullscreen"),
      onClick: toggleFullscreen,
    },
  ].filter(Boolean);

  const reconnect = { label: t("TerminalDialog.reconnect"), onClick: () => setAttempt((n) => n + 1) };

  return (
    <>
      <ConsoleHeader
        icon="terminal"
        kind={t("TerminalDialog.kind")}
        title={resource.name}
        titleId={titleId}
        status={status}
        statusLabel={t(STATUS_LABEL[status])}
        actions={actions}
        keepFocus
        onClose={onClose}
      />

      <div ref={areaRef} className={styles.terminalArea}>
        <div ref={termDivRef} className={styles.terminalWrap} data-shared-size={sharedSize ? "" : undefined} />
        {copyNotice && (
          <div
            data-testid="terminal-copy-notice"
            role="alert"
            style={{
              position: "absolute",
              top: 12,
              left: "50%",
              transform: "translateX(-50%)",
              maxWidth: "calc(100% - 32px)",
              padding: "8px 14px",
              borderRadius: 8,
              background: "#8a3324",
              color: "#fff",
              fontSize: 14,
              lineHeight: 1.5,
              textAlign: "center",
              zIndex: 10,
              pointerEvents: "none",
              boxShadow: "0 4px 16px rgba(0, 0, 0, 0.35)",
            }}
          >
            {copyNotice}
          </div>
        )}
        {status === "connecting" && (
          <ConsoleOverlay
            icon="terminal"
            title={t("TerminalDialog.connecting")}
            description={t("TerminalDialog.connectingDesc", { name: resource.name })}
          />
        )}
        {status === "error" && (
          <ConsoleOverlay icon="error_outline" tone="error" title={t("TerminalDialog.connectFailedTitle")} description={error} action={reconnect} />
        )}
        {status === "disconnected" && (
          <ConsoleOverlay icon="link_off" tone="muted" title={t("TerminalDialog.disconnectedTitle")} description={error} action={reconnect} />
        )}
      </div>
    </>
  );
}

const STATUS_LABEL = {
  connecting:   "TerminalDialog.statusConnecting",
  connected:    "TerminalDialog.statusConnected",
  disconnected: "TerminalDialog.statusDisconnected",
  error:        "TerminalDialog.statusError",
};
