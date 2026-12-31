import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./ResourceMgmtPage.module.scss";
import PowerMenu from "../../../components/PowerMenu/PowerMenu";
import BatchBar, { BatchAction, BatchDivider } from "../../../components/DataToolbar/BatchBar";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { useToast } from "../../../hooks/useToast";
import { useTrashedToast } from "../../../hooks/useTrashedToast";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { batchOutcomeCounts, ResourcesService, withBatchUnknownNotice } from "../../../services/resources";
import { joinClauses, joinList } from "../../../utils/joinList";
import { applicableVmids, summarizeFailureReasons } from "./batchActions";

/* 確認框裡最多列出幾台的名字，其餘寫「等 N 台」 */
const DELETE_NAME_PREVIEW = 5;

function useActions() {
  const { t } = useTranslation("resource");
  return {
    start:    { label: t("ResourceMgmtPage.actionStart"),    icon: "play_arrow",         tone: "ok" },
    shutdown: { label: t("ResourceMgmtPage.actionShutdown"), icon: "power_settings_new" },
    reboot:   { label: t("ResourceMgmtPage.actionReboot"),   icon: "replay" },
    stop:     { label: t("ResourceMgmtPage.actionStop"),     icon: "stop",               tone: "warn" },
    reset:    { label: t("ResourceMgmtPage.actionReset"),    icon: "restart_alt",        tone: "warn" },
    delete:   { label: t("ResourceMgmtPage.delete"),         icon: "delete" },
  };
}

/**
 * 資源管理的批量列（共用 DataToolbar／BatchBar 的資源版）。
 * - 動作只送給適用的機器（關機只送執行中的…），全都不適用就停用；略過幾台在提示與結果裡講明
 * - 常用的開機、關機放外面，重新啟動／強制停止／強制重置收進「更多」；刪除獨立放最右
 * - 走後端的批量 API（ResourcesService.batchActionInChunks），進度依分批回報
 *
 * @param {Array}    selected 勾選中的資源物件（要看 status 判斷適用與否）
 * @param {Function} onDone   (failedVmids: number[] | null, targets?: number[]) => void；null＝整批請求失敗，選取不動；targets 是這次實際送出的 vmid，頁面據此只移除成功的、保留失敗與進行中另外勾選的
 * @param {Function} onClear  清除選取
 */
