import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./GatewayPage.module.scss";
import MIcon from "../../../components/MIcon";
import LoadingState from "../../../components/LoadingState/LoadingState";
import EmptyState from "../../../components/EmptyState/EmptyState";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { useToast } from "../../../hooks/useToast";
import { GatewayService } from "../../../services/gateway";
import { useGatewayCacheUpdater, useGatewayInstallStatusQuery } from "../../../queries/gateway";
import { ReverseProxyService } from "../../../services/reverseProxy";
import { formatDateTime } from "../../../utils/formatDate";
import {
  firstIpv4,
  hasCoreServices,
  toInstallForm,
  toInstallPayload,
  validateInstallForm,
} from "./installForm";

const STATE_BADGES = {
  idle:        { tone: styles.badge_muted,   icon: "radio_button_unchecked" },
  running:     { tone: styles.badge_info,    icon: "autorenew", spin: true },
  succeeded:   { tone: styles.badge_success, icon: "check_circle" },
  failed:      { tone: styles.badge_danger,  icon: "error" },
  interrupted: { tone: styles.badge_warning, icon: "warning" },
};

const COMPONENTS = [
  ["nginx", "nginx"],
  ["wireguard", "WireGuard"],
  ["ufw", "UFW"],
];

function InterfaceSelect({ label, value, interfaces, onChange, disabled }) {
  const { t } = useTranslation("system");
  const names = interfaces.map((iface) => iface.name);
  return (
    <label className={styles.field}>
      <span>{label}</span>
      <select value={value} onChange={(e) => onChange(e.target.value)} disabled={disabled}>
        {/* 偵測不到網卡時保留目前的值，避免選單變成空的 */}
        {!names.includes(value) && <option value={value}>{value}</option>}
        {interfaces.map((iface) => (
          <option key={iface.name} value={iface.name}>
            {iface.name}（{iface.addresses.length ? iface.addresses.join(", ") : t("GatewayPage.installNoIpv4")}）
          </option>
        ))}
      </select>
    </label>
  );
}

