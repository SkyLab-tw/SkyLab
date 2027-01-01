import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import { useQueryClient } from "@tanstack/react-query";
import { createColumnHelper, useTable } from "@tanstack/react-table";
import styles from "./IpManagementPage.module.scss";
import MIcon from "../../../components/MIcon";
import DataTable from "../../../components/DataTable/DataTable";
import { useTableFitContext } from "../../../components/DataTable/TableFitContext";
import { baseFeatures } from "../../../components/DataTable/features";
import LoadingState from "../../../components/LoadingState/LoadingState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import SubnetConfigForm from "./SubnetConfigForm";
import { useAuth } from "../../../contexts/AuthContext";
import SharedEmptyState from "../../../components/EmptyState/EmptyState";
import { IpManagementService } from "../../../services/ipManagement";
import {
  ipManagementKeys,
  useIpAllocationsQuery,
  useIpManagementCacheUpdater,
  useIpStatusQuery,
  useSubnetQuery,
} from "../../../queries/ipManagement";
import { LIST_REFRESH_INTERVAL } from "../../../queries/queryClient";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { useToast } from "../../../hooks/useToast";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import useDialogPresence from "../../../hooks/useDialogPresence";
import useTableFit from "../../../hooks/useTableFit";
import PageHeader from "../../../components/PageHeader/PageHeader";
import Pagination from "../../../components/Pagination/Pagination";
import { formatDate, formatDateTime } from "../../../utils/formatDate";
import { isAdminUser } from "../../../utils/roles";

function EmptyState({ variant, canConfigure, onConfigure, onClearFilter }) {
  const { t } = useTranslation("system");
  if (variant === "unconfigured") {
    return (
      <SharedEmptyState
        icon="lan"
        title={t("IpManagementPage.emptyUnconfigured")}
        action={
          canConfigure ? (
            <button type="button" className={styles.btnPrimary} onClick={onConfigure} data-guide="ip-create-subnet">
              <MIcon name="add" size={18} />
              {t("IpManagementPage.createSubnetConfig")}
            </button>
          ) : null
        }
      />
    );
  }

  const isNoMatch = variant === "no-match";
  return (
    <SharedEmptyState
      icon={isNoMatch ? "search_off" : "inbox"}
      title={isNoMatch ? t("IpManagementPage.emptyNoMatch") : t("IpManagementPage.emptyNoData")}
      action={isNoMatch ? <button type="button" className={styles.btnSecondary} onClick={onClearFilter}><MIcon name="filter_alt_off" size={16} />{t("EmptyState.clearFilters", { ns: "common" })}</button> : undefined}
    />
  );
}

function PurposeBadge({ purpose }) {
  const { t } = useTranslation("system");
  const PURPOSE_LABELS = {
    vm: "VM",
    lxc: "LXC",
    gateway_vm: "Gateway VM",
    subnet_gateway: t("IpManagementPage.purposeGateway"),
    platform_host: t("IpManagementPage.purposePlatformHost"),
    reserved: t("IpManagementPage.purposeReserved"),
    class_reserved: t("IpManagementPage.purposeClassReserved"),
    quick_practice_reserved: t("IpManagementPage.purposeQuickPracticeReserved"),
    released: t("IpManagementPage.purposeReleased"),
  };
  const label = PURPOSE_LABELS[purpose] ?? purpose ?? "—";
  /* 只有「已釋放」光看標籤不夠：為什麼機器刪了 IP 還佔著，寫在 title */
  const hint = purpose === "released" ? t("IpManagementPage.purposeReleasedHint") : undefined;
  return (
    <span className={`${styles.badge} ${styles[`badge_${purpose}`] ?? styles.badge_unknown}`} title={hint}>
      {label}
    </span>
  );
}

/** 表頭文字（header 是元件，可以直接用 hook） */
function ColTitle({ name }) {
  const { t } = useTranslation("system");
  return t(`IpManagementPage.${name}`);
}

