/**
 * ScreenTab — 資源詳情的「畫面」分頁
 * LXC 放終端機、VM 放控制台，跟清單上「終端機／控制台」按鈕開的是同一個畫面，
 * 只是嵌在頁面裡而不是彈出視窗。離開這個分頁就斷線；LXC 的終端由後端替機器保留，
 * 切回來（或重新整理）會接回原本的畫面。
 */
import { useId, useRef } from "react";
import { useTranslation } from "react-i18next";
import styles from "./ResourceDetailPage.module.scss";
import screen from "./ScreenTab.module.scss";
import EmptyState from "../../../../components/EmptyState/EmptyState";
import LoadingState from "../../../../components/LoadingState/LoadingState";
import ErrorState from "../../../../components/ErrorState/ErrorState";
import NotFoundState from "../../../../components/ErrorState/NotFoundState";
import { isNotFound } from "../../../../services/api";
import { useLoadError } from "../../../../hooks/useQueryLoadState";
import { useResourceQuery } from "../../../../queries/resourceDetail";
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
  if (resource.status === "starting") return { icon: "hourglass_top", key: "starting" };
  if (resource.status !== "running") return { icon: "power_settings_new", key: "notRunning" };
  return null;
}

const usable = (resource) => resource != null && unavailableReason(resource) === null;

export default function ScreenTab({ vmid }) {
  const { t } = useTranslation("personal");
  const frameRef = useRef(null);
  const titleId = useId();

  const resourceQuery = useResourceQuery(vmid, {
    refetchInterval: (query) => (usable(query.state.data) ? LIST_REFRESH_INTERVAL : WAITING_REFRESH_INTERVAL),
  });
  const resource = resourceQuery.data ?? null;
  const { error } = useLoadError(resourceQuery);

  if (error) return isNotFound(error) ? <NotFoundState /> : <ErrorState />;
  if (!resource) return <LoadingState />;

  const reason = unavailableReason(resource);
  if (reason) {
    return (
      <div className={`${styles.card} ${screen.unavailable}`}>
        <EmptyState
          icon={reason.icon}
          title={t(`ScreenTab.${reason.key}Title`)}
          description={t(`ScreenTab.${reason.key}Desc`)}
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