/* ── 安裝服務 Tab ───────────────────────────────────── */
export default function GatewayInstallTab({ gatewayReady, onGoToConnection }) {
  const { t } = useTranslation("system");
  const toast = useToast();
  const confirm = useConfirm();
  const [form, setForm] = useState(null);
  const [starting, setStarting] = useState(false);
  const [syncing, setSyncing] = useState(false);
  /* 手動重新整理中（安裝中的背景輪詢不轉重新整理鈕） */
  const [refreshing, setRefreshing] = useState(false);
  /* 第一次看到「安裝完成」時沒有看到安裝過程，無法確認規則是否已同步 */
  const [syncUnconfirmed, setSyncUnconfirmed] = useState(false);
  /* 進分頁後是否已有一次成功抓取：還沒有成功時，畫面上的狀態可能是上一個 Gateway 主機的快取 */
  const [hadFreshSuccess, setHadFreshSuccess] = useState(false);
  const prevStateRef = useRef(null);
  const logRef = useRef(null);
  const gatewayCache = useGatewayCacheUpdater();

  /* 安裝狀態走 TanStack Query：安裝中每 3 秒經 SSH 讀一次日誌、其他狀態不輪詢（分頁隱藏時暫停）；
     輪詢時偶發的 SSH 失敗不蓋掉畫面（沿用上一次的狀態），只有還沒有狀態時才顯示錯誤。
     開始安裝時會先取消還在路上的重新整理，之前送出、晚回來的結果（還是上次的 succeeded）不會套用 */
  const statusQuery = useGatewayInstallStatusQuery({ enabled: gatewayReady });
  const status = statusQuery.data ?? null;
  const loading = refreshing || (status === null && (statusQuery.isPending || statusQuery.isFetching));
  const fetchErrorMessage = statusQuery.error?.message ?? t("Error.generic", { ns: "common" });
  const loadError = status === null && statusQuery.isError ? fetchErrorMessage : null;
  /* 進分頁後第一次抓取就失敗時，畫面上的狀態還可能是上一個主機的快取，要明確標示連不上，
     不能讓舊的「安裝完成」看起來像剛確認過的現況；已經成功抓過之後的輪詢失敗仍維持不打擾 */
  const staleFetchError = Boolean(status) && statusQuery.isError && !hadFreshSuccess && !statusQuery.isFetching;
  const statusUpdatedAt = statusQuery.dataUpdatedAt;

  useEffect(() => {
    if (statusQuery.isFetchedAfterMount && statusQuery.isSuccess && !hadFreshSuccess) {
      setHadFreshSuccess(true);
    }
  }, [statusQuery.isFetchedAfterMount, statusQuery.isSuccess, hadFreshSuccess]);

  const syncRules = useCallback(async () => {
    setSyncing(true);
    try {
      const res = await ReverseProxyService.syncRules();
      setSyncUnconfirmed(false);
      toast.success(res?.message ?? t("GatewayPage.toastInstallRulesSynced"));
    } catch (err) {
      setSyncUnconfirmed(true);
      toast.error(err?.message ?? t("GatewayPage.toastInstallRulesSyncFailed"));
    } finally {
      setSyncing(false);
    }
  }, [t, toast]);

  /* 每拿到一份新狀態（輪詢、重新整理或開始安裝的回應）：表單第一次用偵測到的預設值填好；
     只有親眼看到「安裝中 → 結束」才提示，重新整理頁面看到舊結果不會再跳。
     進分頁後第一次抓取還在路上、或第一次抓取就失敗時，畫面上的狀態可能是上一個 Gateway
     主機的快取，不用它填表單，也不當成看到安裝進度；第一次就看到「安裝完成」時，規則同步
     可能還沒執行，要提醒使用者手動同步 */
  useEffect(() => {
    if (!status) return;
    if ((statusQuery.isFetching && !statusQuery.isFetchedAfterMount) || (statusQuery.isError && !hadFreshSuccess)) return;
    setForm((current) => current ?? toInstallForm(status.defaults));
    const prev = prevStateRef.current;
    prevStateRef.current = status.state;
    if (prev !== "running") {
      if (prev === null && status.state === "succeeded") setSyncUnconfirmed(true);
      return;
    }
    if (status.state === "succeeded") {
      toast.success(t("GatewayPage.toastInstallSucceeded"));
      // 安裝完成後 Gateway 上的 http.conf／stream.conf 可能是新建的空檔或舊內容，要把 DB 規則寫回去
      syncRules();
    } else if (status.state === "failed" || status.state === "interrupted") {
      toast.error(t("GatewayPage.toastInstallFailed"));
    }
  }, [statusUpdatedAt, status, syncRules, t, toast]);

  async function refresh() {
    setRefreshing(true);
    try {
      const result = await statusQuery.refetch();
      /* 背景輪詢失敗不打擾；使用者主動按重新整理失敗時要提示，否則畫面仍是上一次的狀態 */
      if (result.isError && status) {
        toast.error(result.error?.message ?? t("GatewayPage.toastInstallRefreshFailed"));
      }
    } catch (err) {
      if (status) toast.error(err?.message ?? t("GatewayPage.toastInstallRefreshFailed"));
    } finally {
      setRefreshing(false);
    }
  }

  // 安裝中日誌持續長出來，捲到最底
  useEffect(() => {
    if (status?.state !== "running" || !logRef.current) return;
    logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [status]);

  function setField(name, value) {
    setForm((prev) => ({ ...prev, [name]: value }));
  }

  function handleVmInterfaceChange(name) {
    // SNAT 位址必須在 VM 內網介面上，換介面就帶入那張卡的第一個 IPv4
    const address = firstIpv4(status?.interfaces?.find((iface) => iface.name === name));
    setForm((prev) => ({ ...prev, vm_interface: name, snat_address: address ?? prev.snat_address }));
  }

  async function handleStart() {
    const reinstall = status?.state === "succeeded" || hasCoreServices(status);
    const ok = await confirm({
      title: reinstall ? t("GatewayPage.installConfirmReinstallTitle") : t("GatewayPage.installConfirmTitle"),
      message: t("GatewayPage.installConfirmMessage"),
      confirmText: t("GatewayPage.installConfirmButton"),
    });
    if (!ok) return;
    setStarting(true);
    try {
      const next = await GatewayService.startInstall(toInstallPayload(form));
      // 開始安裝前後送出、還沒回來的重新整理都作廢（setInstallStatus 先取消再寫入）；
      // 回來的狀態若已經不是 running（例如立刻失敗），一樣要提示
      prevStateRef.current = "running";
      await gatewayCache.setInstallStatus(next);
      toast.success(t("GatewayPage.toastInstallStarted"));
    } catch (err) {
      toast.error(err?.message ?? t("GatewayPage.toastInstallStartFailed"));
    } finally {
      setStarting(false);
    }
  }

  if (!gatewayReady) {
    return <EmptyState icon="install_desktop" title={t("GatewayPage.installNeedsSshKey")} action={<button type="button" className={styles.btnPrimary} onClick={onGoToConnection}><MIcon name="settings_ethernet" size={16} />{t("GatewayPage.goToConnection")}</button>} />;
  }

  if (loading && !status) {
    return <LoadingState text={t("GatewayPage.installLoading")} />;
  }

  if (!status) {
    return (
      <div className={styles.panelStack}>
        <div className={styles.card}>
          <div className={styles.cardHead}>
            <h2 className={styles.cardTitle}>{t("GatewayPage.installTitle")}</h2>
            <button type="button" className={styles.btnSecondary} onClick={() => refresh()}>
              <MIcon name="refresh" size={16} />
              {t("GatewayPage.installRetry")}
            </button>
          </div>
          <div className={styles.warningNote}>
            <MIcon name="warning" size={18} />
            <div className={styles.noteText}>
              <strong>{t("GatewayPage.installConnectErrorTitle")}</strong>
              <span>{loadError}</span>
            </div>
          </div>
        </div>
      </div>
    );
  }

  const running = status.state === "running";
  const badge = STATE_BADGES[status.state] ?? STATE_BADGES.idle;
  const formError = form ? validateInstallForm(form) : null;
  const installed = hasCoreServices(status);
  const canStart = status.root_access && !running && !starting && !formError && form;
  const fixedDetails = [
    [t("GatewayPage.wireGuardInterface"), status.wireguard_interface],
    [t("GatewayPage.wireGuardClientSubnet"), status.wireguard_client_subnet],
    [t("GatewayPage.wireGuardVmSubnet"), status.wireguard_vm_subnet],
    [t("GatewayPage.installOs"), status.os_name ?? "—"],
    [t("GatewayPage.installStartedAt"), formatDateTime(status.started_at)],
    [t("GatewayPage.installFinishedAt"), running ? "—" : formatDateTime(status.finished_at)],
  ];

  return (
    <div className={styles.panelStack}>
      <div className={styles.card}>
        <div className={styles.cardHead}>
          <div className={styles.statusRow}>
            <h2 className={styles.cardTitle}>{t("GatewayPage.installTitle")}</h2>
            <span className={`${styles.badge} ${badge.tone}`}>
              <MIcon name={badge.icon} size={13} spin={badge.spin} />
              {t(`GatewayPage.installState_${status.state}`)}
              {status.state === "failed" && status.exit_code !== null && ` (exit ${status.exit_code})`}
            </span>
          </div>
          <div className={styles.cardHeadActions}>
            <button type="button" className={styles.btnSecondary} onClick={() => refresh()} disabled={loading}>
              <MIcon name="refresh" size={16} spin={loading} />
              {t("GatewayPage.installRefresh")}
            </button>
            {status.state === "succeeded" && (
              <button type="button" className={styles.btnSecondary} onClick={syncRules} disabled={syncing}>
                <MIcon name="sync" size={16} spin={syncing} />
                {syncing ? t("GatewayPage.installSyncingRules") : t("GatewayPage.installSyncRules")}
              </button>
            )}
            <button type="button" className={styles.btnPrimary} onClick={handleStart} disabled={!canStart}>
              <MIcon name={running ? "autorenew" : "install_desktop"} size={16} spin={running || starting} />
              {running || starting
                ? t("GatewayPage.installRunning")
                : installed ? t("GatewayPage.installReinstall") : t("GatewayPage.installStart")}
            </button>
          </div>
        </div>

        <div className={styles.componentRow}>
          {COMPONENTS.map(([key, label]) => {
            const present = Boolean(status.components?.[key]);
            return (
              <span
                key={key}
                className={`${styles.badge} ${present ? styles.badge_success : styles.badge_muted}`}
                title={present ? t("GatewayPage.installComponentPresent") : t("GatewayPage.installComponentMissing")}
              >
                <MIcon name={present ? "check_circle" : "remove_circle_outline"} size={13} />
                {label}
              </span>
            );
          })}
        </div>

        {staleFetchError && (
          <div className={styles.warningNote}>
            <MIcon name="warning" size={18} />
            <div className={styles.noteText}>
              <strong>{t("GatewayPage.installConnectErrorTitle")}</strong>
              <span>{fetchErrorMessage}</span>
            </div>
          </div>
        )}

        {status.state === "succeeded" && syncUnconfirmed && (
          <div className={styles.warningNote}>
            <MIcon name="warning" size={18} />
            <div className={styles.noteText}>
              <span>{t("GatewayPage.installSyncReminder")}</span>
            </div>
          </div>
        )}

        {!status.root_access && (
          <div className={styles.warningNote}>
            <MIcon name="admin_panel_settings" size={18} />
            {t("GatewayPage.installRootRequired")}
          </div>
        )}

        <dl className={styles.detailGrid}>
          {fixedDetails.map(([label, value]) => (
            <div className={styles.detailItem} key={label}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
        </dl>
      </div>

      {form && (
        <div className={styles.card}>
          <div className={styles.cardHead}>
            <h2 className={styles.cardTitle}>{t("GatewayPage.installOptionsTitle")}</h2>
            <button
              type="button"
              className={styles.btnSecondary}
              onClick={() => setForm(toInstallForm(status.defaults))}
              disabled={running}
            >
              <MIcon name="input" size={16} />
              {t("GatewayPage.installUseDetected")}
            </button>
          </div>
          <div className={styles.installGrid}>
            <InterfaceSelect
              label={t("GatewayPage.installIngressInterface")}
              value={form.ingress_interface}
              interfaces={status.interfaces ?? []}
              onChange={(value) => setField("ingress_interface", value)}
              disabled={running}
            />
            <InterfaceSelect
              label={t("GatewayPage.installVmInterface")}
              value={form.vm_interface}
              interfaces={status.interfaces ?? []}
              onChange={handleVmInterfaceChange}
              disabled={running}
            />
            <label className={styles.field}>
              <span>{t("GatewayPage.installSnatAddress")}</span>
              <input
                value={form.snat_address}
                onChange={(e) => setField("snat_address", e.target.value)}
                placeholder="10.10.0.2"
                disabled={running}
              />
            </label>
            <label className={styles.field}>
              <span>{t("GatewayPage.installListenPort")}</span>
              <input
                type="number"
                min={1}
                max={65535}
                value={form.listen_port}
                readOnly
                disabled={running}
              />
            </label>
            <label className={styles.field}>
              <span>{t("GatewayPage.installForwardStart")}</span>
              <input
                type="number"
                min={1}
                max={65535}
                value={form.forward_port_start}
                onChange={(e) => setField("forward_port_start", e.target.value)}
                disabled={running}
              />
            </label>
            <label className={styles.field}>
              <span>{t("GatewayPage.installForwardEnd")}</span>
              <input
                type="number"
                min={1}
                max={65535}
                value={form.forward_port_end}
                onChange={(e) => setField("forward_port_end", e.target.value)}
                disabled={running}
              />
            </label>
            <label className={`${styles.field} ${styles.fieldWide}`}>
              <span>{t("GatewayPage.installMonitoringSources")}</span>
              <input
                value={form.monitoring_allow_from}
                onChange={(e) => setField("monitoring_allow_from", e.target.value)}
                placeholder="192.168.100.20, 10.0.0.0/24"
                disabled={running}
              />
            </label>
          </div>

          {formError && (
            <div className={styles.warningNote}>
              <MIcon name="error_outline" size={18} />
              {t(`GatewayPage.${formError}`)}
            </div>
          )}

          <div className={styles.securityNote}>
            <MIcon name="info" size={20} />
            <div>
              <strong>{t("GatewayPage.installImpactTitle")}</strong>
              <span>{t("GatewayPage.installImpactHint")}</span>
            </div>
          </div>
        </div>
      )}

      <div className={styles.card}>
        <div className={styles.cardHead}>
          <h2 className={styles.cardTitle}>{t("GatewayPage.installLogTitle")}</h2>
        </div>
        <pre ref={logRef} className={`${styles.logBlock} ${styles.installLog}`}>
          {status.log || t("GatewayPage.installNoLog")}
        </pre>
      </div>
    </div>
  );
}
