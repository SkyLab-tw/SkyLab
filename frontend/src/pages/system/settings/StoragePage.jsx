import { useEffect, useMemo, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import styles from "./settings.module.scss";
import MIcon from "../../../components/MIcon";
import LoadingState from "../../../components/LoadingState/LoadingState";
import EmptyState from "../../../components/EmptyState/EmptyState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import SegmentedControl from "../../../components/SegmentedControl/SegmentedControl";
import { useLoadFailureMessage, useQueryView } from "../../../hooks/useQueryLoadState";
import { useToast } from "../../../hooks/useToast";
import { ProxmoxConfigService } from "../../../services/proxmoxConfig";
import {
  proxmoxConfigKeys,
  usePveStoragesQuery,
  useProxmoxConfigCacheUpdater,
} from "../../../queries/proxmoxConfig";
import PageHeader from "../../../components/PageHeader/PageHeader";
import { joinList } from "../../../utils/joinList";

const EMPTY = Object.freeze([]);

/**
 * Storage（系統管理 → Storage）：各 PVE Storage 的速度等級、使用者優先度與啟用狀態，
 * 放置演算法據此挑選磁碟。2026-09 從「系統設定」的分頁拆成獨立頁面。
 */

/* 使用者優先度範圍，與後端 StorageUpdate.user_priority（ge=1, le=10）一致 */
export const PRIORITY_MIN = 1;
export const PRIORITY_MAX = 10;

/**
 * 優先度輸入框的草稿 → 要送出的值；不合法（空白、非整數、超出範圍）回 null。
 * 輸入框只在失焦／Enter 時才送出，避免每按一鍵就存檔並鎖住輸入框（打 "15" 只存到 1）。
 */
export function parsePriorityDraft(raw) {
  const text = String(raw ?? "").trim();
  if (!/^\d+$/.test(text)) return null;
  const value = Number(text);
  if (!Number.isInteger(value) || value < PRIORITY_MIN || value > PRIORITY_MAX) return null;
  return value;
}

/* 非受控的優先度輸入框：key 只用 storage.id，存檔回應不會重建輸入框而吃掉
   焦點與新草稿。已存值改變時，只有沒有焦點、或內容仍等於剛送出的值，
   才把輸入框換成新值；有焦點且內容已是新的草稿時保留原樣。
   還有未完成的優先度存檔時，若回來的值不是最後送出的那個值，
   也不改輸入框：那是較早一筆的結果，輸入框目前顯示的是後一筆要存的值 */
function PriorityInput({ storage, onCommit, hasPendingPriority }) {
  const inputRef = useRef(null);
  const lastSentRef = useRef(null);

  useEffect(() => {
    const input = inputRef.current;
    if (!input) return;
    if (hasPendingPriority?.(storage.id) && storage.user_priority !== lastSentRef.current) {
      return;
    }
    const focused = document.activeElement === input;
    const stillSent = lastSentRef.current !== null && input.value === String(lastSentRef.current);
    if (!focused || stillSent) {
      if (input.value !== String(storage.user_priority)) {
        input.value = String(storage.user_priority);
      }
    }
  }, [storage.user_priority]);

  return (
    <input
      ref={inputRef}
      type="number"
      min={PRIORITY_MIN}
      max={PRIORITY_MAX}
      step={1}
      className={styles.inlineInput}
      defaultValue={storage.user_priority}
      onBlur={(e) => {
        onCommit(storage, e.currentTarget, (value) => {
          lastSentRef.current = value;
        });
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          e.currentTarget.blur();
        }
      }}
    />
  );
}

