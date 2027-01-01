import { useEffect, useRef, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import { useAuth } from "../../../contexts/AuthContext";
import styles from "./RequestsPage.module.scss";
import DataTable, { DataTableCells } from "../../../components/DataTable/DataTable";
import { baseFeatures } from "../../../components/DataTable/features";
import { useTableFitContext } from "../../../components/DataTable/TableFitContext";
import useTableFit from "../../../hooks/useTableFit";
import { VmRequestsService } from "../../../services/vmRequests";
import { CONSUMED_REQUEST_MARKERS } from "../../../services/pendingResources";
import {
  SpecChangeRequestsService,
  canApplySpecRequest,
  canCancelSpecRequest,
  gpuApplyConfirmMessage,
  isDirectSpecRequest,
  specRequestChangeLabel,
  specRequestDisplayStatus,
} from "../../../services/specChangeRequests";
import { useMyActiveVmRequestsQuery, useVmRequestCacheUpdater } from "../../../queries/vmRequests";
import { isApplying, useMySpecChangeRequestsQuery, useSpecChangeRequestCacheUpdater } from "../../../queries/specChangeRequests";
import { useToast } from "../../../hooks/useToast";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import RequestFormPage from "./RequestFormPage";
import MIcon from "../../../components/MIcon";
import ActionMenu from "../../../components/ActionMenu/ActionMenu";
import Modal from "../../../components/Modal/Modal";
import SharedEmptyState from "../../../components/EmptyState/EmptyState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import LoadingState from "../../../components/LoadingState/LoadingState";
import PageHeader from "../../../components/PageHeader/PageHeader";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { formatDate, formatDateTime } from "../../../utils/formatDate";
import { copyText } from "../../../utils/copyText";
import { canTeachUser, isAdminUser } from "../../../utils/roles";
import { isRowBackgroundClick } from "../resources/resourceRows";

/* ── Constants ── */
const STATUS_MAP = {
  pending:   { labelKey: "RequestsPage.statusPending",   color: "info"    },
  approved:  { labelKey: "RequestsPage.statusApproved",  color: "success" },
  rejected:  { labelKey: "RequestsPage.statusRejected",  color: "danger"  },
  cancelled: { labelKey: "RequestsPage.statusCancelled", color: "muted"   },
  expired:   { labelKey: "RequestsPage.statusExpired",   color: "muted"   },
};

const RESOURCE_TYPE_MAP = {
  lxc: { labelKey: "RequestsPage.typeLxc", icon: "terminal" },
  vm:  { labelKey: "RequestsPage.typeVm", icon: "computer" },
};

/* 開通成功後 VMRequest.status 仍停留在 approved（後端只把 vmid 寫回），
   所以「撤銷」必須同時看 vmid：vmid 已存在代表機器已開出來，
   撤銷會讓 request 與活著的資源脫鉤。重試則不看 vmid：後端對機器已建立的
   failed 申請只重設狀態重新開機、不會再 clone（已消耗的申請已被清單濾掉）。 */
function canRetry(req) {
  return (
    req.status === "approved" &&
    req.provisioning_status === "failed"
  );
}

function canCancel(req) {
  /* 快速練習與課程實驗的機器是整組建立、整組回收：單獨撤銷其中一張會讓
     整組永遠等不到全部完成，所以這類申請不顯示撤銷（後端也會擋）。 */
  if (req.request_kind === "quick_template" || req.request_kind === "course") {
    return false;
  }
  return (
    req.status === "pending" ||
    (req.status === "approved" && req.vmid == null)
  );
}

/* 機器已建立（vmid 已寫回）但後續維運失敗：重試會讓排程重新開機，
   「前往我的資源」是次要動作（收在 ⋮ 裡） */
function isProvisionedButFailed(req) {
  return (
    req.status === "approved" &&
    req.vmid != null &&
    req.provisioning_status === "failed"
  );
}
/* 機器已建立但暫時開不了機（如 GPU 記憶體不足），排程器持續重試中 */
function isWaitingForResources(req) {
  return (
    req.status === "approved" &&
    req.vmid != null &&
    req.provisioning_status !== "failed" &&
    Boolean(req.resource_warning)
  );
}

/* approved 在 UI 上再依開通進度細分（vmid 為空時 provisioning_status 反映開通流程） */
function getDisplayStatus(req, t, retryQueued = false) {
  if (req.status === "approved") {
    /* 剛重試成功但後端仍回 failed（要等 worker 開始建置才改狀態）：先顯示已重新排入開通，
       不要讓使用者以為重試沒生效而再按一次 */
    if (retryQueued && req.provisioning_status === "failed") {
      return { label: t("RequestsPage.statusRetrying"), color: "info" };
    }
    if (req.vmid != null) {
      if (req.provisioning_status === "failed") return { label: t("RequestsPage.statusMachineError"), color: "danger" };
      if (isWaitingForResources(req)) return { label: t("RequestsPage.statusWaitingResources"), color: "warning" };
      return { label: t("RequestsPage.statusProvisioned"), color: "success" };
    }
    if (req.provisioning_status === "failed") return { label: t("RequestsPage.statusProvisionFailed"), color: "danger" };
    if (req.provisioning_status === "running") return { label: t("RequestsPage.statusProvisioning"), color: "info" };
    return { label: t("RequestsPage.statusApproved"), color: "success" };
  }
  const mapped = STATUS_MAP[req.status];
  return mapped ? { label: t(mapped.labelKey), color: mapped.color } : { label: req.status, color: "muted" };
}

const VIEW_LIST   = "list";
const VIEW_CREATE = "create";

/* 重試入列後最多等這麼久：worker 遲遲沒開始、錯誤也沒變時，逾時也要解除標記，
   否則那一列會一直停在重新開通中 */
const RETRY_QUEUED_MAX_MS = 2 * 60 * 1000;

/* 系統寫入 review_comment／cancel_comment 的撤銷標記，不是審核人留言
   （轉移擁有者時作廢的那句和後端 sharing_service.TRANSFER_CANCEL_MARKER 一致） */
const CANCEL_MARKERS = [
  "Cancelled by requester",
  "Cancelled by admin",
  "Cancelled by quick-practice reclaim",
  "Cancelled: resource ownership transferred",
];

/* 管理員直接改到期日時寫入的固定標記：改寫成翻譯文字顯示 */
const SUPERSEDED_CANCEL_MARKER = "Superseded: an admin changed the expiry directly";

/* ── Helpers ── */
function getOsDisplay(req) {
  if (req.os_info) return req.os_info;
  if (req.ostemplate) {
    const filename = req.ostemplate.split("/").pop() ?? req.ostemplate;
    return filename.replace(/\.tar\.\w+$/, "").replace(/\.tar$/, "");
  }
  return null;
}

function getMemDisplay(memMB) {
  if (memMB % 1024 === 0) return `${memMB / 1024} GB`;
  return `${(memMB / 1024).toFixed(1)} GB`;
}

/* ── Primitive sub-components ── */
function StatusBadge({ req, retryQueued = false }) {
  const { t } = useTranslation("personal");
  const s = getDisplayStatus(req, t, retryQueued);
  return (
    <span className={`${styles.badge} ${styles[`badge_${s.color}`]}`}>
      {s.label}
    </span>
  );
}

/* 磁碟大小：VM 看 disk_size、LXC 看 rootfs_size（req.storage 是儲存名稱，不是容量） */
function getDiskDisplay(req) {
  const size = req.resource_type === "vm" ? req.disk_size : req.rootfs_size;
  const value = size ?? (req.resource_type === "vm" ? req.rootfs_size : req.disk_size);
  return value ? `${value} GB` : "—";
}

function getSpecDisplay(req, t) {
  return t("RequestsPage.specDisplay", { cores: req.cores, mem: getMemDisplay(req.memory), disk: getDiskDisplay(req) });
}

/* ── 窄版收欄（useTableFit） ──
   申請表依序收起 GPU、申請時間、帳號、申請原因、系統、規格、預約期間；資源、狀態、操作永遠在。
   收起的內容改畫在資源欄（系統、規格、GPU、帳號、申請原因）與狀態欄（申請時間、預約期間）裡的小字行；
   兩個時間排在一起：只收申請時間時接在預約期間底下，兩個都收時依先後排在狀態徽章底下。
   欄寬只寫在這裡：狀態欄要放「徽章＋旁邊的說明圖示」同一行，加寬不了（收到底的三欄 560px 已經貼著
   開著 AI 助手時的 567px），所以帶說明圖示的狀態英文要短：等待資源釋出寫 Waitlisted，
   原本的 Waiting for Resources 自己就佔滿整欄，沙漏會掉到下一行；收進預約期間底下的申請時間
   （欄名＋日期）也要一行放得下，英文欄名寫 Requested 不寫 Requested At。操作欄只放一顆主要動作＋⋮，
   寬度以最寬的單顆（英文 Go to My Resources）為準。
   全部欄 1400px；1440（約 1003px）還留得下系統（970px），1366 筆電（約 929～944px）收到只剩
   資源、規格、預約期間、狀態、操作（850px）；收到底只剩三欄 560px，1440 開著 AI 助手時沒有直向捲軸（約 567px）還放得下，
   清單長到出現捲軸（約 552px）就放不下。再窄（手機）改成一筆一張卡片：資源名稱＋預約期間、狀態徽章、一顆主要動作（其餘進 ⋮）；
   其他欄點卡片開申請詳情看（跟點整列一樣），卡片上不再列 */
const REQUEST_FIT_COLUMNS = Object.freeze([
  { id: "resource", width: 210 },
  { id: "os", width: 120, fold: 5 },
  { id: "account", width: 100, fold: 3 },
  { id: "spec", width: 140, fold: 6 },
  { id: "gpu", width: 80, fold: 1 },
  { id: "reason", width: 150, fold: 4 },
  { id: "requestedAt", width: 100, fold: 2 },
  { id: "period", width: 150, fold: 7 },
  { id: "status", width: 160 },
  { id: "actions", width: 190 },
]);

/* 規格調整表依序收起申請原因、申請時間、套用時間、變更內容；機器、狀態、操作永遠在。
   變更內容與申請原因收進機器欄，兩個時間收進狀態欄（只收申請時間時接在套用時間底下）。
   狀態欄要放英文的 Approved · Ready to Apply 徽章；操作欄比照申請表，一顆主要動作＋⋮。
   變更欄的 190px 也要放得下管理員直接調整的單底下那個徽章（SpecRequest.directByAdmin，徽章不換行；
   英文「Direct admin change」約 145px）：改徽章文字或縮這欄前先確認三語都還放得下。
   全部欄 1145px；1440 只收申請原因（995px），1366 筆電再收申請時間（895px），收到底只剩三欄 560px；
   再窄改成卡片：機器名稱＋變更內容、狀態徽章、一顆主要動作，其餘點卡片開詳情 */
const SPEC_FIT_COLUMNS = Object.freeze([
  { id: "machine", width: 200 },
  { id: "change", width: 190, fold: 4 },
  { id: "reason", width: 150, fold: 1 },
  { id: "requestedAt", width: 100, fold: 2 },
  { id: "appliedAt", width: 145, fold: 3 },
  { id: "status", width: 180 },
  { id: "actions", width: 180 },
]);

/* 收起的欄在主欄裡的一行小字；label 給「光看值看不出是什麼」的欄（帳號、申請時間…） */
function FoldedLine({ label, title, truncate = false, children }) {
  return (
    <div className={`${styles.foldedLine} ${truncate ? styles.foldedLineTruncate : ""}`} title={title}>
      {label && <span className={styles.foldedLabel}>{label}</span>}
      {children}
    </div>
  );
}

/* 名稱欄裡的說明行：收起的值用「 · 」接成一行，沒收起或沒有值的略過 */
function joinMeta(...parts) {
  return parts.filter(Boolean).join(" · ");
}

/* 收進名稱欄的申請原因：自由文字可能很長，只留一行，全文在 title */
function FoldedReasonLine({ reason }) {
  const { t } = useTranslation("personal");
  if (!reason) return null;
  return <FoldedLine label={t("RequestsPage.colReason")} title={reason} truncate>{reason}</FoldedLine>;
}

/* 規格調整申請的原因：管理員直接調整的單，後端在 reason 寫的是固定的英文句子（不是人寫的原因），
   清單、收欄的小字與詳情一律改寫成「管理員直接調整」 */
function specReasonText(req, t) {
  return isDirectSpecRequest(req) ? t("SpecRequest.directByAdmin") : req.reason;
}

/* 收進其他欄的申請時間（兩張表共用，欄位本身也只寫日期） */
function FoldedRequestedLine({ req }) {
  const { t } = useTranslation("personal");
  return <FoldedLine label={t("RequestsPage.colRequestedAt")}>{formatDate(req.created_at)}</FoldedLine>;
}

/* 操作欄的 ⋮（表格與卡片共用）：主要動作以外的動作（撤銷、卡片上的錯誤記錄）收在這裡；選單開關狀態各列自己管 */
function RowMoreMenu({ items }) {
  const { t } = useTranslation("personal");
  const [open, setOpen] = useState(false);
  const menu = useDialogPresence(open, 130);
  const buttonRef = useRef(null);
  const label = t("ResourceRow.moreActions");
  return (
    <>
      {menu.open && (
        <ActionMenu
          anchorRef={buttonRef}
          ariaLabel={label}
          items={items}
          onClose={() => setOpen(false)}
          closing={menu.closing}
        />
      )}
      <button
        ref={buttonRef}
        type="button"
        className={styles.menuBtn}
        title={label}
        aria-label={label}
        aria-haspopup="menu"
        aria-expanded={menu.open && !menu.closing}
        onClick={() => setOpen((value) => !value)}
      >
        <MIcon name="more_vert" size={18} />
      </button>
    </>
  );
}


/* ── Error Log Modal ── */
/* 管理員限定：原始開通錯誤 log 太長，不進表格也不進展開列，點狀態旁圖示開窗看 */
function ErrorLogModal({ req, closing, onClose }) {
  const { t } = useTranslation("personal");
  const toast = useToast();

  async function handleCopy() {
    if (await copyText(req.provisioning_error)) {
      toast.success(t("ErrorLogModal.copied"));
    } else {
      toast.error(t("ErrorLogModal.copyFailed"));
    }
  }

  return (
    <Modal
      size="log"
      closing={closing}
      onClose={onClose}
      title={t("ErrorLogModal.title", { hostname: req.hostname })}
      description={isProvisionedButFailed(req) ? t("ErrorLogModal.machineFailDesc") : undefined}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} onClick={handleCopy}>
            <MIcon name="content_copy" size={14} />
            {t("ErrorLogModal.copy")}
          </button>
          <button type="button" className={styles.btnPrimary} onClick={onClose}>
            {t("ErrorLogModal.close")}
          </button>
        </>
      }
    >
      <pre className={styles.logText}>{req.provisioning_error}</pre>
    </Modal>
  );
}

