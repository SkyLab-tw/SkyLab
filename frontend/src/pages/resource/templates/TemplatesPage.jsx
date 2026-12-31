import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import styles from "./TemplatesPage.module.scss";
import MIcon from "../../../components/MIcon";
import ActionMenu from "../../../components/ActionMenu/ActionMenu";
import DataTable, { DataTableCells } from "../../../components/DataTable/DataTable";
import { baseFeatures } from "../../../components/DataTable/features";
import { useTableFitContext } from "../../../components/DataTable/TableFitContext";
import useTableFit from "../../../hooks/useTableFit";
import Modal from "../../../components/Modal/Modal";
import EmptyState from "../../../components/EmptyState/EmptyState";
import { TemplatesService } from "../../../services/templates";
import {
  useTemplateAttachmentsQuery,
  useTemplateCacheUpdater,
  useTemplatesQuery,
} from "../../../queries/templates";
import { downloadBlob } from "../../../services/api";
import { useAuth } from "../../../contexts/AuthContext";
import { isAdminUser } from "../../../utils/roles";
import { useToast } from "../../../hooks/useToast";
import { useTrashedToast } from "../../../hooks/useTrashedToast";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { useLoadError, useLoadFailureMessage } from "../../../hooks/useQueryLoadState";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { TemplateStatusBadge } from "./TemplateBadges";
import TemplateCloneDialog from "./TemplateCloneDialog";
import TemplateFormDialog from "./TemplateFormDialog";
import { formatBytes } from "./templateFormat";
import LoadingState from "../../../components/LoadingState/LoadingState";
import PageHeader from "../../../components/PageHeader/PageHeader";

function visibilityLabel(template, t) {
  return template.visibility === "global"
    ? t("TemplatesPage.visibilityGlobal")
    : t("TemplatesPage.visibilityPrivate");
}

const NO_ATTACHMENTS = Object.freeze([]);
const NO_TEMPLATES = Object.freeze([]);

/** 使用手冊（附件）瀏覽與下載 */
function ManualDialog({ template, closing = false, onClose }) {
  const { t } = useTranslation("resource");
  const toast = useToast();
  const [downloadingIds, setDownloadingIds] = useState(() => new Set());

  /* 附件清單走 TanStack Query（與編輯對話框共用同一份快取）；載不到時提示並當成沒有附件，
     已有資料時背景重抓失敗沿用原清單 */
  const attachmentsQuery = useTemplateAttachmentsQuery(template.id);
  const attachmentsData = attachmentsQuery.data;
  /* 首載失敗後切回視窗的重試期間仍算失敗（不閃回載入中）；依訊息字串觸發，同一個錯誤只提示一次 */
  const attachmentsLoadError = useLoadError(attachmentsQuery).error;
  const attachmentsError = attachmentsData === undefined ? attachmentsLoadError : null;
  const attachments = attachmentsData ?? (attachmentsError ? NO_ATTACHMENTS : null);
  const attachmentsErrorMessage = attachmentsError ? attachmentsError.message ?? t("Error.generic", { ns: "common" }) : null;
  useEffect(() => {
    if (attachmentsErrorMessage) toast.error(attachmentsErrorMessage);
  }, [attachmentsErrorMessage, toast]);

  const handleDownload = async (attachment) => {
    setDownloadingIds((prev) => new Set(prev).add(attachment.id));
    try {
      const blob = await TemplatesService.downloadAttachment(template.id, attachment.id);
      downloadBlob(blob, attachment.filename);
    } catch (e) {
      toast.error(e?.message ?? t("Error.generic", { ns: "common" }));
    } finally {
      setDownloadingIds((prev) => {
        const next = new Set(prev);
        next.delete(attachment.id);
        return next;
      });
    }
  };

  return (
    <Modal
      closing={closing}
      onClose={onClose}
      size="md"
      icon={<MIcon name="description" size={20} />}
      title={t("TemplatesPage.manualTitle", { name: template.name })}
      actions={
        <button type="button" className={styles.btnSecondary} onClick={onClose}>
          {t("TemplatesPage.close")}
        </button>
      }
    >
      {attachments === null ? (
        <LoadingState text={t("TemplatesPage.loadingAttachments")} />
      ) : attachments.length === 0 ? (
        <p className={styles.stateText}>{t("TemplatesPage.noAttachments")}</p>
      ) : (
        <div className={styles.attachList}>
          {attachments.map((a) => (
            <div key={a.id} className={styles.attachItem}>
              <MIcon name="description" size={15} />
              <span className={styles.attachName}>{a.filename}</span>
              <span className={styles.attachSize}>{formatBytes(a.size_bytes)}</span>
              <button
                type="button"
                className={styles.attachBtn}
                disabled={downloadingIds.has(a.id)}
                onClick={() => handleDownload(a)}
              >
                <MIcon name="download" size={15} />
                {downloadingIds.has(a.id) ? t("TemplatesPage.downloading") : t("TemplatesPage.download")}
              </button>
            </div>
          ))}
        </div>
      )}
    </Modal>
  );
}

