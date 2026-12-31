/**
 * ScreenTab — 資源詳情的「畫面」分頁
 * LXC 放終端機、VM 放控制台，跟清單上「終端機／控制台」按鈕開的是同一個畫面，
 * 只是嵌在頁面裡而不是彈出視窗。離開這個分頁就斷線；LXC 的終端由後端替機器保留，
 * 切回來（或重新整理）會接回原本的畫面。
 * 機器關著時可以直接在這裡開機（跟首頁、我的資源「啟動並進入」同一套流程），開好畫面自己出現。
 */
import { useEffect, useId, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./ResourceDetailPage.module.scss";
import screen from "./ScreenTab.module.scss";
import EmptyState from "../../../../components/EmptyState/EmptyState";
import MIcon from "../../../../components/MIcon";
import LoadingState from "../../../../components/LoadingState/LoadingState";
import ErrorState from "../../../../components/ErrorState/ErrorState";
import NotFoundState from "../../../../components/ErrorState/NotFoundState";
import { isNotFound } from "../../../../services/api";
import { useLoadError } from "../../../../hooks/useQueryLoadState";
import { useResourceDetailCacheUpdater, useResourceQuery } from "../../../../queries/resourceDetail";
import { ensureMachineRunning } from "../../../../services/machineLaunch";
import { useToast } from "../../../../hooks/useToast";
import { LIST_REFRESH_INTERVAL } from "../../../../queries/queryClient";
import TerminalConsole from "../TerminalConsole";
import VncConsole from "../VncConsole";

/* 機器還不能用畫面時多久看一次狀態：開機完成後畫面要自己出現，不能讓人等到下一輪 30 秒 */
const WAITING_REFRESH_INTERVAL = 5000;

/* 現在不能用畫面的原因（判斷條件跟清單上「終端機／控制台」按鈕的停用條件一致）；可以用回 null */
function unavailableReason(resource) {
  if (resource.start_blocked_reason === "window_ended") {
    return { icon: "event_busy", key: "windowEnded" };
  }
  if (resource.start_blocked_reason === "window_not_started") {
    return { icon: "event", key: "windowNotStarted" };
  }
  if (resource.start_blocked_reason === "expired") {
    return { icon: "event_busy", key: "expired" };
  }
  if (resource.start_blocked_reason === "class_inactive") {
    return { icon: "event_busy", key: "classInactive" };
  }
  if (resource.status === "starting") return { icon: "hourglass_top", key: "starting" };
  if (resource.status !== "running") return { icon: "power_settings_new", key: "notRunning" };
  return null;
}

const usable = (resource) => resource != null && unavailableReason(resource) === null;

/* 能不能在這裡開機：同我的資源的「啟動並進入」，關機中、有開機權限才行（被共享的人可能沒有） */
const canPowerOn = (resource) => resource.status === "stopped" && resource.can_control !== false;

export default function ScreenTab({ vmid }) {
  const { t } = useTranslation("personal");
  const frameRef = useRef(null);
  const titleId = useId();

  const resourceQuery = useResourceQuery(vmid, {
    refetchInterval: (query) => (usable(query.state.data) ? LIST_REFRESH_INTERVAL : WAITING_REFRESH_INTERVAL),
  });
  const resource = resourceQuery.data ?? null;
  const { error } = useLoadError(resourceQuery);
  const detailCache = useResourceDetailCacheUpdater();
  const toast = useToast();
  const [powering, setPowering] = useState(false);
  const abortRef = useRef(null);

  useEffect(() => () => abortRef.current?.abort(), []);

  /* 送開機並等到執行中；開機中的說明由快取的 starting 帶出來，開好就換成畫面 */
  async function powerOn() {
    const controller = new AbortController();
    abortRef.current = controller;
    setPowering(true);
    try {
      const ready = await ensureMachineRunning(vmid, {
        signal: controller.signal,
        onStarting: (current) => {
          void detailCache.update({ ...current, status: "starting" }, { signal: controller.signal });
        },
      });
      if (!controller.signal.aborted && ready) {
        await detailCache.update(ready, { signal: controller.signal });
        /* 等不到 running 也要講：狀態回到未執行時按鈕會默默變回「開機」；
           還在 starting 時畫面已有「機器正在開機」，不用再提示 */
        if (!controller.signal.aborted && ready.status !== "running" && ready.status !== "starting") {
          toast.info(t("ScreenTab.launchStillStarting"));
        }
      }
    } catch (err) {
      if (!controller.signal.aborted) toast.error(err?.message ?? t("ScreenTab.powerOnFailed"));
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
        setPowering(false);
      }
    }
  }

  if (error) return isNotFound(error) ? <NotFoundState /> : <ErrorState />;
  if (!resource) return <LoadingState />;

  const reason = unavailableReason(resource);
  if (reason) {
    const powerable = reason.key === "notRunning" && canPowerOn(resource);
    return (
      <div className={`${styles.card} ${screen.unavailable}`}>
        <EmptyState
          icon={reason.icon}
          title={t(`ScreenTab.${reason.key}Title`)}
          description={powerable ? null : t(`ScreenTab.${reason.key}Desc`)}
          action={powerable && (
            <button type="button" className={styles.btnPrimary} disabled={powering} onClick={powerOn}>
              <MIcon name={powering ? "hourglass_top" : "play_arrow"} size={18} />
              {t(powering ? "ScreenTab.poweringOn" : "ScreenTab.powerOn")}
            </button>
          )}
        />
      </div>
    );
  }

  const Console = resource.type === "lxc" ? TerminalConsole : VncConsole;
  return (
    <div ref={frameRef} className={`${styles.card} ${screen.frame}`} role="region" aria-labelledby={titleId}>
      <Console resource={resource} frameRef={frameRef} titleId={titleId} />
    </div>
  );
}
