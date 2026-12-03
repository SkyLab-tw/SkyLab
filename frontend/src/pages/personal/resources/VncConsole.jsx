import { useCallback, useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { AuthStorage } from "../../../services/auth";
import { useAuth } from "../../../contexts/AuthContext";
import { recordMachineUse } from "../../../services/recentMachines";
import { ResourcesService } from "../../../services/resources";
import MIcon from "../../../components/MIcon";
import NoVncScreen from "../../../components/NoVncScreen/NoVncScreen";
import { useClassroomTakeover } from "../../../components/Classroom/ClassroomStudentLayer";
import useConsoleKeyboard, { isKeyboardLockSupported } from "../../../hooks/useConsoleKeyboard";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { useToast } from "../../../hooks/useToast";
import TakeoverOverlay from "../../../components/Classroom/TakeoverOverlay";
import { wsBaseUrl } from "../../../utils/wsUrl";
import styles from "./ConsoleDialog.module.scss";

const CONSOLE_INFO_TIMEOUT_MS = 15000;

/* 瀏覽器剪貼簿只在 https／localhost 且使用者允許時讀得到；讀不到就只留文字框讓使用者自己貼 */
function canReadBrowserClipboard() {
  return typeof navigator !== "undefined" && typeof navigator.clipboard?.readText === "function";
}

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
  const toast = useToast();
  const vncRef      = useRef(null);
  const surfaceRef  = useRef(null);
  const mountedRef  = useRef(true);
  const ownTitleId  = useId();
  const [connected, setConnected]       = useState(false);
  const [wsUrl, setWsUrl]               = useState("");
  const [vncTicket, setVncTicket]       = useState("");
  const [error, setError]               = useState("");
  const [isFullscreen, setIsFullscreen] = useState(false);
  /* 剪貼簿面板：文字經 RFB ClientCutText 送進機器剪貼簿（與 PVE noVNC 同一套做法），
     機器內複製的文字也會回填到同一個文字框 */
  const [clipboardOpen, setClipboardOpen]       = useState(false);
  const [clipboardText, setClipboardText]       = useState("");
  const [clipboardSent, setClipboardSent]       = useState(false);
  const [clipboardEnabled, setClipboardEnabled] = useState(true);
  const underTakeover = useClassroomTakeover(resource?.vmid);
  // 接管覆蓋層的進出場
  const takeover = useDialogPresence(underTakeover);

  useConsoleKeyboard(surfaceRef, { active: connected });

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
    setClipboardOpen(false);
    setClipboardSent(false);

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
        /* 後端由 VM 的 Display 設定（clipboard=vnc）判定；沒開時貼上會無聲無效，面板要提醒 */
        setClipboardEnabled(data.clipboard !== false);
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

  /* 機器內複製的文字回填到剪貼簿面板 */
  const handleGuestClipboard = useCallback((event) => {
    const text = event?.detail?.text;
    if (typeof text !== "string") return;
    setClipboardText(text);
    setClipboardSent(false);
  }, []);

  async function readBrowserClipboard() {
    try {
      const text = await navigator.clipboard.readText();
      setClipboardText(text);
      setClipboardSent(false);
    } catch {
      /* 權限被拒或非安全來源：明講讀不到，讓使用者直接貼進文字框 */
      toast.error(t("VncDialog.clipboardReadFailed"));
    }
  }

  function sendClipboard() {
    if (!clipboardText) return;
    vncRef.current?.clipboardPaste?.(clipboardText);
    setClipboardSent(true);
    /* 送進機器剪貼簿後下一步是在機器裡貼上，焦點直接還給遠端畫面 */
    vncRef.current?.focus?.();
  }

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
          <>
            <button type="button" className={styles.headerBtn} title="Ctrl+Alt+Del" onMouseDown={keepScreenFocus} onClick={() => vncRef.current?.sendCtrlAltDel?.()}>
              <MIcon name="keyboard" size={16} />
              <span style={{ fontSize: 11 }}>Ctrl+Alt+Del</span>
            </button>
            <button
              type="button"
              data-testid="vnc-clipboard-toggle"
              className={`${styles.headerBtn} ${clipboardOpen ? styles.headerBtnActive : ""}`}
              title={t("VncDialog.clipboard")}
              aria-expanded={clipboardOpen}
              onMouseDown={keepScreenFocus}
              onClick={() => setClipboardOpen((open) => !open)}
            >
              <MIcon name="content_paste" size={16} />
              <span>{t("VncDialog.clipboard")}</span>
            </button>
          </>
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
          {connected && clipboardOpen && (
            <div className={styles.clipboardPanel} role="region" aria-label={t("VncDialog.clipboard")}>
              {!clipboardEnabled && (
                <div className={styles.clipboardWarning}>
                  <MIcon name="warning" size={16} />
                  <span>{t("VncDialog.clipboardDisabled")}</span>
                </div>
              )}
              <textarea
                className={styles.clipboardTextarea}
                value={clipboardText}
                rows={5}
                spellCheck={false}
                placeholder={t("VncDialog.clipboardPlaceholder")}
                onChange={(e) => { setClipboardText(e.target.value); setClipboardSent(false); }}
              />
              <div className={styles.clipboardActions}>
                {canReadBrowserClipboard() && (
                  <button type="button" data-testid="vnc-clipboard-read" className={styles.clipboardBtnSecondary} onClick={readBrowserClipboard}>
                    <MIcon name="content_paste_go" size={16} />
                    {t("VncDialog.clipboardReadBrowser")}
                  </button>
                )}
                <button type="button" data-testid="vnc-clipboard-send" className={styles.clipboardBtnPrimary} disabled={!clipboardText} onClick={sendClipboard}>
                  <MIcon name="send" size={16} />
                  {t("VncDialog.clipboardSend")}
                </button>
              </div>
              <p className={styles.clipboardHint}>
                {clipboardSent ? t("VncDialog.clipboardSent") : t("VncDialog.clipboardHint")}
              </p>
            </div>
          )}
          {/* 鍵盤接管的範圍只到遠端畫面，剪貼簿面板的文字框照常可用瀏覽器快捷鍵 */}
          <div ref={surfaceRef} className={styles.vncSurface}>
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
              onClipboard={handleGuestClipboard}
              scaleViewport
              background="#1e1e1e"
            />
          </div>
        </div>
      )}
    </>
  );
}