/* ── 窄版收欄（useTableFit） ──
   表格區不夠寬時依序收起備註、分配時間、VMID；IP 位址與用途永遠在（這張表沒有狀態與操作欄，用途徽章就是這一列的分類）。
   VMID、備註是這個 IP 給誰用，收進 IP 位址底下；分配時間收到用途徽章底下（只寫日期，完整時間在 title）。
   備註多半是系統寫的「VMID 101」「班級預留 …」，跟 VMID、用途重複，所以最先收。
   欄寬只寫在這裡：IP 欄放得下圖示＋「192.168.100.254」（Mac 的等寬字較寬，約 200px）；
   用途欄放得下英文最長的「Quick practice reserved」徽章（約 195px）；分配時間（英文 11/17/2026, 14:30:15）不換行要 180px。
   全部欄 860px：1366、1440 筆電（約 929～1018px）不用收；1100 寬視窗（約 678px）收掉備註剩 660px；
   1440 開著 AI 助手（約 567px）再收分配時間剩 480px；表格區 448px 連 VMID 也收，只剩 IP、用途 400px。
   手機（約 325～380px）放不下就改成卡片：IP＋用途徽章、有 VMID 時一行「VMID 101」（這個 IP 給誰用）；
   分配時間與備註點卡片展開（ALLOCATION_CARD_DETAILS） */
const ALLOCATION_FIT_COLUMNS = Object.freeze([
  { id: "ip_address", width: 200 },
  { id: "purpose", width: 200 },
  { id: "vmid", width: 80, fold: 3 },
  { id: "allocated_at", width: 180, fold: 2 },
  { id: "description", width: 200, fold: 1 },
]);

/* 卡片點開後列出的欄（IP 配發沒有詳情頁，原地展開） */
const ALLOCATION_CARD_DETAILS = Object.freeze(["allocated_at", "description"]);

/* IP 欄：IP 單行（不從中間折開，title 看全文），收起的 VMID、備註依序接在底下，都是單行截斷。
   兩欄都收起時，備註已經寫了「VMID 101」（系統配發的備註就是這樣寫）就不再另起一行重複。
   卡片只留 IP 與 VMID（圖示也拿掉，手機上讓 IP 寬一點），備註點卡片展開看 */
function AddressCell({ allocation }) {
  const fit = useTableFitContext();
  const { ip_address: ip, vmid, description } = allocation;
  const foldedDescription = fit.isFolded("description") && !fit.cards ? description : null;
  const foldedVmid = fit.isFolded("vmid") && vmid != null && !foldedDescription?.includes(`VMID ${vmid}`);
  return (
    <div className={styles.nameCell}>
      {!fit.cards && (
        <div className={styles.nameIcon}>
          <MIcon name="device_hub" size={18} />
        </div>
      )}
      <div className={styles.nameText}>
        <div className={styles.namePrimary} title={ip}>{ip}</div>
        {foldedVmid && <div className={styles.nameSub}>VMID {vmid}</div>}
        {foldedDescription && <div className={styles.nameSub} title={foldedDescription}>{foldedDescription}</div>}
      </div>
    </div>
  );
}

/* 用途欄：收起的分配時間接在徽章底下，只寫日期（光看日期看不出是什麼，加欄名），完整時間在 title。
   卡片只畫徽章，分配時間在展開區 */
function PurposeCell({ allocation }) {
  const { t } = useTranslation("system");
  const fit = useTableFitContext();
  const allocatedAt = allocation.allocated_at;
  if (fit.cards) return <PurposeBadge purpose={allocation.purpose} />;
  return (
    <>
      <PurposeBadge purpose={allocation.purpose} />
      {fit.isFolded("allocated_at") && allocatedAt && (
        <div className={styles.foldedLine} title={formatDateTime(allocatedAt)}>
          {t("IpManagementPage.colAllocatedAt")} {formatDate(allocatedAt)}
        </div>
      )}
    </>
  );
}

const columnHelper = createColumnHelper();

/* 欄位定義放模組層級：FlexRender 把函式型的 header／cell 當元件掛載，render 裡新建會整格重新掛載。
   欄寬與收合順序在 ALLOCATION_FIT_COLUMNS（id 要對得上） */