/** 單列「⋮」選單的選項（共用 ActionMenu 畫，定位、鍵盤、portal 都在裡面）。
   編輯／更新循環／重新轉換／刪除只有擁有者與管理員做得到（後端 require_template_owner）：
   別人的範本只留克隆與使用手冊，不然老師會看到按了就 403 的選項 */
function rowMenuItems({ template, canManage, cycleBusy, onClone, onEdit, onManual, onRetry, onCycle, onDelete }, t) {
  const items = [{
    key: "clone",
    icon: "content_copy",
    label: t("TemplatesPage.menuClone"),
    disabled: template.status !== "ready",
    onSelect: () => onClone(template),
  }];
  if (canManage) {
    items.push({ key: "edit", icon: "edit", label: t("TemplatesPage.menuEdit"), onSelect: () => onEdit(template) });
  }
  if (template.attachment_count > 0) {
    items.push({
      key: "manual",
      icon: "description",
      label: t("TemplatesPage.menuManual", { count: template.attachment_count }),
      onSelect: () => onManual(template),
    });
  }
  if (!canManage) return items;

  const cycleItems = [];
  if (template.status === "failed") {
    cycleItems.push({ key: "retry", icon: "restart_alt", label: t("TemplatesPage.menuRetry"), disabled: cycleBusy, onSelect: () => onRetry(template.id) });
  }
  if (template.status === "ready") {
    cycleItems.push({ key: "startCycle", icon: "sync", label: t("TemplatesPage.menuStartCycle"), disabled: cycleBusy, onSelect: () => onCycle(template.id, "start") });
  }
  if (template.status === "updating") {
    cycleItems.push(
      { key: "finishCycle", icon: "sync", label: t("TemplatesPage.menuFinishCycle"), disabled: cycleBusy, onSelect: () => onCycle(template.id, "finish") },
      { key: "cancelCycle", icon: "cancel", label: t("TemplatesPage.menuCancelCycle"), danger: true, disabled: cycleBusy, onSelect: () => onCycle(template.id, "cancel") },
    );
  }
  /* 更新循環這組跟上面隔一條線；建立中、已刪除的範本沒有這組，就只剩刪除前那一條 */
  if (cycleItems.length > 0) cycleItems[0] = { ...cycleItems[0], separatorBefore: true };
  return [
    ...items,
    ...cycleItems,
    { key: "delete", icon: "delete_outline", label: t("TemplatesPage.menuDelete"), danger: true, separatorBefore: true, onSelect: () => onDelete(template) },
  ];
}

/* ── 表格欄位（TanStack Table）──
   v9 的 header／cell 會被當元件掛載，欄位定義放模組層級才不會每次 render 整格重新掛載。
   「⋯」選單的開關狀態在 ManagementRow，經 rowState 交給動作欄 */
const columnHelper = createColumnHelper();

function useColumns() {
  const { t } = useTranslation("resource");
  return [
    t("TemplatesPage.columnName"),
    t("TemplatesPage.columnVmid"),
    t("TemplatesPage.columnType"),
    t("TemplatesPage.columnStatus"),
    t("TemplatesPage.columnVisibility"),
    t("TemplatesPage.columnVersion"),
    t("TemplatesPage.columnActions"),
  ];
}

/* 欄名來自 useColumns() */
function ColumnTitle({ index }) {
  return useColumns()[index];
}

