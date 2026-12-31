/**
 * AdvancedSettingsTab — 進階設定
 * 生命週期、防火牆、開機選項、登入憑證、共享轉移。
 * 對外發布（網址／對外 port／僅開放防火牆）走防火牆卡片的「新增規則」對話框裡的「連線」分頁，
 * 或拓撲頁；這裡不再有獨立的「對外服務」卡片。
 * 被分享的使用者只看得到生命週期：防火牆規則端點只給擁有者，被分享者看不到防火牆卡片；
 * 擁有者層級的卡片要 can_manage（班級成員自己的機器 can_manage 為真，照常顯示）。
 * 「轉成範本」不在這裡：老師／管理員從資源列表每列的「更多」選單操作。
 */

import styles from "./ResourceDetailPage.module.scss";
import LoadingState from "../../../../components/LoadingState/LoadingState";
import ErrorState from "../../../../components/ErrorState/ErrorState";
import NotFoundState from "../../../../components/ErrorState/NotFoundState";
import { isNotFound } from "../../../../services/api";
import { useLoadError, useRefreshResourceDetail, useResourceQuery } from "../../../../queries/resourceDetail";
import LifecycleCard from "./advanced/LifecycleCard";
import FirewallCard from "./advanced/FirewallCard";
import BootOptionsCard from "./advanced/BootOptionsCard";
import CredentialsCard from "./advanced/CredentialsCard";
import SharingCard from "./advanced/SharingCard";

export default function AdvancedSettingsTab({ vmid, backTo, onShowOverview }) {
  /* 與頁面、總覽共用同一份詳情快取；這裡不輪詢，卡片操作改了機器（撤回延期、建了對外連線）才重抓，
     新資料同時寫回機器清單。重抓失敗沿用上一筆，不把整個分頁換成錯誤畫面 */
  const resourceQuery = useResourceQuery(vmid, { refetchInterval: false });
  const refreshDetail = useRefreshResourceDetail();
  const reloadResource = () => refreshDetail(vmid);
  const resource = resourceQuery.data ?? null;
  /* 從沒載到就失敗才顯示錯誤；切回視窗等重抓期間維持錯誤畫面、不閃轉圈圈，按重試才回到載入中 */
  const { error, retry } = useLoadError(resourceQuery);

  if (error) {
    /* 資源不存在時重試沒有意義，顯示「找不到」；其餘錯誤保留重試 */
    if (isNotFound(error)) return <NotFoundState />;
    return <ErrorState onRetry={() => retry()} />;
  }
  if (!resource) return <LoadingState />;

  const canManage = resource.can_manage !== false;
  /* 防火牆寫入後端對快速練習機一律拒絕（require_firewall_management），
     can_manage 只代表一般管理權，擁有者照樣是 true：傳給防火牆卡片時另外
     扣掉，免得看得到「新增規則」（含對外發布）按鈕、按下去才收到 403。
     machine_kind 沒帶時維持 can_manage 的判斷，不把一般機器誤判成唯讀 */
  const firewallCanManage = canManage && resource.machine_kind !== "quick_practice";
  const isShared = resource.access_role === "shared";

  return (
    <div className={styles.tabStack}>
      <div data-guide="resource-setting-lifecycle"><LifecycleCard vmid={vmid} resource={resource} canManage={canManage} onChanged={reloadResource} /></div>

      {!isShared && (
        <div data-guide="resource-setting-firewall">
          <FirewallCard
            vmid={vmid}
            canManage={firewallCanManage}
            publicUrls={resource.public_urls ?? []}
            onChanged={reloadResource}
          />
        </div>
      )}

      {/* 容器沒有開機順序與 ISO 掛載可設定，整張卡片只剩說明，不顯示 */}
      {!isShared && resource.type !== "lxc" && <div data-guide="resource-setting-boot"><BootOptionsCard vmid={vmid} canManage={canManage} /></div>}

      {canManage && <div data-guide="resource-setting-credentials"><CredentialsCard vmid={vmid} onShowOverview={onShowOverview} /></div>}

      {canManage && resource.allocation_scope !== "teaching_class" && (
        <div data-guide="resource-setting-sharing"><SharingCard vmid={vmid} resource={resource} backTo={backTo} /></div>
      )}
    </div>
  );
}