const allocationColumns = columnHelper.columns([
  columnHelper.accessor("ip_address", {
    header: () => <ColTitle name="colIpAddress" />,
    cell: ({ row }) => <AddressCell allocation={row.original} />,
    meta: { thClassName: styles.th, tdClassName: styles.td },
  }),
  columnHelper.accessor("purpose", {
    header: () => <ColTitle name="colPurpose" />,
    cell: ({ row }) => <PurposeCell allocation={row.original} />,
    meta: { thClassName: styles.th, tdClassName: styles.td },
  }),
  columnHelper.accessor("vmid", {
    header: "VMID",
    cell: ({ row }) => row.original.vmid ?? "—",
    meta: { thClassName: styles.th, tdClassName: styles.td },
  }),
  columnHelper.accessor("allocated_at", {
    header: () => <ColTitle name="colAllocatedAt" />,
    cell: ({ row }) => formatDateTime(row.original.allocated_at),
    meta: { thClassName: styles.th, tdClassName: `${styles.td} ${styles.tdNowrap}` },
  }),
  columnHelper.accessor("description", {
    header: () => <ColTitle name="colDescription" />,
    cell: ({ row }) => row.original.description ?? "—",
    /* 單行截斷，全文放在 td 的 title，滑過可看被截斷的備註 */
    meta: {
      thClassName: styles.th,
      tdClassName: `${styles.td} ${styles.tdTruncate}`,
      tdProps: (row) => ({ title: row.original.description ?? undefined }),
    },
  }),
]);

const allocationRowClassName = () => styles.tr;

const PAGE_SIZE = 50;

const EMPTY = Object.freeze([]);

/** 佔用網段、CIDR 不能再改的配發用途（與後端 ip_management_service 一致） */
const CIDR_LOCKING_PURPOSES = new Set(["vm", "lxc", "class_reserved", "quick_practice_reserved"]);

