import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./Classroom.module.scss";
import Modal from "../Modal/Modal";
import ConsoleHeader from "../Console/ConsoleHeader";
import ConsoleOverlay from "../Console/ConsoleOverlay";
import NoVncScreen from "../NoVncScreen/NoVncScreen";
import { AuthStorage } from "../../services/auth";
import { ClassroomService } from "../../services/classroom";
import { wsBaseUrl } from "../../utils/wsUrl";
import { useToast } from "../../hooks/useToast";
import { useConfirm } from "../ConfirmDialog/ConfirmProvider";
import useConsoleKeyboard, { isKeyboardLockSupported } from "../../hooks/useConsoleKeyboard";

function sameUserId(a, b) {
  return a != null && b != null && String(a) === String(b);
}

/**
 * 教室觀看視窗：連 /ws/classroom/{session_id}/watch 的原生 RFB 資料面
 * （下游 security=None，不需 VNC ticket）。
 * - canControl：monitor 模式發起者可「接管/釋放」
 */
export default function ClassroomWatchDialog({
  sessionId,
  title,
  canControl = false,
  controllerUserId = null,
  currentUserId = null,
  onClose,
}) {
  const { t, i18n } = useTranslation("components");
  const toast = useToast();
  const confirm = useConfirm();
  const vncRef = useRef(null);
  const dialogRef = useRef(null);
  const surfaceRef = useRef(null);
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [connected, setConnected] = useState(false);
  /* 斷線的原因：null 還沒斷；"failed" 還沒連上就斷（連不上）；"lost" 連上之後才斷。
     不分這兩種的話斷線後會一直顯示「連線中」，但其實沒有連線在進行 */
  const [dropped, setDropped] = useState(null);
  const everConnectedRef = useRef(false);
  /* 每按一次「重新連線」加一，重新讀 token 並換 key 重建畫面 */
  const [attempt, setAttempt] = useState(0);
  const [screenKey, setScreenKey] = useState(0);
  /* 開啟時 session 可能已被別人接管：依建立回應的 controller_user_id 初始化，
     只有控制者是自己時才算「接管中」，否則畫面會顯示接管中卻送不進輸入 */
  const [controlling, setControlling] = useState(() => sameUserId(controllerUserId, currentUserId));
  const [controllerUserIdState, setControllerUserIdState] = useState(controllerUserId ?? null);
  const [controlBusy, setControlBusy] = useState(false);
  const [closing, setClosing] = useState(false);
  const titleId = useId();
  const closeTimerRef = useRef(null);
  /* 卸載清理只在掛載時綁一次，拿不到最新 state；用 ref 記住目前是否握有控制權、
     以及 handleClose 是否已經釋放過，避免重複送 release。 */
  const controllingRef = useRef(sameUserId(controllerUserId, currentUserId));
  const releasedRef = useRef(false);
  const releaseArgsRef = useRef({ canControl, sessionId });
  releaseArgsRef.current = { canControl, sessionId };

  useEffect(() => () => {
    /* 父層直接卸載（瀏覽器上一頁、站內導頁）不會經過 handleClose；
       仍握有控制權就在這裡釋放，否則學生的主控台會一直被鎖住。 */
    const { canControl: ctl, sessionId: sid } = releaseArgsRef.current;
    if (ctl && sid && controllingRef.current && !releasedRef.current) {
      releasedRef.current = true;
      ClassroomService.setControl(sid, "release").catch(() => {});
    }
    // 卸載時保險斷線，並清掉離場動畫的計時器
    vncRef.current?.disconnect?.();
    window.clearTimeout(closeTimerRef.current);
  }, []);

  /* 換到不同的 session 時，接管狀態要跟著建立回應重新初始化，
     不能沿用上一台機器的狀態 */
  useEffect(() => {
    const mine = sameUserId(controllerUserId, currentUserId);
    controllingRef.current = mine;
    setControlling(mine);
    setControllerUserIdState(controllerUserId ?? null);
    releasedRef.current = false;
    // 只在換 session 時重置；controllerUserId/currentUserId 是開啟當下的快照
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  /* 連線網址只在掛載與重新連線時重讀 token：token 每次 render 都重讀，
     續期後字串一變 NoVncScreen 就會斷線重連，畫面會閃一下。
     重新連線時一併換 screenKey，否則網址剛好一樣時 NoVncScreen 不會重建 */
  const [wsUrl, setWsUrl] = useState("");
  useEffect(() => {
    if (!sessionId) {
      setWsUrl("");
      return;
    }
    setConnected(false);
    setDropped(null);
    everConnectedRef.current = false;
    const token = AuthStorage.getAccessToken() || "";
    /* lang 是使用者選的介面語言（瀏覽器 WebSocket 不能自訂
       Accept-Language 標頭），後端關線原因等文字才會用選的語言 */
    setWsUrl(`${wsBaseUrl()}/ws/classroom/${sessionId}/watch?token=${encodeURIComponent(token)}&lang=${encodeURIComponent(i18n.language ?? "zh-TW")}`);
    setScreenKey((n) => n + 1);
    /* 語言變了要重建連線：舊網址的 lang 還是切換前的語言 */
  }, [sessionId, attempt, i18n.language]);

  const viewOnly = !(canControl && controlling);

  // 接管時鍵盤要全部交給學生畫面；只看畫面時按鍵本來就不送出
  useConsoleKeyboard(surfaceRef, { active: connected && !viewOnly });

  useEffect(() => {
    const handler = () => setIsFullscreen(!!document.fullscreenElement);
    document.addEventListener("fullscreenchange", handler);
    return () => document.removeEventListener("fullscreenchange", handler);
  }, []);

  function toggleFullscreen() {
    if (!document.fullscreenElement) dialogRef.current?.requestFullscreen?.();
    else document.exitFullscreen?.();
  }

  const handleControl = async () => {
    const action = controlling ? "release" : "take";
    /* 已有別人控制時，接管會直接取代對方的控制權：先確認，避免誤按就把
       正在示範的人擠下來 */
    if (action === "take" && controllerUserIdState != null && !sameUserId(controllerUserIdState, currentUserId)) {
      const ok = await confirm({
        title: t("ClassroomWatchDialog.takeoverConfirmTitle"),
        message: t("ClassroomWatchDialog.takeoverConfirmMessage"),
        confirmText: t("ClassroomWatchDialog.takeoverConfirmButton"),
        danger: true,
      });
      if (!ok) return;
    }
    setControlBusy(true);
    try {
      const updated = await ClassroomService.setControl(sessionId, action);
      controllingRef.current = action === "take";
      setControlling(action === "take");
      setControllerUserIdState(updated?.controller_user_id ?? (action === "take" ? currentUserId ?? null : null));
      // 接管後按鍵要立刻進學生畫面，不必再把滑鼠移出移入
      if (action === "take") vncRef.current?.focus?.();
    } catch (e) {
      toast.error(e?.message ?? t("ClassroomWatchDialog.controlToggleFailed"));
    } finally {
      setControlBusy(false);
    }
  };

  const handleClose = () => {
    if (closing) return;
    // 關閉前先釋放控制權，避免學生端持續被鎖定
    if (canControl && controlling && sessionId && !releasedRef.current) {
      releasedRef.current = true;
      ClassroomService.setControl(sessionId, "release").catch(() => {});
    }
    vncRef.current?.disconnect?.();
    // 先播放離場動畫，再通知父層卸載
    setClosing(true);
    closeTimerRef.current = window.setTimeout(onClose, 150);
  };

  const status = dropped === "failed" ? "error"
    : dropped === "lost" ? "disconnected"
      : connected ? "connected" : "connecting";
  const STATUS_LABEL = {
    connecting: "ClassroomWatchDialog.statusConnecting",
    connected: "ClassroomWatchDialog.statusConnected",
    disconnected: "ClassroomWatchDialog.statusDisconnected",
    error: "ClassroomWatchDialog.statusError",
  };
  const reconnectAction = {
    label: t("ClassroomWatchDialog.reconnect"),
    onClick: () => setAttempt((n) => n + 1),
  };

  /* 畫面型：蓋過 AI 助手；接管控制時鍵盤要全部交給學生畫面，所以 Esc 不關 */
  return (
    <Modal
      ref={dialogRef}
      bare
      layer="screen"
      size="xl"
      className={styles.dialog}
      closing={closing}
      onClose={handleClose}
      aria-labelledby={titleId}
    >
      {/* 按鈕用滑鼠按時不搶走學生畫面的鍵盤焦點（keepFocus） */}
      <ConsoleHeader
        icon="cast"
        tone="success"
        title={title || t("ClassroomWatchDialog.defaultTitle")}
        titleId={titleId}
        status={status}
        statusLabel={`${t(STATUS_LABEL[status])}${viewOnly ? "" : t("ClassroomWatchDialog.statusTakenOverSuffix")}`}
        actions={[
          canControl && {
            key: "control",
            icon: "back_hand",
            label: controlling ? t("ClassroomWatchDialog.releaseControl") : t("ClassroomWatchDialog.takeControl"),
            showLabel: true,
            collapsible: true,
            active: controlling,
            disabled: !connected || controlBusy,
            onClick: handleControl,
          },
          {
            key: "fullscreen",
            icon: isFullscreen ? "fullscreen_exit" : "fullscreen",
            label: isFullscreen ? t("ClassroomWatchDialog.exitFullscreen") : t("ClassroomWatchDialog.fullscreen"),
            title: isFullscreen
              ? undefined
              : t(isKeyboardLockSupported() ? "ClassroomWatchDialog.fullscreenKeyboardHint" : "ClassroomWatchDialog.fullscreen"),
            onClick: toggleFullscreen,
          },
        ].filter(Boolean)}
        keepFocus
        onClose={handleClose}
        closeLabel={t("ClassroomWatchDialog.closeTitle")}
      />

      <div className={styles.vncWrap}>
        {status === "connecting" && (
          <ConsoleOverlay icon="hourglass_empty" title={t("ClassroomWatchDialog.connecting")} />
        )}
        {status === "error" && (
          <ConsoleOverlay
            icon="error_outline"
            tone="error"
            title={t("ClassroomWatchDialog.connectFailedTitle")}
            description={t("ClassroomWatchDialog.connectFailed")}
            action={reconnectAction}
          />
        )}
        {status === "disconnected" && (
          <ConsoleOverlay
            icon="link_off"
            tone="muted"
            title={t("ClassroomWatchDialog.disconnectedTitle")}
            description={t("ClassroomWatchDialog.connectionLost")}
            action={reconnectAction}
          />
        )}
        {wsUrl && (
          <div ref={surfaceRef} className={styles.vncSurface}>
            {/* viewOnly 隨接管狀態切換，NoVncScreen 會即時套到連線上 */}
            <NoVncScreen
              key={screenKey}
              ref={vncRef}
              url={wsUrl}
              scaleViewport
              viewOnly={viewOnly}
              onConnect={() => {
                everConnectedRef.current = true;
                setConnected(true);
                setDropped(null);
              }}
              onDisconnect={() => {
                setConnected(false);
                setDropped(everConnectedRef.current ? "lost" : "failed");
                /* 斷線後控制權的顯示一併清掉，避免標題列還顯示「接管中」；
                   內部的 controllingRef 保留，關閉／卸載時仍會送 release */
                setControlling(false);
              }}
              style={{ width: "100%", height: "100%", background: "#000" }}
            />
          </div>
        )}
      </div>
    </Modal>
  );
}
