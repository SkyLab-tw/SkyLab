import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./settings.module.scss";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import Switch from "../../../components/Switch/Switch";
import LoadingState from "../../../components/LoadingState/LoadingState";
import EmptyState from "../../../components/EmptyState/EmptyState";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { useToast } from "../../../hooks/useToast";
import { useLoadFailureMessage, useQueryView } from "../../../hooks/useQueryLoadState";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { ProxmoxConfigService } from "../../../services/proxmoxConfig";
import { usePveConnectionsQuery, usePveNodesQuery, useProxmoxConfigCacheUpdater } from "../../../queries/proxmoxConfig";
import PageHeader from "../../../components/PageHeader/PageHeader";

const EMPTY = Object.freeze([]);

/**
 * PVE 管理（系統管理 → PVE 管理）：上半是 PVE 連線，每筆連線是一個獨立的 PVE 入口（單台或叢集），
 * 該叢集自己的資源設定（pool / ISO 與備份 storage / gateway / 預設節點）都在新增·編輯表單裡；
 * 機器磁碟放哪個 storage 在「儲存管理」設定、機器的網段在「IP 管理」設定，不在這裡；
 * 下半是各節點的啟用狀態、連線位址與放置優先度，清單由連線的「同步」動作更新。
 * 2026-09 從「系統設定」的分頁拆成獨立頁面（舊網址 /settings 會導向這裡）；
 * 2026-10 把原本獨立的「節點管理」頁併進來（/nodes 也導向這裡），同步完節點清單直接在下面刷新。
 */

/* api 層逾時會丟 { status: 408, timeout: true }；前端中止不等於後端沒做，
   同步或刪除逾時後仍可能已寫入或刪完，所以呼叫端要重抓列表。
   504 是 nginx 代理的 proxy_read_timeout（130 秒）先中止所回的，後端仍會跑完，
   後端 proxmox-config 的刪除與同步不會自己回 504 表示確定失敗，所以同樣當逾時；
   503 不算逾時，那是後端連不上 PVE 的確定結果，刪除時才提供強制刪除。 */
export function isPveOperationTimeout(err) {
  return err?.timeout === true || err?.status === 408 || err?.status === 504;
}

/* ── PVE 多連線管理 ─────────────────────────────────── */
const EMPTY_CONNECTION_FORM = {
  name: "",
  host: "",
  port: 8006,
  user: "root@pam",
  password: "",
  verify_ssl: false,
  ca_cert: "",
  api_timeout: 30,
  pool_name: "SkyLab",
  iso_storage: "local",
  backup_storage: "",
  task_check_interval: 2,
  gateway_ip: "",
  default_node: "",
  enabled: true,
  is_default: false,
};

/** 編輯既有連線時，把 API 回傳的連線資料轉成表單狀態 */
function connectionToForm(conn) {
  return {
    ...EMPTY_CONNECTION_FORM,
    name: conn.name,
    host: conn.host,
    port: conn.port,
    user: conn.user,
    verify_ssl: conn.verify_ssl,
    api_timeout: conn.api_timeout,
    pool_name: conn.pool_name ?? "",
    iso_storage: conn.iso_storage ?? "",
    backup_storage: conn.backup_storage ?? "",
    task_check_interval: conn.task_check_interval ?? 2,
    gateway_ip: conn.gateway_ip ?? "",
    default_node: conn.default_node ?? "",
    enabled: conn.enabled,
    is_default: conn.is_default,
  };
}