/* ── 窄版收欄（useTableFit） ──
   表格區不夠寬時依序收起版本、類型、VMID、可見範圍：前三樣收進名稱下面一行小字，可見範圍收到狀態底下。
   欄寬只寫在這裡：可見範圍只有「全部可見／私人」兩種，110px 放得下（英文 Visible to Everyone 折兩行），
   英文的 Actions 表頭要 80px；狀態徽章不換行，英文的 Update cycle in progress 放不下時在欄內截斷（title 看全文）。
   全部欄 830px，1366 筆電（表格區約 944px）不用捲；收掉 VMID、類型、版本後 560px，
   1440 開著 AI 助手（約 567px）、窄視窗（約 600px）都還放得下可見範圍這一欄。
   收到底（名稱、狀態、操作 450px）手機（約 325～380px）仍放不下就改成卡片：名稱＋VMID、狀態徽章、⋮；
   類型、可見範圍、版本與描述點卡片展開（templateCardDetails，範本沒有詳情頁） */
/* 類型是分類、不是狀態，寫純文字不做膠囊（整張表只留狀態一種膠囊）。
   qemu 是 Proxmox 內部名稱，對使用者寫 VM，跟「我的資源」的「虛擬機 (VM)」同一個說法；縮寫各語系通用 */
const TEMPLATE_TYPE_LABELS = Object.freeze({ qemu: "VM", lxc: "LXC" });

function templateTypeLabel(type) {
  return TEMPLATE_TYPE_LABELS[type] ?? type;
}

const TEMPLATE_FIT_COLUMNS = Object.freeze([
  { id: "name", width: 230 },
  { id: "pve_vmid", width: 90, fold: 3 },
  { id: "resource_type", width: 100, fold: 2 },
  { id: "status", width: 140 },
  { id: "visibility", width: 110, fold: 4 },
  { id: "version", width: 80, fold: 1 },
  { id: "actions", width: 80 },
]);

/* 卡片點開後列出的欄；描述不是一欄（表格裡寫在名稱底下），卡片上不擠，放在展開區最後；
   錯誤原因也只在展開區完整列出，表格裡只顯示一行（title 看全文） */
function templateCardDetails(t) {
  return [
    "resource_type",
    "visibility",
    "version",
    { id: "error_message", label: t("TemplatesPage.cardError"), render: ({ row }) => row.original.error_message },
    { id: "description", label: t("TemplatesPage.cardDescription"), render: ({ row }) => row.original.description },
  ];
}

/* 卡片的說明行只留 VMID（克隆、對照 PVE 時認得出是哪一台）；描述與類型、版本不擠在卡片上（在展開區）。
   範本壞掉（PVE 上找不到）、不能設密碼的提示與失敗原因照樣留：這些是「現在能不能用」，不是次要資訊 */
function TemplateNameCell({ template }) {
  const { t } = useTranslation("resource");
  const fit = useTableFitContext();
  /* 建立中的範本還沒有 VMID：卡片就不寫這一行 */
  const cardMeta = template.pve_vmid != null ? `${t("TemplatesPage.columnVmid")} ${template.pve_vmid}` : "";
  const foldedMeta = fit.cards ? cardMeta : [
    fit.isFolded("pve_vmid") && template.pve_vmid,
    fit.isFolded("resource_type") && templateTypeLabel(template.resource_type),
    fit.isFolded("version") && t("TemplatesPage.versionLabel", { version: template.version }),
  ].filter(Boolean).join(" · ");
  return (
    <>
      <div className={styles.nameCell}>
        <span className={styles.namePrimary}>{template.name}</span>
        {template.pve_exists === false && template.status === "ready" && (
          <span className={styles.pveMissing} title={t("TemplatesPage.pveMissingTitle")}>
            <MIcon name="warning" size={13} />
            {t("TemplatesPage.pveMissingLabel")}
          </span>
        )}
        {template.password_settable === false && (
          <span
            className={`${styles.badge} ${styles.badge_muted}`}
            title={t("TemplatesPage.passwordUnsettableTitle")}
          >
            <MIcon name="lock" size={13} />
            <span className={styles.badgeText}>{t("TemplatesPage.passwordUnsettableLabel")}</span>
          </span>
        )}
      </div>
      {foldedMeta && <p className={`${styles.nameDesc} ${styles.monoMeta}`}>{foldedMeta}</p>}
      {template.description && !fit.cards && (
        <p className={styles.nameDesc}>{template.description}</p>
      )}
      {template.error_message && (
        <p className={styles.nameError} title={template.error_message}>{template.error_message}</p>
      )}
    </>
  );
}