export default function BatchActionBar({ selected, onDone, onClear }) {
  const { t } = useTranslation("resource");
  const toast = useToast();
  const trashedToast = useTrashedToast();
  const confirm = useConfirm();
  const actions = useActions();
  const [progress, setProgress] = useState(null); // { label, done, total }
  const [moreOpen, setMoreOpen] = useState(false);
  const more = useDialogPresence(moreOpen, 130);
  const moreBtnRef = useRef(null);
  const count = selected.length;
  /* 確認對話框開著時清單可能已刷新、勾選被清掉（全清時這條批量列會直接卸載）：
     送出前以當下仍勾著的機器為準 */
  const latestSelectedRef = useRef(selected);
  latestSelectedRef.current = selected;
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  if (count === 0) return null;

  const applicable = (action) => applicableVmids(selected, action);

  async function confirmed(action, vmids) {
    const label = actions[action].label;
    if (action === "delete") {
      const names = selected.filter((r) => vmids.includes(r.vmid)).map((r) => r.name || `VMID ${r.vmid}`);
      const preview = joinList(names.slice(0, DELETE_NAME_PREVIEW));
      const rest = names.length - DELETE_NAME_PREVIEW;
      return confirm({
        title: t("ResourceMgmtPage.batchDeleteTitle", { count: vmids.length }),
        message: `${t("ResourceMgmtPage.batchDeleteDesc")}\n${preview}${rest > 0 ? ` ${t("ResourceMgmtPage.batchDeleteNamesMore", { count: rest })}` : ""}`,
        confirmText: t("ResourceMgmtPage.confirmDelete"),
        danger: true,
      });
    }
    /* 強制停止／強制重置等同直接拔電，未存檔的資料會遺失：這兩個先確認 */
    if (action === "stop" || action === "reset") {
      return confirm({
        title: t("ResourceMgmtPage.batchForceTitle", { count: vmids.length, label }),
        message: t(action === "stop" ? "ResourceMgmtPage.batchForceStopDesc" : "ResourceMgmtPage.batchForceResetDesc"),
        confirmText: label,
        danger: true,
      });
    }
    return true;
  }

  async function run(action) {
    const vmids = applicable(action);
    if (!vmids.length || progress) return;
    if (!(await confirmed(action, vmids))) return;
    /* 只送確認過、而且當下仍勾著並適用的機器；確認期間消失或被取消勾選的不帶到 */
    if (!mountedRef.current) return;
    const current = latestSelectedRef.current;
    const stillApplicable = new Set(applicableVmids(current, action));
    const targets = vmids.filter((vmid) => stillApplicable.has(vmid));
    if (!targets.length) return;
    const label = actions[action].label;
    const skipped = current.length - targets.length;
    setProgress({ label, done: 0, total: targets.length });
    try {
      const res = await ResourcesService.batchActionInChunks(targets, action, {
        onProgress: ({ done, total }) => setProgress((prev) => prev && { ...prev, done, total }),
      });
      const results = res.results ?? [];
      const counts = batchOutcomeCounts(res);
      /* 登記在平台上的機器移到資源回收桶（提示上可以復原）；不論有沒有其他台失敗都要提示，
         失敗的台數與原因另外在下面說明，別讓已移走的機器只剩紅色提示、沒有復原入口 */
      const trashed = action === "delete"
        ? results.filter((item) => item.success && item.trashed)
        : [];
      if (trashed.length) {
        trashedToast({ items: trashed.map((item) => ({ kind: "resource", id: item.vmid })) });
      }
      /* 原因只列真正失敗的：結果未知的逾時原因不是失敗原因，混進去會誤導重試 */
      const failureReasons = () => {
        const { details, hidden } = summarizeFailureReasons(results.filter((item) => !item.unknown));
        if (!details.length) return null;
        const reasonParts = details.map((detail) => t("ResourceMgmtPage.batchFailureReasonItem", {
          vmid: detail.vmid, message: detail.message,
        }));
        if (hidden > 0) reasonParts.push(t("ResourceMgmtPage.batchFailureReasonsMore", { count: hidden }));
        return joinList(reasonParts);
      };
      if (counts.failed === 0 && counts.unknown === 0) {
        if (action === "delete") {
          /* 平台沒登記的直接排進刪除佇列；全部都進回收桶時 trashedToast 已說明，不用再跳成功提示 */
          const queued = counts.succeeded - trashed.length;
          if (queued > 0) toast.success(t("ResourceMgmtPage.batchSuccessToast", { count: queued, label }));
        } else {
          toast.success(skipped > 0
            ? t("ResourceMgmtPage.batchSuccessSkippedToast", { count: counts.succeeded, label, skipped })
            : t("ResourceMgmtPage.batchSuccessToast", { count: counts.succeeded, label }));
        }
      } else if (counts.unknown > 0) {
        /* 結果未知不是失敗：用 warning 說明仍在處理，狀態由 onDone 的重抓更新；
           失敗台數只算真正失敗的，未知的不保留勾選（後端仍在執行） */
        const base = counts.failed > 0
          ? t("ResourceMgmtPage.batchFailedKeptToast", { label, succeeded: counts.succeeded, failed: counts.failed })
          : skipped > 0
            ? t("ResourceMgmtPage.batchSuccessSkippedToast", { count: counts.succeeded, label, skipped })
            : t("ResourceMgmtPage.batchSuccessToast", { count: counts.succeeded, label });
        const reasons = failureReasons();
        toast.warning(withBatchUnknownNotice(t, reasons ? joinClauses([base, reasons]) : base, counts.unknown));
      } else {
        const base = t("ResourceMgmtPage.batchFailedKeptToast", { label, succeeded: counts.succeeded, failed: counts.failed });
        const reasons = failureReasons();
        /* 逐台的原因不能丟：整批請求失敗時 batchActionInChunks 也把原因放進 results，
           沒附在提示裡就只剩台數，重試也一樣失敗卻不知道為什麼 */
        if (reasons) toast.error(joinClauses([base, reasons]));
        else toast.error(base);
      }
      /* 只有真正失敗的保留勾選：結果未知的後端仍在執行，不留避免重送 */
      onDone(results.filter((item) => !item.success && !item.unknown).map((item) => item.vmid), targets);
    } catch (err) {
      toast.error(err?.message ?? t("ResourceMgmtPage.batchActionFailed"));
      onDone(null);
    } finally {
      setProgress(null);
    }
  }

  /* 適用台數少於勾選台數時，滑過說明會略過幾台；一台都不適用就停用 */
  function hintFor(action) {
    const n = applicable(action).length;
    if (n === 0) return t("ResourceMgmtPage.batchNotApplicable");
    return n < count ? t("ResourceMgmtPage.batchApplicableHint", { count: n, skipped: count - n }) : undefined;
  }

  function actionButton(action, danger = false) {
    const { label, icon } = actions[action];
    return (
      <BatchAction
        key={action}
        icon={icon}
        label={label}
        danger={danger}
        disabled={applicable(action).length === 0}
        title={hintFor(action)}
        onClick={() => run(action)}
      />
    );
  }

  return (
    <BatchBar
      countLabel={t("ResourceMgmtPage.selectedCount", { count })}
      onClear={onClear}
      progress={progress && {
        text: t("ResourceMgmtPage.batchRunning", { label: progress.label, done: progress.done, total: progress.total }),
        done: progress.done,
        total: progress.total,
      }}
      /* 「更多」選單開著時 Esc 是關選單的 */
      escapeToClear={!moreOpen}
    >
      {actionButton("start")}
      {actionButton("shutdown")}
      <div className={styles.menuWrap}>
        {more.open && (
          <PowerMenu
            title={t("ResourceMgmtPage.batchMore")}
            items={["reboot", "stop", "reset"].map((action) => ({
              action,
              ...actions[action],
              disabled: applicable(action).length === 0,
            }))}
            onControl={run}
            onClose={() => setMoreOpen(false)}
            anchorRef={moreBtnRef}
            closing={more.closing}
          />
        )}
        <BatchAction
          ref={moreBtnRef}
          icon="more_vert"
          label={t("ResourceMgmtPage.batchMore")}
          aria-haspopup="menu"
          aria-expanded={moreOpen}
          onClick={() => setMoreOpen((open) => !open)}
        />
      </div>
      <BatchDivider />
      {actionButton("delete", true)}
    </BatchBar>
  );
}
