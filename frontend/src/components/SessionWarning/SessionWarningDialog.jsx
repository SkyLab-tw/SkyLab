/**
 * SessionWarningDialog
 * 練習階段警告對話框，依 warn_reason 分兩種：
 * - auto_stop：機器即將自動關機（課程時段緩衝或練習額度）。
 *   練習額度與課堂時段型都可由機器擁有者自助延長。
 * - expiry：機器即將到期停用。對話框內不能直接延長，擁有者到機器的「進階設定 › 生命週期」送出延期申請。
 */
import { useRef, useState } from "react";
import { toast } from "sonner";
import { useTranslation } from "react-i18next";
import MIcon from "../MIcon";
import Modal from "../Modal/Modal";
import { ResourcesService } from "../../services/resources";
import useDialogPresence from "../../hooks/useDialogPresence";
import styles from "./SessionWarningDialog.module.scss";

// 區分是哪一筆警告：同一台機器在不同截止時間會是不同事件，
// 延長回來時要用它確認目前顯示的還是按鈕當下那一筆
function warningKey(status) {
  const deadline = status.warn_reason === "expiry" ? status.expiry_at : status.auto_stop_at;
  return `${status.vmid}:${status.warn_reason ?? ""}:${deadline ?? ""}`;
}

// 用學生在資源清單看得到的機器名稱辨識是哪一台；後端還沒回名稱時才退回 VMID，
// 標題與文案一律用不分 VM／容器的說法，避免把容器寫成 VM
function machineLabel(status) {
  return typeof status.name === "string" && status.name ? status.name : `VM #${status.vmid}`;
}

// 剩餘時間沒拿到數字時用「?」佔位，仍以 count 傳入讓英文選複數形（「?」不是 1，
// 會選到複數），不要再用 hours／minutes 變數，否則 i18next 無法挑單數形
function countParams(value) {
  return { count: typeof value === "number" ? value : "?" };
}

export default function SessionWarningDialog({ status, onClose }) {
  const { t } = useTranslation("common");
  const [extending, setExtending] = useState(false);
  // 關閉時保留最後一筆狀態，先播放離場動畫再卸載
  const presence = useDialogPresence(status);
  const shown = presence.item;
  const shownKeyRef = useRef(null);

  if (!presence.open) return null;

  // 每次渲染同步記下目前顯示的警告，讓延長請求回來時能和按鈕當下那一筆比對
  shownKeyRef.current = warningKey(shown);

  const isExpiry = shown.warn_reason === "expiry";

  const handleExtend = async () => {
    const extendedKey = warningKey(shown);
    setExtending(true);
    try {
      const result = await ResourcesService.extendSession(shown.vmid);
      toast.success(
        result.extended_minutes % 60 === 0
          ? t("SessionWarningDialog.extended", { count: result.extended_minutes / 60 })
          : t("SessionWarningDialog.extendedMinutes", { count: result.extended_minutes }),
      );
      // 延長期間目前顯示的警告若已換成下一筆，不要關掉新的警告；
      // 還顯示著按鈕當下那一筆時才關閉
      if (shownKeyRef.current === extendedKey) onClose();
    } catch (e) {
      toast.error(e?.message ?? t("SessionWarningDialog.extendFailed"));
    } finally {
      setExtending(false);
    }
  };

  /* Esc、點遮罩或按 × 關閉對話框；警告在顯示當下就已記為已看過，關閉後不會重複出現 */
  return (
    <Modal
      role="alertdialog"
      closing={presence.closing}
      busy={extending}
      onClose={onClose}
      closeButton
      dividers={false}
      icon={
        <span className={isExpiry ? styles.iconExpiry : styles.iconAutoStop}>
          <MIcon name={isExpiry ? "event_busy" : "schedule"} size={20} />
        </span>
      }
      title={isExpiry ? t("SessionWarningDialog.expiryTitle") : t("SessionWarningDialog.autoStopTitle")}
      description={
        isExpiry ? (
          <>
            {t("SessionWarningDialog.expiryPrefix", { label: machineLabel(shown) })}
            <strong className={styles.emphasis}>{t("SessionWarningDialog.expiryHours", countParams(shown.hours_until_expiry))}</strong>
            {t("SessionWarningDialog.expirySuffix")}
          </>
        ) : (
          <>
            {t("SessionWarningDialog.autoStopPrefix", { label: machineLabel(shown) })}
            <strong className={styles.emphasis}>{t("SessionWarningDialog.autoStopMinutes", countParams(shown.minutes_until_stop))}</strong>
            {t("SessionWarningDialog.autoStopSuffix")}
          </>
        )
      }
      actions={!isExpiry && shown.can_extend ? (
        <button
          type="button"
          className={styles.btnPrimary}
          disabled={extending}
          onClick={handleExtend}
        >
          <MIcon name="autorenew" size={16} spin={extending} />
          {t("SessionWarningDialog.extendUsageTime")}
        </button>
      ) : null}
    />
  );
}
