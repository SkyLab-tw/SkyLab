import { useTranslation } from "react-i18next";
import MIcon from "../MIcon";
import Modal from "../Modal/Modal";
import { useAuth } from "../../contexts/AuthContext";
import useDialogPresence from "../../hooks/useDialogPresence";
import { useJobDetailQuery } from "../../queries/jobs";
import { useQueryView } from "../../hooks/useQueryLoadState";
import { JOB_STATUS_META_KEYS, JobLoading } from "./JobRow";
import styles from "./Jobs.module.scss";
import { formatDate, formatDateTime, formatExpiryDate } from "../../utils/formatDate";
import { canTeachUser } from "../../utils/roles";

const fmt = (iso) => formatDateTime(iso);

/* 後端 extra 的時間欄位是 ISO 字串，顯示時轉成全站統一的日期格式 */
const ISO_DATETIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;
const ISO_DATE = /^\d{4}-\d{2}-\d{2}$/;

/* 機器到期日另附本地時間的實際截止時刻（後端以到期日 00:00 UTC 為界） */
const EXPIRY_DATE_KEYS = new Set(["expiry_date"]);

/* 顯卡清單以卡名文字呈現（不是 JSON），空清單要顯示「無」以免看不出申請拿掉顯卡 */
const GPU_LIST_KEYS = new Set(["current_gpus", "requested_gpus"]);

const formatExtraValue = (v, t, key) => {
  if (v === null || v === undefined || v === "") return "—";
  if (typeof v === "boolean") return v ? t("JobDetailDialog.boolYes") : t("JobDetailDialog.boolNo");
  if (GPU_LIST_KEYS.has(key) && Array.isArray(v)) {
    if (v.length === 0) return t("JobDetailDialog.extraGpuNone");
    return v
      .map((gpu) => (typeof gpu === "string" ? gpu : gpu?.label || gpu?.mapping_id))
      .filter(Boolean)
      .join(" + ");
  }
  if (typeof v === "object") return JSON.stringify(v, null, 2);
  if (typeof v === "string" && ISO_DATETIME.test(v)) return formatDateTime(v);
  if (typeof v === "string" && ISO_DATE.test(v)) {
    return EXPIRY_DATE_KEYS.has(key) ? formatExpiryDate(v)?.text ?? "—" : formatDate(v);
  }
  return String(v);
};

/* 已在上方時間區塊「完成」顯示的欄位（刪除為 completed_at、範本任務為 finished_at），詳細裡不重複列 */
const HIDDEN_EXTRA_KEYS = new Set(["completed_at", "finished_at"]);

/* extra 欄位的 key → 顯示名稱的翻譯 key（EXTRA_LABEL_KEYS 為模組層級常數，無法呼叫 hook） */
const EXTRA_LABEL_KEYS = {
  vmid: "JobDetailDialog.extraVmid",
  resource_vmid: "JobDetailDialog.extraVmid",
  node: "JobDetailDialog.extraNode",
  name: "JobDetailDialog.extraName",
  purge: "JobDetailDialog.extraPurge",
  force: "JobDetailDialog.extraForce",
  provisioning_status: "JobDetailDialog.extraProvisioningStatus",
  task_type: "JobDetailDialog.extraTaskType",
  payload: "JobDetailDialog.extraPayload",
  result: "JobDetailDialog.extraResult",
  target_node: "JobDetailDialog.extraTargetNode",
  started_at: "JobDetailDialog.extraStartedAt",
  finished_at: "JobDetailDialog.extraFinishedAt",
  hostname: "JobDetailDialog.extraHostname",
  template_name: "JobDetailDialog.extraTemplateName",
  raw_status: "JobDetailDialog.extraRawStatus",
  resource_type: "JobDetailDialog.extraResourceType",
  cores: "JobDetailDialog.extraCores",
  memory: "JobDetailDialog.extraMemory",
  storage: "JobDetailDialog.extraStorage",
  disk_size: "JobDetailDialog.extraDiskSize",
  rootfs_size: "JobDetailDialog.extraRootfsSize",
  ostemplate: "JobDetailDialog.extraOstemplate",
  template_id: "JobDetailDialog.extraTemplateId",
  assigned_node: "JobDetailDialog.extraAssignedNode",
  actual_node: "JobDetailDialog.extraActualNode",
  desired_node: "JobDetailDialog.extraDesiredNode",
  expiry_date: "JobDetailDialog.extraExpiryDate",
  start_at: "JobDetailDialog.extraStartAt",
  end_at: "JobDetailDialog.extraEndAt",
  reason: "JobDetailDialog.extraReason",
  review_comment: "JobDetailDialog.extraReviewComment",
  change_type: "JobDetailDialog.extraChangeType",
  current_cpu: "JobDetailDialog.extraCurrentCpu",
  current_memory: "JobDetailDialog.extraCurrentMemory",
  current_disk: "JobDetailDialog.extraCurrentDisk",
  current_gpus: "JobDetailDialog.extraCurrentGpus",
  requested_cpu: "JobDetailDialog.extraRequestedCpu",
  requested_memory: "JobDetailDialog.extraRequestedMemory",
  requested_disk: "JobDetailDialog.extraRequestedDisk",
  requested_gpus: "JobDetailDialog.extraRequestedGpus",
  applied_at: "JobDetailDialog.extraAppliedAt",
};