function ConnectionForm({ initial, isEdit, saving, closing = false, hasCaCert = false, onSubmit, onCancel }) {
  const { t } = useTranslation("system");
  const [form, setForm] = useState(initial);
  /* 編輯時明確點「移除 CA」才清掉已存的憑證；留空欄位仍是「不變更」 */
  const [removeCa, setRemoveCa] = useState(false);
  const set = (name, value) => setForm((prev) => ({ ...prev, [name]: value }));
  /* 只在這次把驗證從勾選改成不勾選時才會清除已存 CA；原本就沒勾選的連線，
     留著的 CA 只有按「移除 CA 憑證」才清，否則送出會誤清 */
  const verifySslTurnedOff = Boolean(initial.verify_ssl) && !form.verify_ssl;
  const caWillBeCleared = isEdit && hasCaCert && (verifySslTurnedOff || removeCa);
  /* 取消驗證、或清除已存 CA 時後端都會要求重新輸入密碼，先在密碼欄說明，
     不要等送出失敗才讓管理員知道 */
  const passwordMustBeReentered =
    isEdit && (verifySslTurnedOff || (removeCa && hasCaCert));

  function handleCaCertChange(value) {
    set("ca_cert", value);
    /* 貼上新的 CA 就取代移除：送出時用新貼的內容 */
    if (value.trim()) setRemoveCa(false);
  }

  function handleRemoveCa() {
    setRemoveCa(true);
    set("ca_cert", "");
  }

  function handleSubmit(e) {
    e.preventDefault();
    const payload = {
      name: form.name.trim(),
      host: form.host.trim(),
      port: Number(form.port) || 8006,
      user: form.user.trim(),
      verify_ssl: Boolean(form.verify_ssl),
      api_timeout: Number(form.api_timeout) || 30,
      pool_name: form.pool_name.trim() || "SkyLab",
      iso_storage: form.iso_storage.trim() || "local",
      /* 選填：留空＝這個叢集不開放機器備份（後端把 null／空字串都存成未設定） */
      backup_storage: form.backup_storage.trim() || null,
      task_check_interval: Number(form.task_check_interval) || 2,
      gateway_ip: form.gateway_ip.trim() || null,
      default_node: form.default_node.trim() || null,
      enabled: Boolean(form.enabled),
      is_default: Boolean(form.is_default),
    };
    if (isEdit) {
      payload.password = form.password ? form.password : null;
      if (verifySslTurnedOff || removeCa) {
        /* 取消驗證或明確移除時送空字串：後端只有空字串才會清除已存 CA，
           null 是「不變更」；欄位被收起時裡面的內容也絕不能送出 */
        payload.ca_cert = "";
      } else if (form.ca_cert?.trim()) {
        payload.ca_cert = form.ca_cert.trim();
      } else {
        payload.ca_cert = null;
      }
    } else {
      payload.password = form.password;
      /* 沒勾選驗證時不送使用者看不到的 CA 輸入 */
      if (form.verify_ssl && form.ca_cert?.trim()) payload.ca_cert = form.ca_cert.trim();
    }
    onSubmit(payload);
  }

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；儲存中 Esc／點遮罩／× 都不關 */
  return (
    <Modal
      as="form"
      onSubmit={handleSubmit}
      closing={closing}
      onClose={onCancel}
      busy={saving}
      closeButton
      size="md"
      closeProps={{ "data-guide": "pve-connection-form-close" }}
      title={isEdit ? t("SettingsPage.editConnection") : t("SettingsPage.addConnection")}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} onClick={onCancel} disabled={saving}>{t("SettingsPage.cancel")}</button>
          <button type="submit" className={styles.btnPrimary} disabled={saving}>
            {saving ? t("SettingsPage.saving") : t("SettingsPage.saveConnection")}
          </button>
        </>
      }
    >
      <h3 className={styles.sectionTitle}>{t("SettingsPage.connectionSettingsTitle")}</h3>
      <div className={styles.modalFormGrid}>
        <label className={styles.field}>
          <span>{t("SettingsPage.connectionName")}</span>
          <input value={form.name} onChange={(e) => set("name", e.target.value)} placeholder={t("SettingsPage.connectionNamePlaceholder")} required />
        </label>
        <label className={styles.field}>
          <span>{t("SettingsPage.connectionHost")}</span>
          <input value={form.host} onChange={(e) => set("host", e.target.value)} placeholder={t("SettingsPage.hostPlaceholder")} required />
        </label>
        <label className={styles.field}>
          <span>{t("SettingsPage.port")}</span>
          <input type="number" min={1} max={65535} value={form.port} onChange={(e) => set("port", e.target.value)} />
        </label>
        <label className={styles.field}>
          <span>{t("SettingsPage.apiUser")}</span>
          <input value={form.user} onChange={(e) => set("user", e.target.value)} placeholder="root@pam" required />
        </label>
        <label className={styles.field}>
          <span>
            {t("SettingsPage.password")}
            {isEdit
              ? passwordMustBeReentered
                ? t("SettingsPage.passwordReentryRequired")
                : t("SettingsPage.leaveBlankUnchanged")
              : " *"}
          </span>
          <input
            type="password"
            value={form.password}
            onChange={(e) => set("password", e.target.value)}
            placeholder={isEdit ? t("SettingsPage.passwordSetPlaceholder") : t("SettingsPage.pvePasswordPlaceholder")}
            required={!isEdit}
          />
        </label>
        <label className={styles.field}>
          <span>{t("SettingsPage.apiTimeoutSeconds")}</span>
          <input type="number" min={1} max={300} value={form.api_timeout} onChange={(e) => set("api_timeout", e.target.value)} />
        </label>
      </div>
      <label className={styles.checkRow}>
        <input type="checkbox" checked={Boolean(form.verify_ssl)} onChange={(e) => set("verify_ssl", e.target.checked)} />
        <span>{t("SettingsPage.verifySslCert")}</span>
      </label>
      {isEdit && hasCaCert && (
        <div className={styles.checkRow}>
          <span>{t("SettingsPage.caCertConfigured")}</span>
          {caWillBeCleared ? (
            <span>{t("SettingsPage.caCertWillBeRemoved")}</span>
          ) : (
            <button type="button" className={styles.btnSecondary} onClick={handleRemoveCa} disabled={saving}>
              {t("SettingsPage.removeCaCert")}
            </button>
          )}
        </div>
      )}
      {form.verify_ssl && (
        <label className={styles.field}>
          <span>{t("SettingsPage.caCertPem")}{isEdit ? t("SettingsPage.leaveBlankUnchanged") : ""}</span>
          <textarea
            rows={5}
            value={form.ca_cert}
            onChange={(e) => handleCaCertChange(e.target.value)}
            placeholder="-----BEGIN CERTIFICATE-----"
            spellCheck={false}
          />
        </label>
      )}

      <h3 className={styles.sectionTitle}>{t("SettingsPage.clusterResourceSettingsTitle")}</h3>
      <p className={styles.cardDesc}>
        {t("SettingsPage.clusterResourceSettingsDesc")}
      </p>
      <div className={styles.modalFormGrid} data-guide="pve-connection-resources">
        <label className={styles.field}>
          <span>{t("SettingsPage.poolName")}</span>
          <input value={form.pool_name} onChange={(e) => set("pool_name", e.target.value)} placeholder="SkyLab" />
        </label>
        <label className={styles.field}>
          <span>{t("SettingsPage.isoStorage")}</span>
          <input value={form.iso_storage} onChange={(e) => set("iso_storage", e.target.value)} placeholder="local" />
        </label>
        <label className={styles.field}>
          <span>{t("SettingsPage.backupStorage")}</span>
          <input value={form.backup_storage} onChange={(e) => set("backup_storage", e.target.value)} placeholder={t("SettingsPage.optional")} />
          <em className={styles.fieldHint}>{t("SettingsPage.backupStorageHint")}</em>
        </label>
        <label className={styles.field}>
          <span>{t("SettingsPage.taskCheckInterval")}</span>
          <input
            type="number"
            min={1}
            max={60}
            value={form.task_check_interval}
            onChange={(e) => set("task_check_interval", e.target.value)}
          />
        </label>
        <label className={styles.field}>
          <span>{t("SettingsPage.gatewayIp")}</span>
          <input value={form.gateway_ip} onChange={(e) => set("gateway_ip", e.target.value)} placeholder={t("SettingsPage.optional")} />
          <em className={styles.fieldHint}>{t("SettingsPage.gatewayIpHint")}</em>
        </label>
        <label className={styles.field}>
          <span>{t("SettingsPage.defaultNode")}</span>
          <input value={form.default_node} onChange={(e) => set("default_node", e.target.value)} placeholder={t("SettingsPage.defaultNodePlaceholder")} />
        </label>
      </div>

      <div className={styles.toggleGrid}>
        <label className={styles.checkRow}>
          <input type="checkbox" checked={Boolean(form.enabled)} onChange={(e) => set("enabled", e.target.checked)} />
          <span>{t("SettingsPage.enableThisConnection")}</span>
        </label>
        <label className={styles.checkRow}>
          <input type="checkbox" checked={Boolean(form.is_default)} onChange={(e) => set("is_default", e.target.checked)} />
          <span>{t("SettingsPage.setAsDefaultConnection")}</span>
        </label>
      </div>
    </Modal>
  );
}