function VisibilityCell({ template }) {
  const { t } = useTranslation("resource");
  return visibilityLabel(template, t);
}

/* 窄版收起可見範圍時，改寫在狀態徽章底下；卡片只畫徽章（可見範圍在展開區） */
function TemplateStatusCell({ template }) {
  const { t } = useTranslation("resource");
  const fit = useTableFitContext();
  return <>
    <TemplateStatusBadge status={template.status} />
    {fit.isFolded("visibility") && !fit.cards && <p className={styles.foldedLine}>{visibilityLabel(template, t)}</p>}
  </>;
}

function VersionCell({ version }) {
  const { t } = useTranslation("resource");
  return t("TemplatesPage.versionLabel", { version });
}

function TemplateMenuCell({
  template,
  cycleBusy,
  menuOpen,
  menuClosing,
  menuBtnRef,
  onToggleMenu,
  onCloseMenu,
  canManage,
  onClone,
  onEdit,
  onManual,
  onRetry,
  onCycle,
  onDelete,
}) {
  const { t } = useTranslation("resource");
  return (
    <div className={styles.menuWrap}>
      {menuOpen && (
        <ActionMenu
          anchorRef={menuBtnRef}
          ariaLabel={t("TemplatesPage.moreActionsTitle")}
          items={rowMenuItems({ template, canManage, cycleBusy, onClone, onEdit, onManual, onRetry, onCycle, onDelete }, t)}
          onClose={onCloseMenu}
          closing={menuClosing}
        />
      )}
      <button
        ref={menuBtnRef}
        type="button"
        className={styles.menuBtn}
        data-guide="templates-menu"
        onClick={onToggleMenu}
        title={t("TemplatesPage.moreActionsTitle")}
        aria-label={t("TemplatesPage.moreActionsTitle")}
        aria-haspopup="menu"
        aria-expanded={menuOpen && !menuClosing}
      >
        <MIcon name="more_vert" size={18} />
      </button>
    </div>
  );
}

const templateColumns = columnHelper.columns([
  columnHelper.accessor("name", {
    header: () => <ColumnTitle index={0} />,
    cell: ({ row }) => <TemplateNameCell template={row.original} />,
    meta: { thClassName: styles.th, tdClassName: styles.td, tdProps: { "data-guide": "templates-name" } },
  }),
  columnHelper.accessor("pve_vmid", {
    header: () => <ColumnTitle index={1} />,
    cell: ({ row }) => row.original.pve_vmid,
    meta: { thClassName: styles.th, tdClassName: `${styles.td} ${styles.monoCell}` },
  }),
  columnHelper.accessor("resource_type", {
    header: () => <ColumnTitle index={2} />,
    cell: ({ row }) => templateTypeLabel(row.original.resource_type),
    meta: { thClassName: styles.th, tdClassName: `${styles.td} ${styles.mutedCell}` },
  }),
  columnHelper.accessor("status", {
    header: () => <ColumnTitle index={3} />,
    cell: ({ row }) => <TemplateStatusCell template={row.original} />,
    meta: { thClassName: styles.th, tdClassName: styles.td, tdProps: { "data-guide": "templates-status" } },
  }),
  columnHelper.accessor("visibility", {
    header: () => <ColumnTitle index={4} />,
    cell: ({ row }) => <VisibilityCell template={row.original} />,
    meta: { thClassName: styles.th, tdClassName: `${styles.td} ${styles.mutedCell}` },
  }),
  columnHelper.accessor("version", {
    header: () => <ColumnTitle index={5} />,
    cell: ({ row }) => <VersionCell version={row.original.version} />,
    meta: { thClassName: styles.th, tdClassName: `${styles.td} ${styles.mutedCell}` },
  }),
  columnHelper.display({
    id: "actions",
    header: () => <ColumnTitle index={6} />,
    cell: ({ row, rowState }) => <TemplateMenuCell template={row.original} {...rowState} />,
    meta: { align: "end", thClassName: styles.th, tdClassName: styles.td },
  }),
]);