/* ── 申請詳情對話框 ──
   表格欄寬有限：申請原因、退件備註、等待資源說明只看得到一行或只掛在 tooltip，窄版還會收欄。
   點一列（或名稱）開對話框把整筆申請攤開；按鈕列的撤銷、重試、套用仍留在表格上，詳情只負責看 */
function DetailField({ label, children }) {
  return (
    <div className={styles.detailField}>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

/* 自由文字（申請原因、審核備註）：保留換行，白底細框 */
function DetailText({ label, children }) {
  return (
    <section className={styles.detailSection}>
      <h3 className={styles.detailLabel}>{label}</h3>
      <p className={styles.detailText}>{children}</p>
    </section>
  );
}

function DetailNotice({ icon, tone = "danger", children }) {
  return (
    <p className={`${styles.detailNotice} ${styles[`detailNotice_${tone}`]}`}>
      <MIcon name={icon} size={16} />
      <span>{children}</span>
    </p>
  );
}

/* 預約期間單行寫完整（對話框夠寬，不用像表格拆兩行） */
function periodText(req) {
  const start = formatDateTime(req.start_at, null);
  const end = formatDateTime(req.end_at, null);
  return end ? `${start} ~ ${end}` : start;
}

function RequestDetailDialog({ req, showVmid, retryQueued = false, closing, onClose }) {
  const { t } = useTranslation("personal");
  const type = RESOURCE_TYPE_MAP[req.resource_type] ?? { label: req.resource_type, icon: "computer" };
  /* 機器刪除／轉範本、撤銷時系統寫入的標記不是審核人留言 */
  const reviewNote = req.review_comment && !CONSUMED_REQUEST_MARKERS.includes(req.review_comment)
    && !CANCEL_MARKERS.includes(req.review_comment)
    ? req.review_comment
    : null;
  return (
    <Modal
      size="md"
      closeButton
      closing={closing}
      onClose={onClose}
      icon={<MIcon name={type.icon} size={20} />}
      title={req.hostname}
    >
      <div className={styles.detailBody}>
        <div className={styles.detailStatus}>
          <StatusBadge req={req} retryQueued={retryQueued} />
        </div>
        {isWaitingForResources(req) && (
          <DetailNotice icon="hourglass_empty" tone="pending">{req.resource_warning}</DetailNotice>
        )}
        {isProvisionedButFailed(req) && !retryQueued && (
          <DetailNotice icon="error_outline">{t("RequestRow.machineFailNote")}</DetailNotice>
        )}
        <dl className={styles.detailGrid}>
          <DetailField label={t("RequestDetail.type")}>
            {t(type.labelKey ?? type.label)}
            {showVmid && req.vmid != null && t("RequestRow.numberSuffix", { vmid: req.vmid })}
          </DetailField>
          <DetailField label={t("RequestsPage.colOs")}>{getOsDisplay(req) ?? "—"}</DetailField>
          <DetailField label={t("RequestsPage.fieldAccount")}>{req.username ?? "—"}</DetailField>
          <DetailField label={t("RequestsPage.colSpec")}>{getSpecDisplay(req, t)}</DetailField>
          {req.gpu_mapping_id && (
            <DetailField label={t("RequestsPage.colGpu")}>{req.gpu_mapping_id}</DetailField>
          )}
          <DetailField label={t("RequestsPage.colRequestedAt")}>{formatDateTime(req.created_at)}</DetailField>
          {/* 撤銷時後端把 reviewed_at 設成撤銷當下，不是審核時間，不顯示 */}
          {req.reviewed_at && req.status !== "cancelled" && (
            <DetailField label={t("RequestDetail.reviewedAt")}>{formatDateTime(req.reviewed_at)}</DetailField>
          )}
          {hasPeriod(req) && (
            <DetailField label={t("RequestsPage.colPeriod")}>{periodText(req)}</DetailField>
          )}
        </dl>
        <DetailText label={t("RequestsPage.colReason")}>{req.reason || "—"}</DetailText>
        {reviewNote && <DetailText label={t("RequestDetail.reviewComment")}>{reviewNote}</DetailText>}
      </div>
    </Modal>
  );
}

function SpecRequestDetailDialog({ req, showVmid, closing, onClose }) {
  const { t } = useTranslation("personal");
  const machineName = req.resource_name || t("SpecRequestRow.machineFallback", { vmid: req.vmid });
  const display = specRequestDisplayStatus(req);
  const deletedByMachine = [req.review_comment, req.cancel_comment].some((marker) =>
    CONSUMED_REQUEST_MARKERS.includes(marker),
  );
  const reviewNote =
    !deletedByMachine
    && req.review_comment
    && req.review_comment !== req.cancel_comment
    && !CANCEL_MARKERS.includes(req.review_comment)
    && req.review_comment !== SUPERSEDED_CANCEL_MARKER
      ? req.review_comment
      : null;
  /* 取消者與取消時間已有欄位，requester／admin／轉移擁有者的固定標記不重複顯示；
     被管理員直改到期日取代的改寫成翻譯文字，其餘原樣顯示 */
  const cancellationComment = !req.cancel_comment
    || CANCEL_MARKERS.includes(req.cancel_comment)
    || CONSUMED_REQUEST_MARKERS.includes(req.cancel_comment)
    ? null
    : req.cancel_comment === SUPERSEDED_CANCEL_MARKER
      ? t("SpecRequest.cancelCommentSuperseded")
      : req.cancel_comment;
  return (
    <Modal
      size="md"
      closeButton
      closing={closing}
      onClose={onClose}
      icon={<MIcon name="tune" size={20} />}
      title={machineName}
    >
      <div className={styles.detailBody}>
        <div className={styles.detailStatus}>
          <span className={`${styles.badge} ${styles[`badge_${display.color}`]}`}>
            {display.labelKey ? t(display.labelKey) : display.key}
          </span>
        </div>
        {deletedByMachine && <DetailNotice icon="info" tone="muted">{t("SpecRequestRow.deletedNote")}</DetailNotice>}
        {req.apply_error && (
          <DetailNotice icon={req.applied_at ? "warning" : "error_outline"}>{req.apply_error}</DetailNotice>
        )}
        <dl className={styles.detailGrid}>
          <DetailField label={t("RequestDetail.type")}>
            {t("SpecRequestRow.kindLabel")}
            {showVmid && t("RequestRow.numberSuffix", { vmid: req.vmid })}
          </DetailField>
          <DetailField label={t("RequestsPage.specColChange")}>{specRequestChangeLabel(req, t)}</DetailField>
          <DetailField label={t("RequestsPage.colRequestedAt")}>{formatDateTime(req.created_at)}</DetailField>
          {/* 管理員直接調整的單沒有審核過程：後端建單時就寫入 reviewed_at（等於建單時間），不顯示成「審核時間」 */}
          {req.reviewed_at && !isDirectSpecRequest(req) && (
            <DetailField label={t("RequestDetail.reviewedAt")}>{formatDateTime(req.reviewed_at)}</DetailField>
          )}
          {req.applied_at && (
            <DetailField label={t("RequestsPage.specColAppliedAt")}>{formatDateTime(req.applied_at)}</DetailField>
          )}
          {req.cancelled_at && (
            <DetailField label={t("SpecRequest.cancelledAt")}>{formatDateTime(req.cancelled_at)}</DetailField>
          )}
          {req.cancelled_by_name && (
            <DetailField label={t("SpecRequest.cancelledBy")}>{req.cancelled_by_name}</DetailField>
          )}
        </dl>
        <DetailText label={t("RequestsPage.colReason")}>{specReasonText(req, t) || "—"}</DetailText>
        {reviewNote && <DetailText label={t("RequestDetail.reviewComment")}>{reviewNote}</DetailText>}
        {cancellationComment && (
          <DetailText label={t("SpecRequest.cancelComment")}>{cancellationComment}</DetailText>
        )}
      </div>
    </Modal>
  );
}

/* 名稱做成按鈕：鍵盤也能開詳情（整列的點擊只有滑鼠） */
function DetailNameButton({ name, onOpenDetail }) {
  const { t } = useTranslation("personal");
  return (
    <button
      type="button"
      className={styles.nameButton}
      title={t("RequestDetail.open", { name })}
      aria-haspopup="dialog"
      onClick={onOpenDetail}
    >
      {name}
    </button>
  );
}

/* ── 兩張表共用的儲存格／表頭（cell 從 rowState.req 取申請單，列資料換了才會跟著重繪） ── */
function RequestHeader({ column }) {
  const { t } = useTranslation("personal");
  return t(column.columnDef.meta.labelKey);
}

function RequestReasonCell({ rowState }) {
  const { req } = rowState;
  return (
    <span className={styles.reasonCell} title={req.reason || undefined}>
      {req.reason || "—"}
    </span>
  );
}

/* 規格調整表的申請原因：管理員直接調整的單寫「管理員直接調整」 */
function SpecReasonCell({ rowState }) {
  const { t } = useTranslation("personal");
  const reason = specReasonText(rowState.req, t);
  return (
    <span className={styles.reasonCell} title={reason || undefined}>
      {reason || "—"}
    </span>
  );
}

function RequestCreatedCell({ rowState }) {
  return formatDate(rowState.req.created_at);
}

/* 卡片說明行的預約期間：只寫日期（時間在詳情），沒有結束時間寫「無期限」 */
function cardPeriodText(req, t) {
  return `${formatDate(req.start_at)} ~ ${formatDate(req.end_at, null) ?? t("RequestsPage.periodNoEnd")}`;
}

/* ── VM 申請表的儲存格 ── */
/* 窄版收欄時資源欄多畫：系統、規格、GPU 接成一行（機器的組成），帳號、申請原因各一行。
   卡片只留名稱與一行說明：有預約時段寫期間（什麼時候能用），立即開通的申請寫類型；
   類型圖示也拿掉，手機上讓名稱寬一點 */
function RequestResourceCell({ rowState }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  const { req, showVmid, onOpenDetail } = rowState;
  const type = RESOURCE_TYPE_MAP[req.resource_type] ?? { label: req.resource_type, icon: "computer" };
  if (fit.cards) {
    return (
      <div className={styles.nameMeta}>
        <DetailNameButton name={req.hostname} onOpenDetail={onOpenDetail} />
        <span className={styles.nameSub}>{hasPeriod(req) ? cardPeriodText(req, t) : t(type.labelKey ?? type.label)}</span>
      </div>
    );
  }
  const machineLine = joinMeta(
    fit.isFolded("os") && getOsDisplay(req),
    fit.isFolded("spec") && getSpecDisplay(req, t),
    fit.isFolded("gpu") && req.gpu_mapping_id && `${t("RequestsPage.colGpu")} ${req.gpu_mapping_id}`,
  );
  return (
    <div className={styles.nameCell}>
      <div className={styles.nameIcon}>
        <MIcon name={type.icon} size={18} />
      </div>
      <div className={styles.nameMeta}>
        <DetailNameButton name={req.hostname} onOpenDetail={onOpenDetail} />
        <span className={styles.nameSub}>
          {t(type.labelKey ?? type.label)}
          {showVmid && req.vmid != null && t("RequestRow.numberSuffix", { vmid: req.vmid })}
        </span>
        {machineLine && <FoldedLine>{machineLine}</FoldedLine>}
        {fit.isFolded("account") && req.username && (
          <FoldedLine label={t("RequestsPage.fieldAccount")}>{req.username}</FoldedLine>
        )}
        {fit.isFolded("reason") && <FoldedReasonLine reason={req.reason} />}
      </div>
    </div>
  );
}

function RequestOsCell({ rowState }) {
  const osDisplay = getOsDisplay(rowState.req);
  return <span className={styles.osCell} title={osDisplay ?? undefined}>{osDisplay ?? "—"}</span>;
}

function RequestAccountCell({ rowState }) {
  const { username } = rowState.req;
  return <span className={styles.osCell} title={username ?? undefined}>{username ?? "—"}</span>;
}

function RequestSpecCell({ rowState }) {
  const { t } = useTranslation("personal");
  return <span className={styles.specCell}>{getSpecDisplay(rowState.req, t)}</span>;
}

function RequestGpuCell({ rowState }) {
  const gpu = rowState.req.gpu_mapping_id;
  return <span className={styles.osCell} title={gpu ?? undefined}>{gpu ?? "—"}</span>;
}

/* 有沒有預約時段：formatDateTime 無值時回 null（不是「—」） */
function hasPeriod(req) {
  return formatDateTime(req.start_at, null) !== null;
}

/* 起訖時間直排兩行；沒有結束時間的申請（無期限）第二行直接寫出來，不要只剩開始時間 */
function PeriodLines({ req }) {
  const { t } = useTranslation("personal");
  const endFmt = formatDateTime(req.end_at, null);
  return (
    <div className={styles.periodCell}>
      <span>{formatDateTime(req.start_at)}</span>
      <span>~ {endFmt ?? t("RequestsPage.periodNoEnd")}</span>
    </div>
  );
}

/* 只收起申請時間時，它接在預約期間底下 */
function RequestPeriodCell({ rowState }) {
  const fit = useTableFitContext();
  const { req } = rowState;
  return (
    <>
      {hasPeriod(req) ? <PeriodLines req={req} /> : <span className={styles.periodCell}>—</span>}
      {fit.isFolded("requestedAt") && <FoldedRequestedLine req={req} />}
    </>
  );
}

/* 收進狀態欄的預約期間：欄名一行、起訖各一行（沒有預約時段就不畫） */
function FoldedPeriodLines({ req }) {
  const { t } = useTranslation("personal");
  if (!hasPeriod(req)) return null;
  return (
    <div className={styles.foldedLine}>
      <span className={styles.foldedLabel}>{t("RequestsPage.colPeriod")}</span>
      <PeriodLines req={req} />
    </div>
  );
}

/* 窄版收欄時狀態欄多畫：申請時間、預約期間（依先後） */
function RequestStatusCell({ rowState }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  const { req, retryQueued, showFailureLog, onOpenLog } = rowState;
  const showRejection = req.status === "rejected" && req.review_comment;
  const showWaiting = isWaitingForResources(req);
  /* 卡片只畫徽章：退件備註、等待資源說明在申請詳情；錯誤記錄（管理員）收進操作的 ⋮ */
  if (fit.cards) return <StatusBadge req={req} retryQueued={retryQueued} />;
  return (
    <>
      <div className={styles.statusCell}>
        <StatusBadge req={req} retryQueued={retryQueued} />
        {/* 展開明細已移除：退件備註／等待資源說明改掛在小圖示的 tooltip */}
        {showRejection && (
          <span className={styles.statusNote} title={req.review_comment}>
            <MIcon name="comment" size={14} />
          </span>
        )}
        {showWaiting && (
          <span className={styles.statusNote} title={req.resource_warning}>
            <MIcon name="hourglass_empty" size={14} />
          </span>
        )}
        {showFailureLog && (
          <button
            type="button"
            className={styles.logBtn}
            title={t("RequestRow.viewErrorLog")}
            aria-label={t("RequestRow.viewErrorLog")}
            onClick={onOpenLog}
          >
            <MIcon name="receipt_long" size={14} />
          </button>
        )}
      </div>
      {fit.isFolded("requestedAt") && fit.isFolded("period") && <FoldedRequestedLine req={req} />}
      {fit.isFolded("period") && <FoldedPeriodLines req={req} />}
    </>
  );
}

/* 操作：表格與卡片同一套，只留一顆主要動作（重試 → 前往我的資源 → 撤銷，依序取第一個能做的），
   其餘（重試時的撤銷與前往我的資源；卡片上還有管理員的錯誤記錄，表格把它掛在狀態徽章旁）進 ⋮。
   什麼都不能做時表格畫「—」，卡片不畫，不留空的按鈕列。
   重試與撤銷互斥：一邊送出中，另一邊也停用；重試中只轉圖示、字不換，按鈕寬度不變，⋮ 不會跳 */
function RequestActionsCell({ rowState }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  const { req, retryQueued, cancelling, retrying, showFailureLog, onRetry, onCancel, onGoToResources, onOpenLog } = rowState;
  const busy = cancelling || retrying;
  /* 剛重試成功、後端仍回 failed 的這段期間，停用重試並顯示重新開通中，避免使用者連按或撤銷已排隊的申請 */
  const primary = retryQueued ? "retryQueued"
    : canRetry(req) ? "retry" : isProvisionedButFailed(req) ? "goToResources" : canCancel(req) ? "cancel" : null;
  const menuItems = [];
  if (fit.cards && showFailureLog) {
    menuItems.push({ key: "log", icon: "receipt_long", label: t("RequestRow.viewErrorLog"), onSelect: onOpenLog });
  }
  if (!retryQueued && isProvisionedButFailed(req) && primary !== "goToResources") {
    menuItems.push({
      key: "goToResources", icon: "inventory_2", label: t("RequestRow.goToResources"),
      separatorBefore: menuItems.length > 0, onSelect: onGoToResources,
    });
  }
  if (!retryQueued && canCancel(req) && primary !== "cancel") {
    menuItems.push({
      key: "cancel", icon: "close", label: t("RequestRow.cancelRequest"), danger: true,
      separatorBefore: menuItems.length > 0, disabled: busy, onSelect: onCancel,
    });
  }
  if (!primary && menuItems.length === 0) {
    return fit.cards ? null : <span className={styles.emptyAction}>—</span>;
  }
  return (
    <div className={styles.rowActions}>
      {primary === "retryQueued" && (
        <button type="button" className={styles.rowBtn} disabled aria-busy="true">
          <MIcon name="refresh" size={13} spin />
          {t("RequestsPage.statusRetrying")}
        </button>
      )}
      {primary === "retry" && (
        <button type="button" className={styles.rowBtn} disabled={busy} aria-busy={retrying} onClick={onRetry}>
          <MIcon name="refresh" size={13} spin={retrying} />
          {t("RequestRow.retry")}
        </button>
      )}
      {primary === "goToResources" && (
        <button type="button" className={styles.rowBtn} onClick={onGoToResources}>
          <MIcon name="inventory_2" size={13} />
          {t("RequestRow.goToResources")}
        </button>
      )}
      {primary === "cancel" && (
        <button type="button" className={styles.cancelBtn} disabled={cancelling} onClick={onCancel}>
          <MIcon name="close" size={13} />
          {t("RequestRow.cancelRequest")}
        </button>
      )}
      {menuItems.length > 0 && <RowMoreMenu items={menuItems} />}
    </div>
  );
}

/* ── 規格調整申請表的儲存格 ── */
/* 窄版收欄時機器欄多畫：變更內容（本身看得出是什麼，不加欄名）、申請原因。
   卡片只留機器名稱與變更內容（要改成什麼；管理員直接調整的單接上「管理員直接調整」），其餘點卡片開詳情 */
function SpecMachineCell({ rowState }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  const { req, showVmid, onOpenDetail } = rowState;
  const machineName = req.resource_name || t("SpecRequestRow.machineFallback", { vmid: req.vmid });
  if (fit.cards) {
    return (
      <div className={styles.nameMeta}>
        <DetailNameButton name={machineName} onOpenDetail={onOpenDetail} />
        <span className={styles.nameSub}>
          {joinMeta(specRequestChangeLabel(req, t), isDirectSpecRequest(req) && t("SpecRequest.directByAdmin"))}
        </span>
      </div>
    );
  }
  return (
    <div className={styles.nameCell}>
      <div className={styles.nameIcon}>
        <MIcon name="tune" size={18} />
      </div>
      <div className={styles.nameMeta}>
        <DetailNameButton name={machineName} onOpenDetail={onOpenDetail} />
        <span className={styles.nameSub}>
          {t("SpecRequestRow.kindLabel")}
          {showVmid && t("RequestRow.numberSuffix", { vmid: req.vmid })}
        </span>
        {fit.isFolded("change") && <FoldedLine>{specRequestChangeLabel(req, t)}</FoldedLine>}
        {fit.isFolded("reason") && <FoldedReasonLine reason={specReasonText(req, t)} />}
      </div>
    </div>
  );
}

/* 管理員直接調整的單，變更內容底下加一個「管理員直接調整」徽章（變更欄收起時申請原因一定先收，
   收進機器欄的原因那一行就寫著同一句，不再另外放徽章） */
function SpecChangeCell({ rowState }) {
  const { t } = useTranslation("personal");
  const { req } = rowState;
  return (
    <div className={styles.changeCell}>
      <span className={styles.specCell}>{specRequestChangeLabel(req, t)}</span>
      {isDirectSpecRequest(req) && (
        <span className={`${styles.badge} ${styles.badge_muted}`}>{t("SpecRequest.directByAdmin")}</span>
      )}
    </div>
  );
}

/* 只收起申請時間時，它接在套用時間底下 */
function SpecAppliedCell({ rowState }) {
  const fit = useTableFitContext();
  const { req } = rowState;
  return (
    <>
      <span className={styles.dateTimeCell}>{formatDateTime(req.applied_at)}</span>
      {fit.isFolded("requestedAt") && <FoldedRequestedLine req={req} />}
    </>
  );
}

/* 收進狀態欄的套用時間：只寫日期，完整時間在 title；還沒套用就不畫 */
function FoldedAppliedLine({ req }) {
  const { t } = useTranslation("personal");
  if (!req.applied_at) return null;
  return (
    <FoldedLine label={t("RequestsPage.specColAppliedAt")} title={formatDateTime(req.applied_at)}>
      {formatDate(req.applied_at)}
    </FoldedLine>
  );
}

/* 窄版收欄時狀態欄多畫：申請時間、套用時間（依先後） */
function SpecStatusCell({ rowState }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  const { req } = rowState;
  const display     = specRequestDisplayStatus(req);
  const statusLabel = display.labelKey ? t(display.labelKey) : display.key;
  /* 機器刪除時系統會把處理中的申請自動取消，備註是系統標記不是審核人留言 */
  const deletedByMachine = [req.review_comment, req.cancel_comment].some((marker) =>
    CONSUMED_REQUEST_MARKERS.includes(marker),
  );
  const reviewNote =
    !deletedByMachine
    && req.review_comment
    && req.review_comment !== req.cancel_comment
    && !CANCEL_MARKERS.includes(req.review_comment)
    && req.review_comment !== SUPERSEDED_CANCEL_MARKER
      ? req.review_comment
      : null;
  const applyNote = req.apply_error || null;
  /* 卡片只畫徽章：審核備註、套用失敗訊息在詳情 */
  if (fit.cards) return <span className={`${styles.badge} ${styles[`badge_${display.color}`]}`}>{statusLabel}</span>;
  return (
    <>
      <div className={styles.statusCell}>
        <span className={`${styles.badge} ${styles[`badge_${display.color}`]}`}>{statusLabel}</span>
        {/* 展開明細已移除（比照上方申請表）：審核備註／機器已刪除／套用失敗訊息改掛在小圖示的 tooltip */}
        {reviewNote && (
          <span className={styles.statusNote} title={reviewNote}>
            <MIcon name="comment" size={14} />
          </span>
        )}
        {deletedByMachine && (
          <span className={styles.statusNote} title={t("SpecRequestRow.deletedNote")}>
            <MIcon name="info" size={14} />
          </span>
        )}
        {applyNote && (
          <span className={styles.statusNote} title={applyNote}>
            <MIcon name={req.applied_at ? "warning" : "error_outline"} size={14} />
          </span>
        )}
      </div>
      {fit.isFolded("requestedAt") && fit.isFolded("appliedAt") && <FoldedRequestedLine req={req} />}
      {fit.isFolded("appliedAt") && <FoldedAppliedLine req={req} />}
    </>
  );
}

function SpecActionsCell({ rowState }) {
  const { t } = useTranslation("personal");
  const fit = useTableFitContext();
  const { req, isAdmin, busy, onApply, onCancel } = rowState;
  const display    = specRequestDisplayStatus(req);
  const showApply  = canApplySpecRequest(req);
  /* 管理員直接調整的單：擁有者可以重新套用、不能撤銷（規則在 canCancelSpecRequest） */
  const showCancel = canCancelSpecRequest(req, { isAdmin });
  /* 比照申請表：套用是主要動作，能套用時撤銷進 ⋮；只能撤銷（待審核）時撤銷就是那一顆；
     都不能時表格畫「—」、卡片不畫 */
  if (!showApply && !showCancel) {
    return fit.cards ? null : <span className={styles.emptyAction}>—</span>;
  }
  return (
    <div className={styles.rowActions}>
      {showApply ? (
        <button type="button" className={styles.rowBtn} disabled={busy} onClick={onApply}>
          <MIcon name="play_arrow" size={13} />
          {display.key === "ready" ? t("SpecRequestRow.apply") : t("SpecRequestRow.reapply")}
        </button>
      ) : (
        <button type="button" className={styles.cancelBtn} disabled={busy} onClick={onCancel}>
          <MIcon name="close" size={13} />
          {t("SpecRequestRow.cancel")}
        </button>
      )}
      {showApply && showCancel && (
        <RowMoreMenu
          items={[{ key: "cancel", icon: "close", label: t("SpecRequestRow.cancel"), danger: true, disabled: busy, onSelect: onCancel }]}
        />
      )}
    </div>
  );
}

/* ── 欄位定義（模組層級：cell／header 會被當成元件掛載，render 裡新建會整格重掛） ── */
const columnHelper = createColumnHelper();

/* 操作欄靠右（align: "end"，見 DataTable） */
function requestColumn(id, labelKey, cell) {
  const align = id === "actions" ? "end" : undefined;
  return columnHelper.display({ id, header: RequestHeader, cell, meta: { labelKey, align, thClassName: styles.th, tdClassName: styles.td } });
}

const REQUEST_COLUMNS = columnHelper.columns([
  requestColumn("resource", "RequestsPage.colResource", RequestResourceCell),
  requestColumn("os", "RequestsPage.colOs", RequestOsCell),
  requestColumn("account", "RequestsPage.fieldAccount", RequestAccountCell),
  requestColumn("spec", "RequestsPage.colSpec", RequestSpecCell),
  requestColumn("gpu", "RequestsPage.colGpu", RequestGpuCell),
  requestColumn("reason", "RequestsPage.colReason", RequestReasonCell),
  requestColumn("requestedAt", "RequestsPage.colRequestedAt", RequestCreatedCell),
  requestColumn("period", "RequestsPage.colPeriod", RequestPeriodCell),
  requestColumn("status", "RequestsPage.colStatus", RequestStatusCell),
  requestColumn("actions", "RequestsPage.colActions", RequestActionsCell),
]);

const SPEC_COLUMNS = columnHelper.columns([
  requestColumn("machine", "RequestsPage.specColMachine", SpecMachineCell),
  requestColumn("change", "RequestsPage.specColChange", SpecChangeCell),
  requestColumn("reason", "RequestsPage.colReason", SpecReasonCell),
  requestColumn("requestedAt", "RequestsPage.colRequestedAt", RequestCreatedCell),
  requestColumn("appliedAt", "RequestsPage.specColAppliedAt", SpecAppliedCell),
  requestColumn("status", "RequestsPage.colStatus", SpecStatusCell),
  requestColumn("actions", "RequestsPage.colActions", SpecActionsCell),
]);

const getRequestId = (req) => String(req.id);

/* ── RequestRow ──
   列元件擁有取消、重試、錯誤紀錄對話框的狀態並自己畫 <tr>，儲存格經 rowState 拿狀態與處理函式 */
function RequestRow({ row, req, retryQueued = false, onRetryQueued, onUpdated }) {
  const { t } = useTranslation("personal");
  const toast = useToast();
  const navigate = useNavigate();
  const { user } = useAuth();
  /* VMID 是系統內部編號，僅管理員／老師看得到 */
  const showVmid = canTeachUser(user);
  /* 原始開通錯誤 log 是給管理員除錯用的，學生／老師只看狀態與操作 */
  const isAdmin = isAdminUser(user);
  const confirm = useConfirm();
  const [cancelling, setCancelling]       = useState(false);
  const [retrying, setRetrying]           = useState(false);
  const [logOpen, setLogOpen]             = useState(false);
  const logPresence = useDialogPresence(logOpen);
  const [detailOpen, setDetailOpen]       = useState(false);
  const detailPresence = useDialogPresence(detailOpen);

  const showFailureLog =
    !retryQueued && isAdmin && (canRetry(req) || isProvisionedButFailed(req)) && req.provisioning_error;

  async function handleCancel() {
    const ok = await confirm({
      title: t("RequestRow.confirmCancelTitle"),
      message: t("RequestRow.confirmCancelDesc", { hostname: req.hostname }),
      confirmText: t("RequestRow.confirmCancelLabel"),
      danger: true,
    });
    if (!ok) return;
    setCancelling(true);
    try {
      const updated = await VmRequestsService.cancel(req.id);
      onUpdated(updated);
      toast.success(t("RequestRow.cancelSuccess", { hostname: req.hostname }));
    } catch (err) {
      toast.error(err?.message ?? t("RequestRow.cancelFailed"));
    } finally {
      setCancelling(false);
    }
  }

  async function handleRetry() {
    setRetrying(true);
    try {
      const updated = await VmRequestsService.retry(req.id);
      /* 先把回應寫進快取再標記：標記記的是回應裡的錯誤，解除判斷要拿新快取比，
         快取還停在舊錯誤時會把舊錯誤誤判成新失敗、立刻解除 */
      await onUpdated(updated);
      /* 回應仍是 failed 代表已重新入列、尚未開始建置：標記起來，頁面改成重新開通中並加快刷新，
         直到狀態離開 failed、錯誤換成新的或標記逾時才解除 */
      if (updated?.provisioning_status === "failed") onRetryQueued?.(updated);
      toast.success(t("RequestRow.retrySuccess"));
    } catch (err) {
      toast.error(err?.message ?? t("RequestRow.retryFailed"));
    } finally {
      setRetrying(false);
    }
  }

  return (
    <>
      <tr
        className={`${styles.tr} ${styles.trClickable}`}
        onClick={(event) => { if (isRowBackgroundClick(event)) setDetailOpen(true); }}
      >
        <DataTableCells
          row={row}
          rowState={{
            req,
            showVmid,
            retryQueued,
            showFailureLog,
            cancelling,
            retrying,
            onOpenDetail: () => setDetailOpen(true),
            onOpenLog: () => setLogOpen(true),
            onRetry: handleRetry,
            onCancel: handleCancel,
            onGoToResources: () => navigate("/my-resources"),
          }}
        />
      </tr>

      {detailPresence.open && (
        <RequestDetailDialog
          req={req}
          showVmid={showVmid}
          retryQueued={retryQueued}
          closing={detailPresence.closing}
          onClose={() => setDetailOpen(false)}
        />
      )}
      {logPresence.open && <ErrorLogModal req={req} closing={logPresence.closing} onClose={() => setLogOpen(false)} />}
    </>
  );
}

/* ── 規格調整申請列 ──
   列元件擁有套用／撤銷中的狀態並自己畫 <tr>，儲存格經 rowState 拿狀態與處理函式 */
function SpecRequestRow({ row, req, onUpdated }) {
  const { t } = useTranslation("personal");
  const toast = useToast();
  const { user } = useAuth();
  const showVmid = canTeachUser(user);
  const isAdmin = isAdminUser(user);
  const confirm = useConfirm();
  const [busy, setBusy]                   = useState(false);
  const [detailOpen, setDetailOpen]       = useState(false);
  const detailPresence = useDialogPresence(detailOpen);

  async function handleApply() {
    const ok = await confirm({
      title: t("SpecRequestRow.confirmApplyTitle"),
      /* 顯卡申請與規格分頁同一句（可能要搬移，不寫約 1～3 分鐘） */
      message: gpuApplyConfirmMessage(req, t) ?? t("SpecRequestRow.confirmApplyDesc"),
      confirmText: t("SpecRequestRow.confirmApplyLabel"),
    });
    if (!ok) return;
    setBusy(true);
    try {
      const res = await SpecChangeRequestsService.apply(req.id);
      onUpdated(res.request);
      toast.success(t("SpecRequestRow.applyStarted"));
    } catch (err) {
      toast.error(err?.message ?? t("SpecRequestRow.applyFailed"));
    } finally {
      setBusy(false);
    }
  }

  async function handleCancel() {
    const ok = await confirm({
      title: t("SpecRequestRow.confirmCancelTitle"),
      message: isAdmin && isDirectSpecRequest(req)
        ? t("SpecificationsTab.adminConfirmCancelDirectMessage")
        : t("SpecRequestRow.confirmCancelDesc"),
      confirmText: t("SpecRequestRow.confirmCancelLabel"),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      const updated = await SpecChangeRequestsService.cancel(req.id);
      onUpdated(updated);
      toast.success(t("SpecRequestRow.cancelSuccess"));
    } catch (err) {
      toast.error(err?.message ?? t("SpecRequestRow.cancelFailed"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <tr
        className={`${styles.tr} ${styles.trClickable}`}
        onClick={(event) => { if (isRowBackgroundClick(event)) setDetailOpen(true); }}
      >
        <DataTableCells
          row={row}
          rowState={{
            req,
            showVmid,
            isAdmin,
            busy,
            onOpenDetail: () => setDetailOpen(true),
            onApply: handleApply,
            onCancel: handleCancel,
          }}
        />
      </tr>

      {detailPresence.open && (
        <SpecRequestDetailDialog
          req={req}
          showVmid={showVmid}
          closing={detailPresence.closing}
          onClose={() => setDetailOpen(false)}
        />
      )}
    </>
  );
}

/* ── Empty / Error states ── */
function EmptyState({ onCreateClick }) {
  const { t } = useTranslation("personal");
  return (
    <SharedEmptyState
      icon="description"
      title={t("RequestsPage.emptyTitle")}
      action={
        /* 沒有紀錄時頁首不放申請鈕，這顆就是唯一入口，導覽的「進入申請表單」也點它 */
        <button type="button" className={styles.btnPrimary} onClick={onCreateClick} data-guide="request-create">
          <MIcon name="add" size={16} />
          {t("RequestsPage.createNow")}
        </button>
      }
    />
  );
}

/* ── Page ── */
const EMPTY = Object.freeze([]);

export default function RequestsPage() {
  const { t } = useTranslation("personal");
  /* 其他頁（如快速練習的「完整設定」）可用 navigate("/my-requests", { state: { create: true } }) 直接開表單 */
  const location = useLocation();
  const navigate = useNavigate();
  const [view, setView]         = useState(location.state?.create ? VIEW_CREATE : VIEW_LIST);
  const [returning, setReturning] = useState(false);
  /* AI 助手談完需求後會把推薦配置一起帶過來 */
  const [pendingPrefill, setPendingPrefill] = useState(location.state?.prefill ?? null);
  /* 重試成功、回應仍是 failed 的申請：等 worker 開始建置前先在畫面上標記成重新開通中。
     Map 記下重試當下的 provisioning_error 與時間：錯誤一變表示又跑過一次並失敗，
     超過上限時間也要解除，否則那一列會永遠停在重新開通中 */
  const [retryQueuedIds, setRetryQueuedIds] = useState(() => new Map());

  /* 兩份清單走 TanStack Query：只在列表畫面抓、背景 30 秒刷新、分頁隱藏時暫停；
     規格調整套用中時改 5 秒追進度。規格調整申請載入失敗只影響自己那一段，不拖垮主列表。
     申請單快取與「我的資源」的建立中佔位列共用，兩頁來回不重打 API。 */
  const listOpen = view === VIEW_LIST;
  const specQuery = useMySpecChangeRequestsQuery({ enabled: listOpen });
  const specRequests = specQuery.data ?? EMPTY;
  const specApplying = isApplying(specRequests);
  const requestsQuery = useMyActiveVmRequestsQuery({ enabled: listOpen, fastPoll: specApplying || retryQueuedIds.size > 0 });
  const requests = requestsQuery.data ?? EMPTY;
  const requestCache = useVmRequestCacheUpdater();
  const specCache = useSpecChangeRequestCacheUpdater();
  /* 只有「還沒有任何資料」時才顯示 skeleton／錯誤畫面；背景刷新失敗沿用上一筆資料。
     錯誤畫面在背景重試期間不閃回 skeleton，按重試才回到 skeleton，背景刷新成功也會自動離開錯誤畫面 */
  const requestsView = useQueryView(requestsQuery);
  const specView = useQueryView(specQuery);
  const { error, retry: retryRequests } = requestsView;
  const { error: specError, retry: retrySpec } = specView;
  /* 主列表是空的時，規格調整清單第一次有結果（或失敗）之前也算載入中：不然沒有 VM 申請、只有延期／規格調整
     申請的人會先看到「還沒有任何申請」（規格調整清單要問 PVE，常晚好幾秒才回來） */
  const loading = requestsView.loading || (!error && requests.length === 0 && specView.loading);
  const requestTable = useTable({
    features: baseFeatures,
    columns: REQUEST_COLUMNS,
    data: requests,
    getRowId: getRequestId,
  });
  const specTable = useTable({
    features: baseFeatures,
    columns: SPEC_COLUMNS,
    data: specRequests,
    getRowId: getRequestId,
  });
  /* 兩張表各量各的（ref 掛在各自的 .tableWrap） */
  const requestFit = useTableFit(REQUEST_FIT_COLUMNS);
  const specFit = useTableFit(SPEC_FIT_COLUMNS);

  /* 已經停在本頁時 useState 的初值不會再跑一次，所以導覽助手在這頁按步驟
     只會換掉 location.state。兩個方向都要跟：帶 create 就開表單，沒帶就回列表
     （流程裡的「等待審核」指的就是列表，按了不能沒反應）。 */
  useEffect(() => {
    setView(location.state?.create ? VIEW_CREATE : VIEW_LIST);
    /* 沒有 prefill 時也要清掉：側欄回同一個路由不會重新掛載，舊配置不清會在下次開表單時又被套用 */
    setPendingPrefill(location.state?.prefill ?? null);
  }, [location.key, location.state?.create, location.state?.prefill]);

  /* 狀態離開 failed、錯誤換成新的（表示又跑過一次並失敗）、或標記逾時後，
     就解除重新開通中的標記，回到一般顯示；輪詢改由 fastPoll 負責 */
  useEffect(() => {
    if (retryQueuedIds.size === 0) return;
    setRetryQueuedIds((prev) => {
      if (prev.size === 0) return prev;
      const now = Date.now();
      let changed = false;
      const next = new Map(prev);
      for (const [id, marker] of prev) {
        const current = requests.find((req) => String(req.id) === String(id));
        if (!current) continue;
        const expired = now - marker.at >= RETRY_QUEUED_MAX_MS;
        const failedAgain = current.provisioning_error !== marker.error;
        const leftFailed = !(current.status === "approved" && current.provisioning_status === "failed");
        if (expired || failedAgain || leftFailed) {
          next.delete(id);
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [requests, retryQueuedIds]);

  /* 資料沒變時逾時也得解除：排一個計時器到最早的標記期限，只清已逾時的 */
  useEffect(() => {
    if (retryQueuedIds.size === 0) return undefined;
    let earliest = Infinity;
    for (const marker of retryQueuedIds.values()) {
      const deadline = marker.at + RETRY_QUEUED_MAX_MS;
      if (deadline < earliest) earliest = deadline;
    }
    if (!Number.isFinite(earliest)) return undefined;
    const timer = setTimeout(() => {
      const now = Date.now();
      setRetryQueuedIds((prev) => {
        let changed = false;
        const next = new Map(prev);
        for (const [id, marker] of prev) {
          if (now - marker.at >= RETRY_QUEUED_MAX_MS) {
            next.delete(id);
            changed = true;
          }
        }
        return changed ? next : prev;
      });
    }, Math.max(0, earliest - Date.now()));
    return () => clearTimeout(timer);
  }, [retryQueuedIds]);

  function handleUpdated(updated) {
    return requestCache.update(updated);
  }

  function handleSpecUpdated(updated) {
    return specCache.update(updated);
  }

  function markRetryQueued(updated) {
    if (!updated) return;
    setRetryQueuedIds((prev) => {
      const next = new Map(prev);
      next.set(String(updated.id), { error: updated.provisioning_error, at: Date.now() });
      return next;
    });
  }

  /* 從頁首或空狀態開表單是使用者自己要填新的一張，不帶任何先前殘留的推薦配置 */
  function openCreate() {
    setPendingPrefill(null);
    setView(VIEW_CREATE);
  }

  function retryLoad() {
    retryRequests();
    retrySpec();
  }

  if (view === VIEW_CREATE) {
    return (
      <RequestFormPage
        key="create"
        className={styles.animSlideInRight}
        initialPrefill={pendingPrefill}
        onBack={() => {
          setReturning(true);
          setView(VIEW_LIST);
          setPendingPrefill(null);
          /* 從其他頁帶 create 狀態進來時，瀏覽紀錄裡仍留著那筆 state：不清掉，重新整理或按上一頁
             回來又會重新打開表單。改用 replace 清掉，效果會跟著切回列表 */
          if (location.state?.create) navigate("/my-requests", { replace: true, state: null });
          /* 剛送出的申請要出現在列表：回來時先顯示快取，同時標記過期重抓。
             表單開著時這兩支查詢是停用的，invalidate 對停用中的查詢只會標記過期；
             2026-11-06 ntub 實測第一次送出後回列表仍是「尚無申請紀錄」，所以再明確 refetch 一次，
             不靠「重新啟用就會自己抓」（正在抓的查詢重新啟用不會抓第二次）。 */
          requestCache.invalidate();
          specCache.invalidate();
          requestsQuery.refetch();
          specQuery.refetch();
        }}
      />
    );
  }

  const isEmpty = !error && !specError && !loading && requests.length === 0 && specRequests.length === 0;
  /* 頁首的申請鈕等有紀錄才出現：沒資料時只留中間空狀態那一顆，不要上下兩顆一樣的鈕；
     載入中也先不放，免得空清單的人看到它閃一下又消失 */
  const showHeaderCreate = !loading && !isEmpty;

  return (
    <div
      className={`${styles.page} ${returning ? styles.animSlideInLeft : ""}`}
      onAnimationEnd={returning ? () => setReturning(false) : undefined}
    >
      <PageHeader title={t("RequestsPage.title")}>
        {showHeaderCreate && (
          <button type="button" className={styles.btnPrimary} onClick={openCreate} data-guide="request-create">
            <MIcon name="add" size={16} />
            {t("RequestsPage.requestResource")}
          </button>
        )}
      </PageHeader>

      <div className={styles.content} data-guide="request-list">
        {error ? (
          <ErrorState onRetry={retryLoad} />
        ) : loading ? (
          <LoadingState fullPage />
        ) : isEmpty ? (
          <EmptyState onCreateClick={openCreate} />
        ) : requests.length === 0 && specError ? (
          /* 只有規格調整申請、主清單是空的時，規格調整查詢失敗不能顯示成沒有申請 */
          <ErrorState onRetry={retryLoad} />
        ) : (
          <>
            {requests.length > 0 && (
              <div ref={requestFit.ref} className={styles.tableWrap}>
                <DataTable
                  table={requestTable}
                  className={styles.table}
                  fit={requestFit}
                  renderRow={(row) => (
                    <RequestRow
                      key={row.id}
                      row={row}
                      req={row.original}
                      retryQueued={retryQueuedIds.has(String(row.original.id))}
                      onRetryQueued={markRetryQueued}
                      onUpdated={handleUpdated}
                    />
                  )}
                />
              </div>
            )}

            {specError && (
              <section className={styles.subSection}>
                <h2 className={styles.sectionTitle}>{t("RequestsPage.specSectionTitle")}</h2>
                <ErrorState onRetry={retryLoad} />
              </section>
            )}

            {specRequests.length > 0 && (
              <section className={styles.subSection}>
                <h2 className={styles.sectionTitle}>{t("RequestsPage.specSectionTitle")}</h2>
                <p className={styles.sectionDesc}>{t("RequestsPage.specSectionDesc")}</p>
                <div ref={specFit.ref} className={styles.tableWrap}>
                  <DataTable
                    table={specTable}
                    className={styles.table}
                    fit={specFit}
                    renderRow={(row) => <SpecRequestRow key={row.id} row={row} req={row.original} onUpdated={handleSpecUpdated} />}
                  />
                </div>
              </section>
            )}
          </>
        )}
      </div>
    </div>
  );
}
