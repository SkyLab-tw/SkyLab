import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { AuthStorage } from "../../../services/auth";
import { useAuth } from "../../../contexts/AuthContext";
import { useToast } from "../../../hooks/useToast";
import { releaseModifiers, textToKeystrokes, typeKeystrokes } from "../../../utils/vncTypeText";
import { recordMachineUse } from "../../../services/recentMachines";
import { ResourcesService } from "../../../services/resources";
import ConsoleHeader from "../../../components/Console/ConsoleHeader";
import ConsoleOverlay from "../../../components/Console/ConsoleOverlay";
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

function detectMac() {
  if (typeof navigator === "undefined") return false;
  /* Chromium 的 userAgentData.platform 在 macOS 回報 "macOS"（小寫 m），比對要不分大小寫 */
  return /mac|iphone|ipad|ipod/i.test(navigator.userAgentData?.platform ?? navigator.platform ?? navigator.userAgent ?? "");
}

/* 跟網頁終端機同一組：Ctrl+Shift+V 貼上。macOS 的貼上鍵是 Cmd+V／Cmd+Shift+V，
   Ctrl+Shift+V 不會讓瀏覽器觸發貼上，所以 macOS 改認 Cmd 組合 */
function isPasteShortcut(event) {
  if (event.code !== "KeyV" || event.altKey) return false;
  if (detectMac()) return event.metaKey && !event.ctrlKey;
  return event.ctrlKey && event.shiftKey && !event.metaKey;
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
  const { t, i18n } = useTranslation("personal");
  const vncRef      = useRef(null);
  const surfaceRef  = useRef(null);
  const mountedRef  = useRef(true);
  const [connected, setConnected]       = useState(false);
  /* 畫面斷掉的原因：null 沒斷；"failed" 還沒連上就斷（連不上）；"lost" 連上之後才斷 */
  const [dropped, setDropped]           = useState(null);
  const everConnectedRef = useRef(false);
  /* 每按一次「重新連線」加一：重新拿一次連線資訊（票證只能用一次） */
  const [attempt, setAttempt]           = useState(0);
  /* 每拿到一次新的連線資訊加一：畫面照這個重建，網址剛好一樣也會重新連線；不能跟著 attempt 換，那時新票證還沒到 */
  const [screenKey, setScreenKey]       = useState(0);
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
  /* 讀剪貼簿（等權限詢問或網路回應）期間的標記：typing 只在開始打字時才設，
     等待期間重複按會再讀一次，兩輪打字就交錯了 */
  const readingClipboardRef = useRef(false);
  /* 全螢幕期間全站通知在全螢幕元素外、看不到，貼上相關的提示改畫在主控台裡 */
  const [pasteNotice, setPasteNotice] = useState(null);
  const pasteNoticeTimerRef = useRef(null);
  /* 使用者實際按著的修飾鍵（Ctrl／Shift／Alt 任一）；放開時叫醒等著開始打字的流程 */
  const modifiersHeldRef = useRef(false);
  /* 上一個按鍵事件之後還按著的修飾鍵（Ctrl／Shift／Alt／Meta 的位元遮罩） */
  const modifiersMaskRef = useRef(0);
  /* 借焦點給接收框期間有修飾鍵放開：keyup 落在接收框上，noVNC 只聽畫布的 keyup 收不到 */
  const modifierReleaseMissedRef = useRef(false);
  const releaseWaitersRef = useRef([]);
  /* 打字進度 { sent, total }；null 表示沒在打 */
  const [typing, setTyping] = useState(null);
  const canPaste = connected && !underTakeover;
  const pasteShortcutLabel = detectMac() ? "Cmd+V" : "Ctrl+Shift+V";

  /* 貼上快捷鍵保留瀏覽器的貼上動作（其他 Ctrl 組合照常擋下交給機器） */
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

  /* 貼上相關的提示：全螢幕時全站通知在全螢幕元素外看不到，改畫在主控台裡（跟全站通知一樣 4 秒消失）；
     非全螢幕照舊用全站通知 */
  function showPasteNotice(key, params, tone = "info") {
    const text = t(key, params);
    if (!document.fullscreenElement) {
      if (tone === "warning") toast.warning(text);
      else toast.info(text);
      return;
    }
    if (!mountedRef.current) return;
    setPasteNotice({ text, tone });
    window.clearTimeout(pasteNoticeTimerRef.current);
    pasteNoticeTimerRef.current = window.setTimeout(() => {
      if (mountedRef.current) setPasteNotice(null);
    }, 4000);
  }

  /* 貼上文字：不走 VNC 剪貼簿（要 PVE 設定＋機器裝 agent），改把文字當鍵盤輸入逐字打進去 */
  async function typeIntoMachine(text, { fromShortcut = false } = {}) {
    /* 已在打字時不開第二輪，免得兩輪交錯送鍵、舊的 controller 被蓋掉停不掉 */
    if (typingAbortRef.current) return;
    const { strokes, skipped } = textToKeystrokes(text);
    if (strokes.length === 0) {
      showPasteNotice(skipped > 0 ? "VncDialog.pasteUnsupported" : "VncDialog.pasteEmpty", undefined, "warning");
      return;
    }
    const controller = new AbortController();
    typingAbortRef.current = controller;
    setTyping({ sent: 0, total: strokes.length });
    /* 機器裡開著中文輸入法時字母會變成注音，程式沒辦法替使用者切，第一次貼上時先講 */
    if (!imeTipShown) {
      imeTipShown = true;
      showPasteNotice("VncDialog.pasteImeTip");
    }
    try {
      if (fromShortcut) await waitForModifiersReleased(controller.signal);
      const rfb = vncRef.current?.rfb;
      /* 等待與打字期間使用者的按鍵都被擋下（見下方），noVNC 沒收到 Ctrl／Shift 放開，這裡替它放開；
         macOS 用 Cmd 貼上時 Meta 還按著，放開前先送一次 Control 當遮蔽鍵，免得機器打開開始功能表／總覽 */
      releaseModifiers(rfb, { maskMeta: fromShortcut && detectMac() });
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
      showPasteNotice("VncDialog.pasteSkipped", { count: skipped }, "warning");
    }
  }

  function stopTyping() {
    typingAbortRef.current?.abort();
  }

  async function handlePasteButton() {
    /* 打字中這顆鈕是停止：用 ref 判斷（typing state 要等畫面更新才有，ref 是同步的） */
    if (typingAbortRef.current) {
      stopTyping();
      return;
    }
    /* 讀剪貼簿等待期間再按一次不重讀，免得兩輪打字交錯 */
    if (readingClipboardRef.current) return;
    readingClipboardRef.current = true;
    /* 讀剪貼簿只在 HTTPS／localhost 且瀏覽器允許時可用；不行就教使用者改按快捷鍵（那條路不需要權限） */
    let text;
    try {
      if (typeof navigator.clipboard?.readText !== "function") throw new Error("unsupported");
      text = await navigator.clipboard.readText();
    } catch {
      showPasteNotice("VncDialog.pasteUseShortcut", { shortcut: pasteShortcutLabel });
      vncRef.current?.focus?.();
      return;
    } finally {
      readingClipboardRef.current = false;
    }
    vncRef.current?.focus?.();
    typeIntoMachine(text);
  }

  /* 在畫面上按貼上快捷鍵（Ctrl+Shift+V，macOS 是 Cmd+V）：把焦點借給看不見的文字框，
     讓瀏覽器把剪貼簿內容貼到那裡，onPaste 拿到文字後立刻把焦點還給畫面。V 這個鍵不讓 noVNC 送進機器 */
  useEffect(() => {
    if (!canPaste) return undefined;

    const releaseWaiters = () => {
      const waiters = releaseWaitersRef.current;
      releaseWaitersRef.current = [];
      waiters.forEach((resolve) => resolve());
    };
    /* 每個按鍵事件都帶著「事件之後還按著哪些修飾鍵」，放開 Ctrl 的 keyup 其 ctrlKey 為 false */
    const trackModifiers = (event) => {
      const mask = (event.ctrlKey ? 1 : 0) | (event.shiftKey ? 2 : 0) | (event.altKey ? 4 : 0) | (event.metaKey ? 8 : 0);
      /* 借焦點期間有修飾鍵從按著變成放開，那顆的 keyup 落在接收框上、noVNC 收不到；
         記下來，等全部放開時補一次放開，免得逾時還焦點時還按著別顆、最後一顆放開時
         只補得到那顆，前面放開的那顆卡在機器裡 */
      if (document.activeElement === pasteCatcherRef.current && (modifiersMaskRef.current & ~mask) !== 0) {
        modifierReleaseMissedRef.current = true;
      }
      modifiersMaskRef.current = mask;
      modifiersHeldRef.current = mask !== 0;
      if (!modifiersHeldRef.current) {
        releaseWaiters();
        /* 正在打字（貼上成功、等使用者放開修飾鍵）時 typeIntoMachine 會自己放開一次，這裡不重複 */
        if (modifierReleaseMissedRef.current && !typingAbortRef.current) {
          modifierReleaseMissedRef.current = false;
          releaseModifiers(vncRef.current?.rfb, { maskMeta: detectMac() });
        }
      }
    };
    /* 切到別的視窗就收不到 keyup，當成已放開 */
    const onWindowBlur = () => {
      modifiersHeldRef.current = false;
      modifiersMaskRef.current = 0;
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
        if (document.activeElement !== catcher) return;
        vncRef.current?.focus?.();
        /* 焦點借給接收框期間放開的修飾鍵落在接收框上，noVNC 只聽畫布的 keyup 收不到；
           還按著的等使用者放開時由 trackModifiers 補一次；這裡只處理全部都放開了的情況 */
        if (!modifiersHeldRef.current) releaseModifiers(vncRef.current?.rfb, { maskMeta: detectMac() });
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
      window.clearTimeout(pasteNoticeTimerRef.current);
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
    setDropped(null);
    everConnectedRef.current = false;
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
        if (!ticket) {
          setError(t("VncDialog.connectFailed"));
          return;
        }
        /* 只帶票證：要連 PVE 的哪個 port 由後端記著，不採用瀏覽器給的。
           lang 是使用者選的介面語言（瀏覽器 WebSocket 不能自訂
           Accept-Language 標頭），後端關線原因等文字才會用選的語言 */
        const url = `${wsBaseUrl()}/ws/vnc/${resource.vmid}?token=${encodeURIComponent(token)}&vnc_ticket=${encodeURIComponent(ticket)}&lang=${encodeURIComponent(i18n.language ?? "zh-TW")}`;
        /* 慢的請求可能在逾時提示出現後才成功：拿到連線資訊就清掉提示，不讓紅字壓在可用的畫面上 */
        setError("");
        setVncTicket(ticket);
        setWsUrl(url);
        setScreenKey((n) => n + 1);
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
    /* 語言變了要重新拿票證重連：舊連線的 lang 還是切換前的語言 */
  }, [resource?.vmid, attempt, i18n.language]);

  function toggleFullscreen() {
    if (!document.fullscreenElement) frameRef?.current?.requestFullscreen?.();
    else document.exitFullscreen?.();
  }

  const status = error || dropped === "failed" ? "error"
    : dropped === "lost" ? "disconnected"
      : connected ? "connected" : "connecting";

  const actions = [
    connected && !underTakeover && {
      key: "cad",
      icon: "keyboard",
      label: "Ctrl+Alt+Del",
      title: "Ctrl+Alt+Del",
      showLabel: true,
      collapsible: true,
      onClick: () => {
        vncRef.current?.sendCtrlAltDel?.();
        vncRef.current?.focus?.();
      },
    },
    canPaste && {
      key: "paste",
      icon: typing ? "stop_circle" : "content_paste",
      label: typing
        ? t("VncDialog.pasteTyping", { percent: Math.floor((typing.sent / typing.total) * 100) })
        : t("VncDialog.pasteText"),
      title: typing ? t("VncDialog.pasteStop") : t("VncDialog.pasteTextHint", { shortcut: pasteShortcutLabel }),
      showLabel: true,
      collapsible: true,
      testId: "vnc-paste-text",
      onClick: handlePasteButton,
    },
    {
      key: "fullscreen",
      icon: isFullscreen ? "fullscreen_exit" : "fullscreen",
      label: t(isFullscreen ? "VncDialog.exitFullscreen" : "VncDialog.fullscreen"),
      title: isFullscreen ? undefined : t(isKeyboardLockSupported() ? "VncDialog.fullscreenKeyboardHint" : "VncDialog.fullscreen"),
      onClick: toggleFullscreen,
    },
  ].filter(Boolean);

  const reconnect = { label: t("VncDialog.reconnect"), onClick: () => setAttempt((n) => n + 1) };

  return (
    <>
      <ConsoleHeader
        icon="desktop_windows"
        kind={t("VncDialog.kind")}
        title={resource.name}
        titleId={titleId}
        status={status}
        statusLabel={t(STATUS_LABEL[status])}
        actions={actions}
        keepFocus
        onClose={onClose}
      />

      <div className={styles.vncWrap}>
        {status === "connecting" && (
          <ConsoleOverlay
            icon="desktop_windows"
            title={t("VncDialog.connecting")}
            description={t("VncDialog.connectingDesc", { name: resource.name })}
          />
        )}
        {status === "error" && (
          <ConsoleOverlay
            icon="error_outline"
            tone="error"
            title={t("VncDialog.connectFailedTitle")}
            description={error || t("VncDialog.connectFailed")}
            action={reconnect}
          />
        )}
        {status === "disconnected" && (
          <ConsoleOverlay icon="link_off" tone="muted" title={t("VncDialog.disconnectedTitle")} description={t("VncDialog.connectionLost")} action={reconnect} />
        )}
        {takeover.open && <TakeoverOverlay closing={takeover.closing} />}
        {pasteNotice && (
          <div
            data-testid="vnc-paste-notice"
            role={pasteNotice.tone === "warning" ? "alert" : "status"}
            style={{
              position: "absolute",
              top: 12,
              left: "50%",
              transform: "translateX(-50%)",
              maxWidth: "calc(100% - 32px)",
              padding: "8px 14px",
              borderRadius: 8,
              background: pasteNotice.tone === "warning" ? "#8a3324" : "#24406b",
              color: "#fff",
              fontSize: 14,
              lineHeight: 1.5,
              textAlign: "center",
              zIndex: 10,
              pointerEvents: "none",
              boxShadow: "0 4px 16px rgba(0, 0, 0, 0.35)",
            }}
          >
            {pasteNotice.text}
          </div>
        )}
        {wsUrl && (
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
              key={screenKey}
              ref={vncRef}
              url={wsUrl}
              password={vncTicket}
              /* 老師接管時不送鍵盤與滑鼠；真正的攔截在後端，這裡讓畫面行為與提示一致 */
              viewOnly={underTakeover}
              style={{ width: "100%", height: "100%" }}
              /* 對話框常開在游標底下，連上就主動給焦點；之後點畫面拿焦點，游標離開不收回 */
              onConnect={() => {
                if (!mountedRef.current) return;
                everConnectedRef.current = true;
                setConnected(true);
                recordMachineUse(user?.id, resource.vmid);
                vncRef.current?.focus?.();
              }}
              onDisconnect={() => {
                if (!mountedRef.current) return;
                setConnected(false);
                setDropped(everConnectedRef.current ? "lost" : "failed");
              }}
              scaleViewport
              background="var(--color-code-bg)"
            />
          </div>
        )}
      </div>
    </>
  );
}

const STATUS_LABEL = {
  connecting:   "VncDialog.statusConnecting",
  connected:    "VncDialog.statusConnected",
  disconnected: "VncDialog.statusDisconnected",
  error:        "VncDialog.statusError",
};