export default function IpManagementPage() {
  const { t } = useTranslation("system");
  const toast = useToast();
  const confirm = useConfirm();
  const { user } = useAuth();
  const isAdmin = isAdminUser(user);

  const [filter, setFilter] = useState("");
  /* 開窗時快照 config：Modal 內表單自持狀態，背景刷新不會洗掉輸入 */
  const [editing, setEditing] = useState(null); // null | { config }
  const editPresence = useDialogPresence(editing);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);

  /* 三份資料走 TanStack Query，背景 30 秒刷新、分頁隱藏時暫停；
     表單開窗時快照 config，背景刷新不會影響輸入。
     讀取失敗（還沒資料）時內容區顯示錯誤與重試，不顯示成未設定／沒有資料 */
  const allocationsQuery = useIpAllocationsQuery();
  const subnetQuery = useSubnetQuery({ refetchInterval: LIST_REFRESH_INTERVAL });
  const statusQuery = useIpStatusQuery();
  const ipCache = useIpManagementCacheUpdater();
  const queryClient = useQueryClient();
  const allocations = allocationsQuery.data?.allocations ?? EMPTY;
  const subnet = subnetQuery.data ?? null;
  const status = statusQuery.data ?? null;
  /* 第一次載入等三份都回來（或失敗）才顯示，免得子網還沒到就先閃「尚未設定」；
     之後的重抓保留舊畫面 */
  /* 沒資料時 v5 每次重抓都把 status 改回 pending：直接看 isPending 的話，首載失敗（例如非管理員打 subnet
     一律 403）後每次背景重試都會閃回整頁載入中，所以三份都看 useQueryView */
  const allocationsView = useQueryView(allocationsQuery);
  const subnetView = useQueryView(subnetQuery);
  const statusView = useQueryView(statusQuery);
  const loading = allocationsView.loading || subnetView.loading || statusView.loading;

  /* 三支查詢首載失敗（還沒資料）時，不能把「讀不到」顯示成「尚未設定／沒有資料」：
     後端暫時連不上跟真的沒有設定長得一樣，會讓管理員以為設定不見了而重建、蓋掉原設定。
     配發清單失敗就顯示錯誤；子網與狀態都還沒拿到資料，且至少一支失敗時也顯示錯誤。
     子網查詢非管理員一律 403，不算失敗（非管理員靠 status 判斷是否已設定）。
     是否已知要用「有沒有資料」判斷，不能看 isSuccess：背景重抓失敗時 status 會變成 error、
     isSuccess 變 false，但手上仍有上次抓到的資料（子網未設定時 data 是 null，也算已知） */
  const configKnown = subnetQuery.data !== undefined || statusQuery.data !== undefined;
  const loadFailed = Boolean(
    allocationsView.error
    || (!configKnown && (statusView.error || (isAdmin && subnetView.error))),
  );
  async function retryLoad() {
    await Promise.all([
      allocationsView.retry(),
      statusView.retry(),
      ...(isAdmin ? [subnetView.retry()] : []),
    ]);
  }

  /* 背景刷新失敗維持靜默、沿用舊清單；只有手上沒資料時才提示。
     依賴用布林＋訊息字串，沒資料時的背景重試回同樣的錯誤不會每 30 秒再跳一次 */
  const allocationsLoadErrorMessage = allocationsView.error
    ? allocationsView.error?.message ?? t("Error.generic", { ns: "common" })
    : null;
  useEffect(() => {
    if (allocationsLoadErrorMessage) toast.error(allocationsLoadErrorMessage);
  }, [allocationsLoadErrorMessage, toast]);

  /* getSubnet 需要管理員權限，非管理員只能靠 status 判斷是否已設定 */
  const configured = Boolean(subnet) || Boolean(status?.configured);

  /* 已有 VM/LXC 佔用網段、或還有班級／快速練習的預留時後端不允許改 CIDR，先在表單擋下來
     （預留是依目前網段算好的 IP，改網段後班級建機才會失敗） */
  const cidrLocked = useMemo(
    () => allocations.some((a) => CIDR_LOCKING_PURPOSES.has(a.purpose)),
    [allocations],
  );

  const stats = useMemo(() => {
    /* 子網與狀態都還沒有任何來源、且載入失敗時不能把統計顯示成 0：那會被看成總 IP 為 0。
       查詢成功且確定未設定（status 回 configured: false、數字是 0）時 loadFailed 為 false，照舊顯示 0 */
    if (loadFailed && subnet == null && status == null) {
      return { total: null, used: null, free: null };
    }
    const total = subnet?.total_ips ?? status?.total_ips ?? 0;
    const used  = subnet?.used_ips  ?? status?.used_ips  ?? allocations.length;
    const free  = subnet?.available_ips ?? status?.available_ips ?? Math.max(0, total - used);
    return { total, used, free };
  }, [allocations, loadFailed, subnet, status]);

  const visible = useMemo(() => {
    const q = filter.trim().toLowerCase();
    if (!q) return allocations;
    return allocations.filter(
      (a) =>
        (a.ip_address ?? "").toLowerCase().includes(q) ||
        (a.description ?? "").toLowerCase().includes(q) ||
        String(a.vmid ?? "").includes(q),
    );
  }, [allocations, filter]);

  /* 前端分頁：一個 /24 就是 254 列，不分頁會一次全部渲染 */
  const [page, setPage] = useState(0);
  useEffect(() => { setPage(0); }, [filter]);
  const totalPages = Math.max(1, Math.ceil(visible.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages - 1);
  const pagedAllocations = useMemo(
    () => visible.slice(safePage * PAGE_SIZE, (safePage + 1) * PAGE_SIZE),
    [visible, safePage],
  );
  /* 分頁仍由頁面切片（換頁、搜尋時回第一頁的規則照舊），表格只渲染當頁的列 */
  const table = useTable({
    features: baseFeatures,
    columns: allocationColumns,
    data: pagedAllocations,
    getRowId: (a) => a.ip_address,
  });
  const fit = useTableFit(ALLOCATION_FIT_COLUMNS);

  const emptyVariant = !configured
    ? "unconfigured"
    : allocations.length === 0
      ? "no-data"
      : "no-match";

  async function handleSave(payload) {
    setSaving(true);
    try {
      const saved = await IpManagementService.upsertSubnet(payload);
      /* 封鎖網段是存檔後才逐台套用到防火牆；有機器套用失敗要讓管理員看到，
         否則會以為校內網段已封鎖、實際沒有 */
      /* Gateway UFW 放行範圍同步失敗時設定已存檔，但新範圍的轉發連不進來：
         用警告提示並說明怎麼處理（重新安裝 Gateway 或修好連線後再存一次，
         每次存檔都會重新嘗試同步）。not_configured 代表 Gateway 尚未設定，
         不算錯誤，照常顯示儲存成功 */
      const forwardSyncFailed = saved?.forward_ufw_sync === "failed";
      if (forwardSyncFailed) {
        toast.warning(
          t("IpManagementPage.toastForwardUfwSyncFailed", {
            start: saved.forward_port_start,
            end: saved.forward_port_end,
          }),
        );
      }
      const syncErrors = saved?.block_sync?.errors ?? [];
      if (syncErrors.length > 0) {
        /* block_sync.errors 是逐筆錯誤，不是逐台：同一台機器每個封鎖網段失敗各一筆，
           機器清單拿不到時則是一筆 vmid 為 null 的錯誤。先去重再算台數 */
        const unlisted = syncErrors.find((e) => e.vmid == null);
        if (unlisted) {
          /* 整批同步沒有執行（例如機器清單拿不到），不能說成只有幾台機器失敗 */
          toast.error(
            t("IpManagementPage.toastBlockSyncFailed", {
              error: unlisted.error || t("Error.generic", { ns: "common" }),
            }),
          );
        } else {
          const distinctVmids = [...new Set(syncErrors.map((e) => e.vmid))];
          toast.error(
            t("IpManagementPage.toastBlockSyncPartial", {
              count: distinctVmids.length,
              vmids: distinctVmids.slice(0, 10).join(", "),
            }),
          );
        }
      } else if (!forwardSyncFailed) {
        toast.success(t("IpManagementPage.toastSubnetSaved"));
      }
      /* 存檔回應就是最新的子網設定：先寫進快取再關窗，免得重抓完成前（或重抓失敗時）
         再按編輯拿到舊值、存檔把剛存的蓋回去。block_sync 與 forward_ufw_sync
         是這次同步的結果，不屬於子網設定 */
      if (saved) {
        const { block_sync: _blockSync, forward_ufw_sync: _forwardUfwSync, ...subnetConfig } = saved;
        await queryClient.cancelQueries({ queryKey: ipManagementKeys.subnet });
        queryClient.setQueryData(ipManagementKeys.subnet, subnetConfig);
      }
      setEditing(null);
      await ipCache.invalidate();
    } catch (e) {
      if (e?.timeout || e?.status === 408) {
        /* 逾時時後端可能已存入設定、仍在逐台同步到各機器：重抓清單與設定，
           並提示可能已儲存，不要當成確定失敗 */
        toast.error(t("IpManagementPage.toastSaveTimeout"));
        await ipCache.invalidate();
      } else {
        toast.error(e?.message ?? t("IpManagementPage.toastSaveSubnetFailed"));
      }
    } finally {
      setSaving(false);
    }
  }

  async function handleDelete() {
    const ok = await confirm({
      title: t("IpManagementPage.deleteSubnetTitle"),
      message: t("IpManagementPage.deleteSubnetMessage"),
      confirmText: t("IpManagementPage.delete"),
      danger: true,
    });
    if (!ok) return;
    setDeleting(true);
    try {
      await IpManagementService.deleteSubnet();
      toast.success(t("IpManagementPage.toastSubnetDeleted"));
      setEditing(null);
      /* 後端已刪除：先把子網快取設成沒有，之後的重抓就算失敗也不會留著已刪的子網 */
      await ipCache.clearSubnet();
      await ipCache.invalidate();
    } catch (e) {
      toast.error(e?.message ?? t("IpManagementPage.toastDeleteSubnetFailed"));
    } finally {
      setDeleting(false);
    }
  }

  return (
    <div className={styles.page}>
      <PageHeader title={t("IpManagementPage.pageTitle")}>
        {/* 還沒設定子網路時，下方空狀態的「建立子網路設定」就是入口；頁首只在真的拿到子網設定後放「編輯」，
            讀取失敗或還在路上時不開窗：config 是 null 會開出空白的新建表單，存檔就把既有設定蓋掉 */}
        {isAdmin && subnet && (
          <div className={styles.pageActions}>
            <button
              type="button"
              className={styles.btnPrimary}
              onClick={() => setEditing({ config: subnet })}
              data-guide="ip-edit-subnet"
            >
              <MIcon name="edit" size={18} />
              {t("IpManagementPage.editSubnetConfig")}
            </button>
          </div>
        )}
      </PageHeader>

      <div className={styles.statRow} data-guide="ip-stats">
        <div className={styles.statCard}>
          <div className={styles.statIcon}>
            <MIcon name="public" size={20} />
          </div>
          <div className={styles.statInfo}>
            <span className={styles.statLabel}>{t("IpManagementPage.statTotal")}</span>
            <span className={styles.statValue}>{stats.total ?? "—"}</span>
          </div>
        </div>
        <div className={styles.statCard}>
          <div className={`${styles.statIcon} ${styles.statIconOk}`}>
            <MIcon name="check_circle" size={20} />
          </div>
          <div className={styles.statInfo}>
            <span className={styles.statLabel}>{t("IpManagementPage.statAvailable")}</span>
            <span className={styles.statValue}>{stats.free ?? "—"}</span>
          </div>
        </div>
        <div className={styles.statCard}>
          <div className={`${styles.statIcon} ${styles.statIconBusy}`}>
            <MIcon name="lan" size={20} />
          </div>
          <div className={styles.statInfo}>
            <span className={styles.statLabel}>{t("IpManagementPage.statAllocated")}</span>
            <span className={styles.statValue}>{stats.used ?? "—"}</span>
          </div>
        </div>
      </div>

      {editPresence.open && (
        <SubnetConfigForm
          config={editPresence.item.config}
          cidrLocked={cidrLocked}
          saving={saving}
          deleting={deleting}
          closing={editPresence.closing}
          onSubmit={handleSave}
          onCancel={() => setEditing(null)}
          onDelete={handleDelete}
        />
      )}

      <div className={styles.toolbar} data-guide="ip-toolbar">
        <div className={styles.search}>
          <MIcon name="search" size={16} />
          <input
            type="text"
            className={styles.searchInput}
            placeholder={t("IpManagementPage.searchPlaceholder")}
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
        </div>
        {subnet && (
          <span className={styles.muted}>
            {t("IpManagementPage.subnetLabel")} <code className={styles.code}>{subnet.cidr}</code> · Bridge: <code className={styles.code}>{subnet.bridge_name}</code>
            {subnet.vlan_tag != null && (
              <> · VLAN: <code className={styles.code}>{subnet.vlan_tag}</code></>
            )}
          </span>
        )}
      </div>

      <div className={styles.content}>
        {loadFailed ? (
          /* 讀取失敗不能顯示成未設定／沒有資料：後端恢復後畫面會自己更正，或按重試 */
          <ErrorState onRetry={retryLoad} />
        ) : loading ? (
          <LoadingState fullPage text={t("IpManagementPage.loading")} />
        ) : visible.length === 0 ? (
          <EmptyState
            variant={emptyVariant}
            canConfigure={isAdmin && !editing}
            onConfigure={() => setEditing({ config: subnet })}
            onClearFilter={() => setFilter("")}
          />
        ) : (
          <div ref={fit.ref} className={styles.tableWrap} data-guide="ip-table">
            {/* 分頁與搜尋都會換掉整頁的列，欄寬由 fit 固定（colgroup）才不會每翻一頁就跳動（樣式規範表格規則二、四） */}
            <DataTable
              table={table}
              fit={fit}
              cardDetails={ALLOCATION_CARD_DETAILS}
              className={styles.table}
              rowClassName={allocationRowClassName}
            />
          </div>
        )}
        {!loading && totalPages > 1 && (
          <Pagination
            page={safePage}
            totalPages={totalPages}
            info={t("IpManagementPage.paginationInfo", { count: visible.length })}
            onChange={setPage}
          />
        )}
      </div>
    </div>
  );
}