/* ── Storage ───────────────────────────────────────── */
function StorageList() {
  const { t } = useTranslation("system");
  const toast = useToast();
  /* 清單走 TanStack Query；不背景輪詢，免得蓋掉輸入中的優先度草稿 */
  const storagesQuery = usePveStoragesQuery();
  const storageCache = useProxmoxConfigCacheUpdater();
  const queryClient = useQueryClient();
  const storages = storagesQuery.data ?? EMPTY;
  const { loading, error: loadError, retry: retryLoad } = useQueryView(storagesQuery);
  const [status, setStatus] = useState("all"); // all | enabled | disabled
  const [query, setQuery] = useState("");

  /* 同一串載入失敗只提示一次；畫面改顯示錯誤狀態與重試，不把失敗誤報成沒有設定 */
  const loadFailedMessage = useLoadFailureMessage(
    storagesQuery,
    t("SettingsPage.toastLoadStorageFailed"),
  );
  useEffect(() => {
    if (loadFailedMessage) toast.error(loadFailedMessage);
  }, [loadFailedMessage, toast]);

  // 只有一組 PVE 連線時不必再標註連線名稱
  const multiConnection = useMemo(
    () => new Set(storages.map((s) => s.connection_id ?? null)).size > 1,
    [storages],
  );

  const counts = useMemo(() => {
    const enabled = storages.filter((s) => s.enabled).length;
    return { all: storages.length, enabled, disabled: storages.length - enabled };
  }, [storages]);

  // 搜尋比對名稱、節點（共享 Storage 比對全部節點）、連線名稱與類型
  const visibleStorages = useMemo(() => {
    const q = query.trim().toLowerCase();
    return storages.filter((s) => {
      if (status === "enabled" && !s.enabled) return false;
      if (status === "disabled" && s.enabled) return false;
      if (!q) return true;
      return [s.storage, s.node_name, ...(s.node_names ?? []), s.connection_name, s.storage_type]
        .some((v) => (v ?? "").toLowerCase().includes(q));
    });
  }, [storages, status, query]);

  const hasFilter = status !== "all" || query.trim() !== "";

  /* 送出時才讀快取裡的最新一筆：排隊中的修改要建立在前一筆存檔的結果上，
     不可用觸發修改當下畫面上的舊值補齊未改欄位，否則會把剛改好的設定蓋回去 */
  function latestStorage(storageId) {
    const list = queryClient.getQueryData(proxmoxConfigKeys.storages);
    return Array.isArray(list) ? list.find((s) => s.id === storageId) : undefined;
  }

  async function executeSave(storageId, patch) {
    const base = latestStorage(storageId);
    if (!base) return false;
    /* 排隊期間已被前一筆存檔寫成相同值時不用再送（例如來回切換） */
    if (Object.entries(patch).every(([key, value]) => base[key] === value)) return true;
    try {
      /* 只送 patch 帶到的欄位：後端部分更新，沒帶的欄位維持現值，
         不用畫面上（或快取裡）的舊值把剛改好的設定蓋回去 */
      const updated = await ProxmoxConfigService.updateStorage(storageId, patch);
      /* 等快取寫入完成才算這筆存檔結束：排隊的下一筆要讀到這筆的新值再送出 */
      await storageCache.updateStorage(updated);
      const nodeCount = updated.node_names?.length ?? 1;
      toast.success(
        updated.is_shared && nodeCount > 1
          ? t("SettingsPage.toastStorageUpdatedMultiNode", { storage: base.storage, count: nodeCount })
          : t("SettingsPage.toastStorageUpdated", { storage: base.storage }),
      );
      return true;
    } catch (err) {
      toast.error(err?.message ?? t("SettingsPage.toastUpdateStorageFailed"));
      return false;
    }
  }

  /* 每列各有一條存檔佇列：同一列的修改依序送出，不互相取消或解鎖；
     不同列互不影響。控制項不因存檔中而停用，後續修改排隊等前一筆完成，
     以最新快取為基準送出（優先度失焦觸發的存檔不會吃掉緊接著的勾選） */
  const saveChainsRef = useRef(new Map());
  /* 每列最後一筆已排隊、還沒完成的優先度存檔：判斷草稿有沒有變與
     失敗要不要還原時，都要和這筆比，不能只看快取裡的舊值 */
  const pendingPriorityRef = useRef(new Map());
  function save(storage, patch) {
    const storageId = storage.id;
    const previous = saveChainsRef.current.get(storageId) ?? Promise.resolve();
    const run = previous.catch(() => {}).then(() => executeSave(storageId, patch));
    saveChainsRef.current.set(storageId, run);
    void run.then(() => {
      if (saveChainsRef.current.get(storageId) === run) saveChainsRef.current.delete(storageId);
    });
    return run;
  }

  /* 優先度草稿在失焦／Enter 才提交；不合法或沒變就還原成已存的值，存檔失敗也還原。
     存檔中照樣接受新的草稿，排進同一列的佇列裡；真正送出時才通知輸入框
     剛送出的值，讓它判斷前一筆回應要不要同步覆蓋目前的輸入 */
  async function commitPriority(storage, input, onSent) {
    const next = parsePriorityDraft(input.value);
    /* 還有未完成的優先度存檔時，基準是那筆要存的值，不是快取裡的舊值；
       否則改回和舊值相同的數字會被誤判成沒變而漏送。真正送出時
       executeSave 會再以最新快取去重相同的值 */
    const current =
      pendingPriorityRef.current.get(storage.id)?.value ??
      latestStorage(storage.id)?.user_priority ??
      storage.user_priority;
    if (next === null || next === current) {
      input.value = String(current);
      return;
    }
    const token = {};
    pendingPriorityRef.current.set(storage.id, { value: next, token });
    onSent?.(next);
    try {
      const ok = await save(storage, { user_priority: next });
      if (!ok && input.isConnected) {
        /* 只有這筆仍是最後排隊的一筆、且輸入框沒有焦點或內容仍是
           這筆送出的值時才還原成已存值：使用者已改出新草稿時，
           無條件還原會把還沒送出的草稿蓋掉 */
        const stillLatest = pendingPriorityRef.current.get(storage.id)?.token === token;
        const focused = document.activeElement === input;
        if (stillLatest && (!focused || input.value === String(next))) {
          input.value = String(latestStorage(storage.id)?.user_priority ?? current);
        }
      }
    } finally {
      if (pendingPriorityRef.current.get(storage.id)?.token === token) {
        pendingPriorityRef.current.delete(storage.id);
      }
    }
  }

  return (
    <>
      {/* 篩選同需求審核頁：分段切換（附數量）＋搜尋框同一列 */}
      <div className={styles.toolbar} data-guide="storage-filters">
        <SegmentedControl
          className={styles.filterControl}
          options={["all", "enabled", "disabled"].map((key) => ({
            value: key,
            label: key === "all" ? t("SettingsPage.storageFilterAll") : t(`SettingsPage.${key}`),
            badge: loading || loadError ? undefined : counts[key],
          }))}
          value={status}
          onChange={setStatus}
          ariaLabel={t("SettingsPage.storageFilterLabel")}
        />
        <div className={styles.search}>
          <MIcon name="search" size={16} />
          <input
            type="text"
            className={styles.searchInput}
            placeholder={t("SettingsPage.storageSearchPlaceholder")}
            aria-label={t("SettingsPage.storageSearchPlaceholder")}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>
      </div>

      <div className={styles.content}>
        {loading ? (
          <LoadingState text={t("SettingsPage.loadingStorage")} />
        ) : loadError ? (
          <ErrorState onRetry={retryLoad} />
        ) : visibleStorages.length === 0 ? (
          hasFilter ? (
            <EmptyState icon="search_off" title={t("SettingsPage.storageNoResult")}
              action={<button type="button" className={styles.btnSecondary} onClick={() => { setQuery(""); setStatus("all"); }}><MIcon name="filter_alt_off" size={16} />{t("EmptyState.clearFilters", { ns: "common" })}</button>} />
          ) : (
            <EmptyState icon="storage" title={t("SettingsPage.emptyNoStorageConfig")} />
          )
        ) : (
          <div className={styles.list}>
            {visibleStorages.map((storage) => (
              <div key={storage.id} className={styles.storageRow} data-guide="storage-row">
                <span className={styles.listAvatar} aria-hidden="true">
                  <MIcon name="storage" size={20} />
                </span>
                <div className={styles.rowMain}>
                  <span className={styles.rowName}>
                    {storage.storage}
                    {multiConnection && storage.connection_name && (
                      <span className={`${styles.badge} ${styles.badge_muted}`} title={storage.connection_name}>{storage.connection_name}</span>
                    )}
                    {storage.is_shared ? (
                      <span
                        className={`${styles.badge} ${styles.badge_info}`}
                        title={joinList(storage.node_names ?? [])}
                      >
                        {t("SettingsPage.sharedNodeCount", { count: storage.node_names?.length ?? 1 })}
                      </span>
                    ) : (
                      <span className={`${styles.badge} ${styles.badge_muted}`}>{storage.node_name}</span>
                    )}
                  </span>
                  <span className={styles.rowMeta}>
                    {storage.storage_type ?? "?"} · {Math.round(storage.used_gb)} / {Math.round(storage.total_gb)} GB ·
                    {" "}{[storage.can_vm && "VM", storage.can_lxc && "LXC", storage.can_iso && "ISO", storage.can_backup && "Backup"].filter(Boolean).join(" / ") || t("SettingsPage.noPurpose")}
                  </span>
                </div>
                <label className={styles.inlineField} data-guide="storage-speed-tier">
                  <span>{t("SettingsPage.speedTierTitle")}</span>
                  <select
                    value={storage.speed_tier}
                    onChange={(e) => save(storage, { speed_tier: e.target.value })}
                    className={styles.inlineSelect}
                  >
                    <option value="nvme">NVMe</option>
                    <option value="ssd">SSD</option>
                    <option value="hdd">HDD</option>
                    <option value="unknown">{t("SettingsPage.unknown")}</option>
                  </select>
                </label>
                <label className={styles.inlineField} data-guide="storage-priority">
                  <span>{t("SettingsPage.userPriorityTitle")}</span>
                  <PriorityInput
                    key={storage.id}
                    storage={storage}
                    onCommit={commitPriority}
                    hasPendingPriority={(id) => pendingPriorityRef.current.has(id)}
                  />
                </label>
                <label className={styles.checkRow} data-guide="storage-enabled">
                  <input
                    type="checkbox"
                    checked={storage.enabled}
                    onChange={(e) => save(storage, { enabled: e.target.checked })}
                  />
                  <span>{t("SettingsPage.enable")}</span>
                </label>
              </div>
            ))}
          </div>
        )}
      </div>
    </>
  );
}

/* ── Page ──────────────────────────────────────────── */
export default function StoragePage() {
  const { t } = useTranslation("system");
  return (
    <div className={styles.page}>
      <PageHeader title={t("SettingsPage.storageTitle")} />
      <StorageList />
    </div>
  );
}