function ConnectionsSection({ connections, loading, onRefresh }) {
  const { t } = useTranslation("system");
  const toast = useToast();
  const confirm = useConfirm();
  const [editing, setEditing] = useState(null); // null | "new" | connection 物件
  const editPresence = useDialogPresence(editing);
  const [saving, setSaving] = useState(false);
  /* 以連線 id 為鍵的 { [id]: action }：各列動作互不干擾，完成時只清自己那一筆 */
  const [busy, setBusy] = useState({});

  function startRowBusy(id, action) {
    setBusy((prev) => ({ ...prev, [id]: action }));
  }

  function finishRowBusy(id) {
    setBusy((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  }

  async function handleSubmit(payload) {
    const target = editing;
    setSaving(true);
    try {
      if (target === "new") {
        await ProxmoxConfigService.createConnection(payload);
        toast.success(t("SettingsPage.toastConnectionAdded"));
      } else {
        await ProxmoxConfigService.updateConnection(target.id, payload);
        toast.success(t("SettingsPage.toastConnectionUpdated"));
      }
      /* 只關送出的那一筆；儲存期間若已換成別的表單，不要把它連同輸入一起關掉 */
      setEditing((prev) => (prev === target ? null : prev));
      onRefresh();
    } catch (err) {
      toast.error(err?.message ?? t("SettingsPage.toastSaveConnectionFailed"));
    } finally {
      setSaving(false);
    }
  }

  async function handleDelete(conn) {
    const ok = await confirm({
      title: t("SettingsPage.deleteConnectionTitle"),
      message: t("SettingsPage.deleteConnectionMessage", { name: conn.name }),
      confirmText: t("SettingsPage.delete"),
      danger: true,
    });
    if (!ok) return;
    startRowBusy(conn.id, "delete");
    try {
      await ProxmoxConfigService.deleteConnection(conn.id, { api_timeout: conn.api_timeout });
      toast.success(t("SettingsPage.toastConnectionDeleted"));
      onRefresh();
    } catch (err) {
      // 503＝後端連不上該 PVE、無從確認底下是否還有機器：才提供二次確認的強制刪除。
      // 400（確認到仍有機器）不走這條，照舊顯示錯誤。
      if (err?.status === 503) {
        await confirmForceDelete(conn, err);
      } else if (isPveOperationTimeout(err)) {
        /* 逾時不等於後端沒刪：可能已刪完或仍在刪除，重抓列表並提示稍後再確認 */
        onRefresh();
        toast.error(t("SettingsPage.toastDeleteConnectionTimeout"));
      } else {
        toast.error(err?.message ?? t("SettingsPage.toastDeleteConnectionFailed"));
      }
    } finally {
      finishRowBusy(conn.id);
    }
  }

  async function confirmForceDelete(conn, cause) {
    const forceOk = await confirm({
      title: t("SettingsPage.forceDeleteConnectionTitle"),
      message: t("SettingsPage.forceDeleteConnectionMessage", {
        name: conn.name,
        reason: cause.message,
      }),
      confirmText: t("SettingsPage.forceDeleteConnectionConfirm"),
      danger: true,
    });
    if (!forceOk) return;
    try {
      await ProxmoxConfigService.deleteConnection(conn.id, { force: true, api_timeout: conn.api_timeout });
      toast.success(t("SettingsPage.toastConnectionDeleted"));
      onRefresh();
    } catch (err) {
      if (isPveOperationTimeout(err)) {
        onRefresh();
        toast.error(t("SettingsPage.toastDeleteConnectionTimeout"));
      } else {
        toast.error(err?.message ?? t("SettingsPage.toastDeleteConnectionFailed"));
      }
    }
  }

  async function handleTest(conn) {
    startRowBusy(conn.id, "test");
    try {
      const res = await ProxmoxConfigService.testConnectionById(conn.id, { api_timeout: conn.api_timeout });
      if (res.success) toast.success(res.message || t("SettingsPage.toastConnectSuccess"));
      else toast.error(res.message || t("SettingsPage.toastConnectFailed"));
    } catch (err) {
      toast.error(err?.message ?? t("SettingsPage.toastConnectTestFailed"));
    } finally {
      finishRowBusy(conn.id);
    }
  }

  async function handleSync(conn) {
    startRowBusy(conn.id, "sync");
    try {
      const res = await ProxmoxConfigService.syncConnection(conn.id, {
        api_timeout: conn.api_timeout,
        node_count: conn.node_count,
      });
      if (res.success) {
        if (res.warnings?.length) {
          /* 主同步成功但有節點讀不到 Storage：用警告提示哪些節點還沒同步到，
             不要只顯示「同步完成」讓管理員誤以為全部節點都有 Storage 紀錄 */
          toast.warning(t("SettingsPage.toastSyncPartial", {
            nodes: res.nodes?.length ?? 0,
            storage: res.storage_count ?? 0,
            warnings: res.warnings.join("\n"),
          }));
        } else {
          toast.success(t("SettingsPage.toastSyncComplete", { nodes: res.nodes?.length ?? 0, storage: res.storage_count ?? 0 }));
        }
        onRefresh();
      } else {
        toast.error(res.error || t("SettingsPage.toastSyncFailed"));
      }
    } catch (err) {
      if (isPveOperationTimeout(err)) {
        /* 前端逾時不等於後端沒同步：後端可能稍後寫入節點與 Storage，
           重抓列表才不會讓畫面停在同步前的舊資料 */
        onRefresh();
        toast.error(t("SettingsPage.toastSyncTimeout"));
      } else {
        toast.error(err?.message ?? t("SettingsPage.toastSyncFailed"));
      }
    } finally {
      finishRowBusy(conn.id);
    }
  }

  /* 頁首在這層渲染：「新增連線」要開的對話框狀態在這裡 */
  return (
    <>
      <PageHeader title={t("SettingsPage.pveConnectionsTitle")}>
        {/* 有連線才在頁首放「新增連線」；沒有時下方空狀態那顆就是唯一入口，載入中也先不放 */}
        {!loading && connections.length > 0 && (
          <button type="button" className={styles.btnPrimary} onClick={() => setEditing("new")} data-guide="pve-add-connection">
            <MIcon name="add" size={16} />
            {t("SettingsPage.addConnection")}
          </button>
        )}
      </PageHeader>

      <section className={styles.pageSection} aria-labelledby="pve-connections-title">
        <h2 id="pve-connections-title" className={styles.sectionHeading}>{t("SettingsPage.connectionsSectionTitle")}</h2>
        {loading ? (
          <LoadingState text={t("SettingsPage.loadingConnections")} />
        ) : connections.length === 0 ? (
          <EmptyState icon="device_hub" title={t("SettingsPage.noConnectionsYet")}
            action={<button type="button" className={styles.btnPrimary} onClick={() => setEditing("new")} data-guide="pve-add-connection"><MIcon name="add" size={16} />{t("SettingsPage.addConnection")}</button>} />
        ) : (
          /* 清單形式同使用者管理：每列一張玻璃列卡，寬螢幕攤成一行（狀態、節點數各一欄） */
          <div className={styles.list}>
            {connections.map((conn) => {
              const rowBusy = busy[conn.id] ?? null;
              return (
                <div key={conn.id} className={styles.listRow} data-guide="pve-connection-row">
                  <span className={styles.listAvatar} aria-hidden="true">
                    <MIcon name="device_hub" size={20} />
                  </span>
                  <div className={styles.rowMain}>
                    <span className={styles.rowName}>
                      {conn.name}
                      {conn.is_default && <span className={`${styles.badge} ${styles.badge_info}`}>{t("SettingsPage.default")}</span>}
                    </span>
                    <span className={styles.rowMeta}>{conn.host}:{conn.port} · {conn.user}</span>
                  </div>
                  <div className={styles.listTags}>
                    <span className={`${styles.badge} ${styles.listStatus} ${conn.enabled ? styles.badge_success : styles.badge_muted}`}>
                      {conn.enabled ? t("SettingsPage.enabled") : t("SettingsPage.disabled")}
                    </span>
                    <span className={`${styles.listExtra} ${styles.listCount}`}>{t("SettingsPage.nodeCount", { count: conn.node_count })}</span>
                  </div>
                  {/* 常用的測試／同步留文字鈕；編輯／刪除改圖示鈕（同網域管理 DNS 紀錄列），刪除用危險色 */}
                  <div className={styles.rowActions} data-guide="pve-connection-actions">
                    <button type="button" className={styles.btnSecondary} disabled={Boolean(rowBusy)} onClick={() => handleTest(conn)}>
                      <MIcon name="wifi_tethering" size={16} />
                      {rowBusy === "test" ? t("SettingsPage.testing") : t("SettingsPage.test")}
                    </button>
                    <button type="button" className={styles.btnSecondary} disabled={Boolean(rowBusy)} onClick={() => handleSync(conn)}>
                      <MIcon name="sync" size={16} spin={rowBusy === "sync"} />
                      {rowBusy === "sync" ? t("SettingsPage.syncing") : t("SettingsPage.sync")}
                    </button>
                    <button
                      type="button"
                      className={styles.iconBtn}
                      disabled={Boolean(rowBusy)}
                      onClick={() => setEditing(conn)}
                      aria-label={`${t("SettingsPage.edit")} ${conn.name}`}
                      title={t("SettingsPage.edit")}
                    >
                      <MIcon name="edit" size={16} />
                    </button>
                    <button
                      type="button"
                      className={styles.iconBtnDanger}
                      disabled={Boolean(rowBusy)}
                      onClick={() => handleDelete(conn)}
                      aria-label={`${t("SettingsPage.delete")} ${conn.name}`}
                      title={t("SettingsPage.delete")}
                    >
                      <MIcon name="delete" size={16} />
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {editPresence.open && (
        <ConnectionForm
          key={editPresence.item === "new" ? "new" : editPresence.item.id}
          isEdit={editPresence.item !== "new"}
          saving={saving}
          closing={editPresence.closing}
          hasCaCert={editPresence.item !== "new" && Boolean(editPresence.item.has_ca_cert)}
          initial={
            editPresence.item === "new" ? EMPTY_CONNECTION_FORM : connectionToForm(editPresence.item)
          }
          onSubmit={handleSubmit}
          onCancel={() => setEditing(null)}
        />
      )}
    </>
  );
}

/**
 * 節點優先度：後端只收 1–10 的整數。空白或超出範圍回 null，讓呼叫端擋下並提示，
 * 不替使用者換成別的數字。
 */
export function parseNodePriority(value) {
  const text = String(value ?? "").trim();
  if (!/^\d+$/.test(text)) return null;
  const priority = Number(text);
  return priority >= 1 && priority <= 10 ? priority : null;
}

/* ── 節點：編輯 Modal（改用彈窗，列本身不再變形，#22） ── */
function NodeEditDialog({ node, saving, closing = false, onClose, onSave }) {
  const { t } = useTranslation("system");
  /* 位址與連接埠由同步從 PVE 寫入（後端也只接受同步寫入的值），這裡只讀；
     編輯視窗唯一可改的是優先度，送出時只送 priority（後端部分更新） */
  const [priority, setPriority] = useState(node.priority);

  function submit(e) {
    e.preventDefault();
    onSave(node, { priority });
  }

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；儲存中 Esc／點遮罩／× 都不關 */
  return (
    <Modal
      as="form"
      onSubmit={submit}
      closing={closing}
      onClose={onClose}
      busy={saving}
      closeButton
      size="sm"
      title={t("SettingsPage.editNodeTitle", { name: node.name })}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} onClick={onClose} disabled={saving}>
            {t("SettingsPage.cancel")}
          </button>
          <button type="submit" className={styles.btnPrimary} disabled={saving}>
            {saving ? t("SettingsPage.saving") : t("SettingsPage.save")}
          </button>
        </>
      }
    >
      <label className={styles.field}>
        <span>{t("SettingsPage.nodeHost")}</span>
        <input value={node.host} readOnly />
        <em className={styles.fieldHint}>{t("SettingsPage.nodeHostHint")}</em>
      </label>
      <label className={styles.field}>
        <span>{t("SettingsPage.port")}</span>
        <input type="number" min={1} max={65535} value={node.port} readOnly />
      </label>
      <label className={styles.field}>
        <span>{t("SettingsPage.nodePriorityLabel")}</span>
        <input
          type="number"
          min={1}
          max={10}
          step={1}
          required
          value={priority}
          onChange={(e) => setPriority(e.target.value)}
        />
        <em className={styles.fieldHint}>{t("SettingsPage.nodePriorityHint")}</em>
      </label>
    </Modal>
  );
}

/* ── 節點清單：資料由頁面持有，連線「同步」後才能一起刷新 ── */
function NodesSection({ nodes, loading, onNodeUpdated }) {
  const { t } = useTranslation("system");
  const toast = useToast();
  const confirm = useConfirm();
  const [editTarget, setEditTarget] = useState(null); // node 物件
  const editPresence = useDialogPresence(editTarget);
  const [saving, setSaving] = useState(false);

  /* 只送要改的欄位：後端部分更新，沒帶的欄位維持現值。開窗／開關當下的
     快照可能已經過時（別位管理員剛停用、或前一個請求還沒回來），整份送回
     會把對方的變更蓋掉，所以不用重抓補齊整份再送 */
  async function saveEdit(node, form) {
    const priority = parseNodePriority(form.priority);
    if (priority === null) {
      toast.error(t("SettingsPage.nodePriorityInvalid"));
      return;
    }
    setSaving(true);
    try {
      const updated = await ProxmoxConfigService.updateNode(node.id, { priority });
      onNodeUpdated(updated);
      toast.success(t("SettingsPage.toastNodeUpdated"));
      setEditTarget(null);
    } catch (err) {
      toast.error(err?.message ?? t("SettingsPage.toastUpdateNodeFailed"));
    } finally {
      setSaving(false);
    }
  }

  async function toggleEnabled(node, enabled) {
    setSaving(true);
    try {
      const updated = await ProxmoxConfigService.updateNode(node.id, { enabled });
      onNodeUpdated(updated);
      toast.success(
        enabled ? t("SettingsPage.toastNodeEnabled", { name: node.name }) : t("SettingsPage.toastNodeDisabled", { name: node.name })
      );
    } catch (err) {
      toast.error(err?.message ?? t("SettingsPage.toastUpdateNodeFailed"));
    } finally {
      setSaving(false);
    }
  }

  /* 節點重灌後 host key 會變，TOFU 釘選的舊 key 會讓 pct exec 一直失敗；
     確認變更為預期後清除，下次連線重新記錄 */
  async function handleResetHostKey(node) {
    const ok = await confirm({
      title: t("SettingsPage.resetNodeHostKeyTitle"),
      message: t("SettingsPage.resetNodeHostKeyMessage", { name: node.name, host: node.host }),
      confirmText: t("SettingsPage.resetNodeHostKeyConfirm"),
      danger: true,
    });
    if (!ok) return;
    setSaving(true);
    try {
      await ProxmoxConfigService.resetNodeHostKey(node.id);
      toast.success(t("SettingsPage.toastNodeHostKeyReset", { name: node.name }));
    } catch (err) {
      toast.error(err?.message ?? t("SettingsPage.toastResetNodeHostKeyFailed"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className={styles.pageSection} aria-labelledby="pve-nodes-title" data-guide="pve-nodes">
      <h2 id="pve-nodes-title" className={styles.sectionHeading}>{t("SettingsPage.nodesTitle")}</h2>
      {loading ? (
        <LoadingState text={t("SettingsPage.loadingNodes")} />
      ) : nodes.length === 0 ? (
        <EmptyState icon="dns" title={t("SettingsPage.emptyNoNodeData")} />
      ) : (
        <div className={styles.list}>
          {nodes.map((node) => (
            /* 清單列同連線：頭像｜名稱｜在線狀態｜啟用｜編輯 */
            <div key={node.id ?? node.name} className={`${styles.listRow} ${styles.listRowCompact}`}>
              <span className={styles.listAvatar} aria-hidden="true">
                <MIcon name="dns" size={20} />
              </span>
              <div className={styles.rowMain}>
                <span className={styles.rowName}>
                  {node.name}
                  {node.is_primary && <span className={`${styles.badge} ${styles.badge_info}`}>{t("SettingsPage.primaryNode")}</span>}
                  {node.enabled === false && (
                    <span className={`${styles.badge} ${styles.badge_danger}`}>{t("SettingsPage.disabled")}</span>
                  )}
                </span>
                <span className={styles.rowMeta}>
                  {node.host}:{node.port} · {t("SettingsPage.nodePriorityMeta", { priority: node.priority })}
                  {node.enabled === false && ` · ${t("SettingsPage.notAcceptingNewVms")}`}
                </span>
              </div>
              <div className={styles.listTags}>
                <span className={`${styles.badge} ${styles.listStatus} ${node.is_online ? styles.badge_success : styles.badge_danger}`}>
                  {node.is_online ? t("SettingsPage.online") : t("SettingsPage.offline")}
                </span>
                {/* 切換立刻送出：用開關，不用要按儲存的勾選框 */}
                <Switch
                  className={styles.listExtra}
                  checked={node.enabled !== false}
                  onChange={(next) => toggleEnabled(node, next)}
                  disabled={saving || node.id == null}
                  ariaLabel={t("SettingsPage.enable")}
                  title={t("SettingsPage.disableNodeHint")}
                />
              </div>
              <div className={styles.rowActions}>
                <button
                  type="button"
                  className={styles.iconBtn}
                  onClick={() => handleResetHostKey(node)}
                  disabled={saving || node.id == null}
                  aria-label={`${t("SettingsPage.resetNodeHostKey")} ${node.name}`}
                  title={t("SettingsPage.resetNodeHostKey")}
                >
                  <MIcon name="key" size={16} />
                </button>
                <button
                  type="button"
                  className={styles.iconBtn}
                  onClick={() => setEditTarget(node)}
                  disabled={saving || node.id == null}
                  aria-label={`${t("SettingsPage.edit")} ${node.name}`}
                  title={t("SettingsPage.edit")}
                >
                  <MIcon name="edit" size={16} />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}

      {editPresence.open && (
        <NodeEditDialog
          key={editPresence.item.id}
          node={editPresence.item}
          saving={saving}
          closing={editPresence.closing}
          onClose={() => setEditTarget(null)}
          onSave={saveEdit}
        />
      )}
    </section>
  );
}

/* ── Page ──────────────────────────────────────────── */
export default function PveConnectionsPage() {
  const { t } = useTranslation("system");
  const toast = useToast();
  /* 連線與節點清單走 TanStack Query；原本只在進頁與操作後重抓，不背景輪詢。
     重抓期間保留舊清單，不再整段換回轉圈畫面 */
  const connectionsQuery = usePveConnectionsQuery({ refetchInterval: false });
  const nodesQuery = usePveNodesQuery({ refetchInterval: false });
  const proxmoxCache = useProxmoxConfigCacheUpdater();
  const connections = connectionsQuery.data ?? EMPTY;
  const nodes = nodesQuery.data ?? EMPTY;
  /* 首載失敗後切回視窗重抓時不閃回轉圈、同一串失敗只提示一次（沒資料時 v5 每次重抓（切回視窗）都把 status 改回 pending、清掉 error） */
  const loadingConnections = useQueryView(connectionsQuery).loading;
  const loadingNodes = useQueryView(nodesQuery).loading;

  /* 載入失敗照舊只提示（畫面留在空清單） */
  const connectionsFailedMessage = useLoadFailureMessage(connectionsQuery, t("SettingsPage.toastLoadConnectionsFailed"));
  useEffect(() => {
    if (connectionsFailedMessage) toast.error(connectionsFailedMessage);
  }, [connectionsFailedMessage, toast]);
  const nodesFailedMessage = useLoadFailureMessage(nodesQuery, t("SettingsPage.toastLoadNodesFailed"));
  useEffect(() => {
    if (nodesFailedMessage) toast.error(nodesFailedMessage);
  }, [nodesFailedMessage, toast]);

  /* 新增／刪除／同步連線都會動到節點清單（與 Storage），一起重抓 */
  const refreshAll = () => proxmoxCache.invalidateConnections();

  return (
    <div className={styles.page}>
      <ConnectionsSection connections={connections} loading={loadingConnections} onRefresh={refreshAll} />
      <NodesSection
        nodes={nodes}
        loading={loadingNodes}
        onNodeUpdated={(updated) => proxmoxCache.updateNode(updated)}
      />
    </div>
  );
}