export default function JobDetailDialog({ jobId, onClose }) {
  const { t } = useTranslation("components");
  const open = jobId !== null;
  // 關閉時先播放離場動畫再卸載；動畫期間保留內容避免閃爍
  const presence = useDialogPresence(jobId);
  const { user } = useAuth();
  const showVmid = canTeachUser(user);
  /* 開著時看目前的 jobId（換成另一筆時直接換 key，上一筆的內容不會掛在新 id 底下）；
     離場動畫期間 jobId 已是 null，改用 presence 保留的那一筆，內容不會先消失。
     任務還在跑就 3 秒刷新、背景刷新失敗放慢到 6 秒再試、到終態就停（見 queries/jobs）；
     關閉後 enabled 為 false，輪詢跟著停 */
  const detailQuery = useJobDetailQuery(jobId ?? presence.item, { enabled: open });
  /* 沒資料時重抓會把 status 改回 pending 並清掉 error：用 useQueryView，
     首載失敗後切回視窗重抓期間錯誤畫面維持、不閃回載入中；已有資料時背景刷新失敗照舊顯示上一份內容 */
  const { loading, error: loadError } = useQueryView(detailQuery);
  const data = detailQuery.data ?? null;
  const error = loadError ? (loadError?.message ?? t("JobDetailDialog.unknownError")) : null;

  if (!presence.open) return null;

  const item = data?.item;
  const statusMeta = item ? JOB_STATUS_META_KEYS[item.status] : null;
  const extraEntries = data
    ? Object.entries(data.extra ?? {}).filter(
        ([k, v]) =>
          v !== null && v !== undefined && v !== ""
          /* 還沒有結果時後端回傳空物件（例如執行中或失敗的任務），沒有任何鍵的物件不列；
             顯卡清單除外：空清單代表申請拿掉顯卡，要顯示「無」 */
          && !(typeof v === "object" && Object.keys(v).length === 0 && !GPU_LIST_KEYS.has(k))
          && !HIDDEN_EXTRA_KEYS.has(k)
          /* VMID 是系統內部編號，僅管理員／老師看得到 */
          && (showVmid || (k !== "vmid" && k !== "resource_vmid")),
      )
      /* JSON 物件獨占整列，排到最後，一般欄位的三欄格線才不會被切斷；顯卡清單是文字，留在原位 */
      .sort(
        ([ka, a], [kb, b]) =>
          (typeof a === "object" && !GPU_LIST_KEYS.has(ka)) -
          (typeof b === "object" && !GPU_LIST_KEYS.has(kb)),
      )
    : [];

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；
     標題本身已含任務類型（「刪除 xxx」「VM 申請：xxx」），不再另掛類型標籤 */
  return (
    <Modal
      closing={presence.closing}
      onClose={onClose}
      closeButton
      size="md"
      title={item ? item.title : t("JobDetailDialog.dialogAriaLabel")}
    >
      <div className={styles.dialogJobId}>{presence.item}</div>

      {loading && <JobLoading message={t("JobDetailDialog.loading")} />}

      {error && (
        <div className={styles.dialogError}>
          <MIcon name="error_outline" size={16} />
          <div>
            <div className={styles.dialogErrorTitle}>{t("Error.generic", { ns: "common" })}</div>
            <div>{error}</div>
          </div>
        </div>
      )}

      {item && (
        <div className={styles.dialogBody}>
          {/* 狀態列 */}
          <div className={styles.dialogStatusRow}>
            {statusMeta && (
              <span className={`${styles.statusBadge} ${styles[statusMeta.tone]}`}>
                <MIcon name={statusMeta.icon} size={14} spin={statusMeta.spin} />
                {t(statusMeta.labelKey)}
              </span>
            )}
            {typeof item.progress === "number" && (
              <span className={styles.statusBadge}>{item.progress}%</span>
            )}
            {item.user_email && (
              <span className={styles.dialogInitiator}>{t("JobDetailDialog.initiator", { email: item.user_email })}</span>
            )}
          </div>

          {/* 時間 */}
          <div className={styles.dialogTimes}>
            <div className={styles.dialogExtraItem}>
              <span className={styles.dialogExtraKey}>{t("JobDetailDialog.createdAt")}</span>
              <span className={styles.dialogValue}>{fmt(item.created_at)}</span>
            </div>
            <div className={styles.dialogExtraItem}>
              <span className={styles.dialogExtraKey}>{t("JobDetailDialog.updatedAt")}</span>
              <span className={styles.dialogValue}>{fmt(item.updated_at)}</span>
            </div>
            <div className={styles.dialogExtraItem}>
              <span className={styles.dialogExtraKey}>{t("JobDetailDialog.completedAt")}</span>
              <span className={styles.dialogValue}>{fmt(item.completed_at)}</span>
            </div>
          </div>

          {/* 訊息：與下方「錯誤」同一段文字時只顯示錯誤，避免重複印一遍 */}
          {item.message && item.message !== data.error && (
            <div>
              <div className={styles.dialogFieldLabel}>{t("JobDetailDialog.message")}</div>
              <div className={styles.dialogMessage}>{item.message}</div>
            </div>
          )}

          {/* 詳細欄位 */}
          {extraEntries.length > 0 && (
            <div>
              <div className={styles.dialogFieldLabel}>{t("JobDetailDialog.detail")}</div>
              {/* 同上方時間區塊：標籤在上、值在下，各欄左緣對齊；JSON 物件（範本任務的 payload／result）獨占一整列 */}
              <div className={styles.dialogExtraGrid}>
                {extraEntries.map(([k, v]) => {
                  const isGpuList = GPU_LIST_KEYS.has(k) && Array.isArray(v);
                  const isObject = typeof v === "object" && !isGpuList;
                  return (
                    <div key={k} className={`${styles.dialogExtraItem} ${isObject ? styles.dialogExtraWide : ""}`}>
                      <span className={styles.dialogExtraKey}>{EXTRA_LABEL_KEYS[k] ? t(EXTRA_LABEL_KEYS[k]) : k}</span>
                      {isObject ? (
                        <pre className={styles.dialogExtraJson}>{formatExtraValue(v, t)}</pre>
                      ) : (
                        <span className={styles.dialogValue}>{formatExtraValue(v, t, k)}</span>
                      )}
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* 錯誤 */}
          {data.error && (
            <div>
              <div className={`${styles.dialogFieldLabel} ${styles.toneDanger}`}>{t("JobDetailDialog.error")}</div>
              <pre className={styles.dialogErrorOutput}>{data.error}</pre>
            </div>
          )}

        </div>
      )}
    </Modal>
  );
}