/* row 是 TanStack 的列，template 是它的原始資料（一併傳進來，編譯後的元件才會跟著資料重繪） */
function ManagementRow({ row, template, canManage, cycleBusy, onClone, onEdit, onManual, onRetry, onCycle, onDelete }) {
  const [menuOpen, setMenuOpen] = useState(false);
  const menu = useDialogPresence(menuOpen, 130);
  const menuBtnRef = useRef(null);

  return (
    <tr className={styles.tr}>
      <DataTableCells
        row={row}
        rowState={{
          cycleBusy,
          menuOpen: menu.open,
          menuClosing: menu.closing,
          menuBtnRef,
          onToggleMenu: () => setMenuOpen((v) => !v),
          onCloseMenu: () => setMenuOpen(false),
          canManage,
          onClone,
          onEdit,
          onManual,
          onRetry,
          onCycle,
          onDelete,
        }}
      />
    </tr>
  );
}

export default function TemplatesPage() {
  const { t } = useTranslation("resource");
  const toast = useToast();
  const trashedToast = useTrashedToast();
  const confirm = useConfirm();
  /* 管理動作（編輯／更新循環／重新轉換／刪除）只給擁有者與管理員看：後端 require_template_owner 本來就會擋，
     但老師看到別人的全域範本選單裡有「刪除」按了才 403（2026-11-06 ntub 實測） */
  const { user } = useAuth();
  const isAdmin = isAdminUser(user);
  /* 範本清單走 TanStack Query：有建立中／更新中的範本時 4 秒輪詢，否則 30 秒；分頁隱藏時暫停。
     載入失敗提示一次（同一串失敗不重複提示，成功過再失敗才再提示），已有資料時沿用原清單；首載失敗當成沒有範本 */
  const templatesQuery = useTemplatesQuery();
  const templateCache = useTemplateCacheUpdater();
  const templatesData = templatesQuery.data;

  /* 「首載失敗」看 useLoadError：沒資料時 v5 每次重試都把 isError 清掉，直接看它會在重試期間閃回整頁載入中 */
  const templatesLoadError = useLoadError(templatesQuery).error;
  const templates = templatesData ?? (templatesLoadError ? NO_TEMPLATES : null);
  const templatesFailedMessage = useLoadFailureMessage(templatesQuery, t("Error.generic", { ns: "common" }));
  useEffect(() => {
    if (templatesFailedMessage) toast.error(templatesFailedMessage);
  }, [templatesFailedMessage, toast]);
  const [createOpen, setCreateOpen] = useState(false);
  const [editTarget, setEditTarget] = useState(null);
  const [cloneTarget, setCloneTarget] = useState(null);
  const [manualTarget, setManualTarget] = useState(null);
  const createDialog  = useDialogPresence(createOpen);
  const editDialog    = useDialogPresence(editTarget);
  const manualDialog  = useDialogPresence(manualTarget);
  const cloneDialog   = useDialogPresence(cloneTarget);
  const [cycleBusy, setCycleBusy] = useState(false);

  /** 操作後重抓清單（畫面沿用現有資料不閃）；呼叫端等它完成才解除忙碌狀態 */
  const reload = () => templateCache.invalidate();

  const handleCycle = async (templateId, action) => {
    if (action === "finish") {
      const ok = await confirm({
        title: t("TemplatesPage.finishCycleConfirmTitle"),
        message: t("TemplatesPage.finishCycleConfirmMessage"),
        confirmText: t("TemplatesPage.shutdownAndConvert"),
        danger: true,
      });
      if (!ok) return;
    }
    if (action === "cancel") {
      const ok = await confirm({
        title: t("TemplatesPage.cancelCycleConfirmTitle"),
        message: t("TemplatesPage.cancelCycleConfirmMessage"),
        confirmText: t("TemplatesPage.cancelCycleConfirmButton"),
        danger: true,
      });
      if (!ok) return;
    }
    setCycleBusy(true);
    try {
      if (action === "start") await TemplatesService.startUpdateCycle(templateId);
      else if (action === "finish") await TemplatesService.finishUpdateCycle(templateId);
      else await TemplatesService.cancelUpdateCycle(templateId);
      toast.success(
        action === "start"
          ? t("TemplatesPage.cycleStartedToast")
          : action === "finish"
            ? t("TemplatesPage.cycleFinishedToast")
            : t("TemplatesPage.cycleCancelledToast"),
      );
      await reload();
    } catch (e) {
      toast.error(e?.message ?? t("TemplatesPage.cycleActionFailed"));
    } finally {
      setCycleBusy(false);
    }
  };

  const handleRetry = async (templateId) => {
    const ok = await confirm({
      title: t("TemplatesPage.retryConfirmTitle"),
      message: t("TemplatesPage.retryConfirmMessage"),
      confirmText: t("TemplatesPage.shutdownAndConvert"),
      danger: true,
    });
    if (!ok) return;
    setCycleBusy(true);
    try {
      await TemplatesService.retry(templateId);
      toast.success(t("TemplatesPage.retryToast"));
      await reload();
    } catch (e) {
      toast.error(e?.message ?? t("TemplatesPage.retryFailed"));
    } finally {
      setCycleBusy(false);
    }
  };

  /* 刪除確認走共用 useConfirm（樣式規範：勿自建本地 ConfirmModal）。
     範本立刻移到資源回收桶（不排背景工作），重抓清單它就不在了 */
  const handleDelete = async (template) => {
    const ok = await confirm({
      title: t("TemplatesPage.deleteConfirmTitle", { name: template.name }),
      message: t("TemplatesPage.deleteConfirmDesc"),
      confirmText: t("TemplatesPage.confirmDelete"),
      danger: true,
    });
    if (!ok) return;
    try {
      await TemplatesService.remove(template.id);
      trashedToast({ items: [{ kind: "template", id: template.id }], name: template.name });
      await reload();
    } catch (e) {
      toast.error(e?.message ?? t("TemplatesPage.deleteFailed"));
    }
  };

  const list = templates ?? NO_TEMPLATES;
  const table = useTable({
    features: baseFeatures,
    columns: templateColumns,
    data: list,
    getRowId: (template) => String(template.id),
  });
  const fit = useTableFit(TEMPLATE_FIT_COLUMNS);

  return (
    <div className={styles.page}>
      <PageHeader title={t("TemplatesPage.pageTitle")}>
        {/* 有範本才在頁首放「從 VM 建立」；沒有時空狀態那顆就是唯一入口，載入中也先不放 */}
        {list.length > 0 && (
          <div className={styles.pageActions}>
            <button
              type="button"
              className={styles.btnPrimary}
              data-guide="templates-create"
              onClick={() => setCreateOpen(true)}
            >
              <MIcon name="add" size={16} />
              {t("TemplatesPage.createFromVm")}
            </button>
          </div>
        )}
      </PageHeader>

      {templates === null ? (
        <LoadingState fullPage text={t("TemplatesPage.loadingTemplates")} />
      ) : list.length === 0 ? (
        /* 同資源管理、GPU 管理：頁面層級空狀態不包卡片，直接在剩餘高度垂直置中 */
        <EmptyState
          icon="widgets"
          title={t("TemplatesPage.emptyTitle")}
          action={<button type="button" className={styles.btnPrimary} data-guide="templates-create" onClick={() => setCreateOpen(true)}><MIcon name="add" size={16} />{t("TemplatesPage.createFromVm")}</button>}
        />
      ) : (
        <div className={styles.card} data-guide="templates-table">
          <div ref={fit.ref} className={styles.tableScroll}>
          <DataTable
            table={table}
            className={styles.table}
            fit={fit}
            cardDetails={templateCardDetails(t)}
            renderRow={(row) => (
              <ManagementRow
                key={row.id}
                row={row}
                template={row.original}
                canManage={isAdmin || (Boolean(user?.id) && row.original.owner_id === user.id)}
                cycleBusy={cycleBusy}
                onClone={setCloneTarget}
                onEdit={setEditTarget}
                onManual={setManualTarget}
                onRetry={handleRetry}
                onCycle={handleCycle}
                onDelete={handleDelete}
              />
            )}
          />
          </div>
        </div>
      )}

      {createDialog.open && (
        <TemplateFormDialog
          closing={createDialog.closing}
          onClose={() => setCreateOpen(false)}
          onSaved={() => reload()}
        />
      )}
      {editDialog.open && (
        <TemplateFormDialog
          template={editDialog.item}
          closing={editDialog.closing}
          onClose={() => setEditTarget(null)}
          onSaved={() => reload()}
        />
      )}
      {manualDialog.open && (
        <ManualDialog
          template={manualDialog.item}
          closing={manualDialog.closing}
          onClose={() => setManualTarget(null)}
        />
      )}
      {cloneDialog.open && (
        <TemplateCloneDialog
          template={cloneDialog.item}
          closing={cloneDialog.closing}
          onClose={() => setCloneTarget(null)}
        />
      )}
    </div>
  );
}
