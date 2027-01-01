/**
 * RulesPanel
 * 拓撲頁點選 VM 後滑入的防火牆工作面板：
 * 顯示防火牆選項與規則清單，自訂規則可就地停用／刪除，
 * 「新增規則」開共用的 ConnectionDialog（鎖定這台 VM）。
 * SkyLab: 受管規則上鎖，只能由連線／拓撲管理（與資源詳情的 FirewallCard 同規則）。
 * node 除了 vmid、name，還要帶 machine_kind 與 teaching_class_name：沒有管理權時靠它們說明原因。
 */

import { useState } from "react";
import { Link } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { deleteVmRule, updateVmRule } from "../../services/firewall";
import {
  isSameRuleAt,
  useFirewallCacheUpdater,
  useVmFirewallOptionsQuery,
  useVmFirewallRulesQuery,
} from "../../queries/firewall";
import styles from "./RulesPanel.module.scss";
import MIcon from "../MIcon";
import Switch from "../Switch/Switch";
import LoadingState from "../LoadingState/LoadingState";
import ConnectionDialog from "../ConnectionDialog/ConnectionDialog";
import { readOnlyNodeReason } from "../ConnectionDialog/topologyNodes";
import useDialogPresence from "../../hooks/useDialogPresence";
import { useToast } from "../../hooks/useToast";
import { useQueryView } from "../../hooks/useQueryLoadState";
import { useConfirm } from "../ConfirmDialog/ConfirmProvider";
import { useAuth } from "../../contexts/AuthContext";
import { isAdminUser } from "../../utils/roles";

const EMPTY = Object.freeze([]);

/* 唯讀的原因與拓撲圖拉線被擋時同一套判斷（readOnlyNodeReason），這裡只對應到面板自己的說法 */
const READ_ONLY_HINT_KEYS = {
  class: "RulesPanel.readOnlyHint",
  quick_practice: "RulesPanel.readOnlyHintQuickPractice",
  no_permission: "RulesPanel.readOnlyHintNoPermission",
};

function Badge({ label, variant }) {
  return <span className={`${styles.badge} ${styles[`badge_${variant}`]}`}>{label}</span>;
}

export default function RulesPanel({ node, onClose, onChanged, closing = false, canManage = true }) {
  const { t } = useTranslation("components");
  const toast = useToast();
  const confirm = useConfirm();
  const { user } = useAuth();
  const isAdmin = isAdminUser(user);
  const [busy,    setBusy]    = useState(false);
  const [showAdd, setShowAdd] = useState(false);
  const addPresence = useDialogPresence(showAdd);
  /* 規則與選項走 TanStack Query，以 vmid 為 key。面板在切換 VM 時不會重掛；前一台 VM 較慢回來的回應
     只會進那台的 key，不會蓋掉目前這台（否則清單顯示 A 的規則、刪除／停用卻打到 B 的同一個 pos）。
     刻意不沿用上一台的資料當佔位：換機器時先顯示載入中。不輪詢，寫入後才重抓。 */
  const vmid = node?.vmid ?? null;
  const rulesQuery = useVmFirewallRulesQuery(vmid);
  const optionsQuery = useVmFirewallOptionsQuery(vmid);
  const firewallCache = useFirewallCacheUpdater();
  const rules = rulesQuery.data ?? EMPTY;
  const options = optionsQuery.data ?? null;
  /* 兩份都到齊才顯示；首載失敗顯示錯誤，寫入後的背景重抓失敗保留畫面上的資料。
     沒有資料時 TanStack Query v5 每次重抓都把 status 改回 pending、清掉 error：
     直接看 isError／isPending 的話，錯誤會在重抓時閃回載入中，所以兩份都走 useQueryView */
  const rulesView = useQueryView(rulesQuery);
  const optionsView = useQueryView(optionsQuery);
  const loading = rulesView.loading || optionsView.loading;
  const loadError = rulesView.error ?? optionsView.error;
  const error = loadError ? (loadError?.message ?? t("Error.generic", { ns: "common" })) : "";
  /* 重試兩份一起重抓：只重抓失敗的那份，另一份還是舊的錯誤狀態 */
  const retryLoad = () => {
    rulesView.retry();
    optionsView.retry();
  };

  /* 寫入後重抓這台的規則、選項（與資源詳情的迷你拓撲）；重抓失敗不打斷操作 */
  const reload = () => firewallCache.invalidateVm(node.vmid);
  /* 停用／刪除是用規則的位置（pos）指定的：清單重抓中（例如打開時先顯示快取、連線變更後）畫面上的位置
     可能已經不是最新的，等新清單回來才能操作，不然會改到或刪到別條規則 */
  const rulesRefreshing = rulesQuery.isFetching;

  /* 面板不輪詢，開著的時候別人可能在前面插了規則：送出前向後端抓最新清單再對一次位置（不看快取，
     快取就是畫面上這份），位置變了或抓不到都不送。回傳能不能送出 */
  async function confirmRuleUnchanged(rule) {
    let latest;
    try {
      latest = await firewallCache.fetchLatestVmRules(node.vmid);
    } catch {
      toast.error(t("RulesPanel.verifyFailed"));
      return false;
    }
    if (!isSameRuleAt(latest, rule)) {
      toast.error(t("RulesPanel.rulesChanged"));
      return false;
    }
    return true;
  }

  async function handleToggle(rule) {
    if (rulesRefreshing || busy) return;
    setBusy(true);
    try {
      if (!(await confirmRuleUnchanged(rule))) return;
      await updateVmRule(node.vmid, rule.pos, { enable: rule.enable === 0 ? 1 : 0 });
      await reload();
    } catch (err) {
      toast.error(err?.message ?? t("RulesPanel.saveFailed"));
    } finally {
      setBusy(false);
    }
  }

  async function handleDelete(rule) {
    const ok = await confirm({
      title: t("RulesPanel.deleteRuleTitle"),
      /* rule.pos 是 Proxmox 的 0 起算位置，顯示給人看從 1 開始（資源詳情的防火牆卡同一套編號） */
      message: t("RulesPanel.deleteRuleMessage", { pos: rule.pos + 1 }),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      /* 確認視窗可能開了很久：按下確認後才去抓最新清單比對 */
      if (!(await confirmRuleUnchanged(rule))) return;
      await deleteVmRule(node.vmid, rule.pos);
      toast.success(t("RulesPanel.ruleDeleted"));
      await reload();
    } catch (err) {
      toast.error(err?.message ?? t("RulesPanel.deleteFailed"));
    } finally {
      setBusy(false);
    }
  }

  /* 自訂規則不影響拓撲邊，只重載面板；建了連線／發布才要求拓撲刷新 */
  function handleDialogDone(result) {
    toast.success(result?.kind === "rule" ? t("RulesPanel.ruleAdded") : t("RulesPanel.connectionAdded"));
    setShowAdd(false);
    reload();
    if (result?.kind !== "rule") onChanged?.();
  }

  if (!node) return null;

  return (
    <div className={`${styles.panel} ${closing ? styles.panelOut : ""}`}>
      {/* Header */}
      <div className={styles.header}>
        <div className={styles.headerInfo}>
          <MIcon name="security" size={18} />
          <span className={styles.vmName}>{node.name}</span>
        </div>
        <div className={styles.headerActions}>
          {canManage && (
            <button
              type="button"
              className={styles.addBtn}
              onClick={() => setShowAdd(true)}
              disabled={busy}
            >
              <MIcon name="add" size={14} />
              {t("RulesPanel.addRule")}
            </button>
          )}
          <button type="button" className={styles.closeBtn} onClick={onClose} aria-label={t("RulesPanel.closeAriaLabel")}>
            <MIcon name="close" size={20} />
          </button>
        </div>
      </div>

      {/* 規則看得到但不能改：課堂機找班級老師、快速練習機不開放調整、其他只說沒有管理權 */}
      {!canManage && (
        <p className={styles.readOnlyHint}>
          <MIcon name="lock" size={14} />
          {t(READ_ONLY_HINT_KEYS[readOnlyNodeReason(node)])}
        </p>
      )}

      {loading && <LoadingState text={t("RulesPanel.loading")} />}
      {error && (
        <div className={styles.section}>
          <p className={styles.errorMsg}>{error}</p>
          <button type="button" className={styles.addBtn} onClick={retryLoad}>
            <MIcon name="refresh" size={14} />
            {t("Error.retry", { ns: "common" })}
          </button>
        </div>
      )}

      {!loading && !error && (
        <>
          {/* Options */}
          {options && (
            <div className={styles.section}>
              <h3 className={styles.sectionTitle}>{t("RulesPanel.firewallSettings")}</h3>
              <div className={styles.optionRow}>
                <span className={styles.optionLabel}>{t("RulesPanel.status")}</span>
                <Badge
                  label={options.enable ? t("RulesPanel.enabled") : t("RulesPanel.disabled")}
                  variant={options.enable ? "success" : "muted"}
                />
              </div>
              <div className={styles.optionRow}>
                <span className={styles.optionLabel}>{t("RulesPanel.defaultInbound")}</span>
                <Badge label={options.policy_in  ?? "—"} variant="neutral" />
              </div>
              <div className={styles.optionRow}>
                <span className={styles.optionLabel}>{t("RulesPanel.defaultOutbound")}</span>
                <Badge label={options.policy_out ?? "—"} variant="neutral" />
              </div>
            </div>
          )}

          {/* Rules */}
          <div className={styles.section}>
            <h3 className={styles.sectionTitle}>{t("RulesPanel.ruleListTitle", { count: rules.length })}</h3>
            {rules.length === 0 ? (
              <p className={styles.hint}>{t("RulesPanel.noRules")}</p>
            ) : (
              <div className={styles.ruleList}>
                {rules.map((rule) => (
                  <div
                    key={rule.pos}
                    className={`${styles.ruleRow} ${rule.enable === 0 ? styles.disabled : ""}`}
                  >
                    <span className={styles.rulePos}>#{rule.pos + 1}</span>
                    <Badge label={rule.type?.toUpperCase() ?? "—"} variant={rule.type === "in" ? "blue" : "orange"} />
                    {rule.enable === 0
                      ? <Badge label={t("RulesPanel.ruleDisabled")} variant="danger" />
                      : <Badge label={rule.action ?? "—"} variant={rule.action === "ACCEPT" ? "success" : "danger"} />}
                    <div className={styles.ruleDetail}>
                      {/* 用 macro 的規則沒有 proto／dport：只畫方向與動作會看起來像全部放行 */}
                      {rule.macro  && <Badge label={rule.macro} variant="neutral" />}
                      {rule.source && <span>{rule.source}</span>}
                      {rule.source && rule.dest && <MIcon name="arrow_forward" size={12} />}
                      {rule.dest   && <span>{rule.dest}</span>}
                      {rule.sport  && <span className={styles.ruleProto}>sport:{rule.sport}</span>}
                      {rule.proto  && <span className={styles.ruleProto}>{rule.proto}{rule.dport ? `:${rule.dport}` : ""}</span>}
                      {rule.iface  && <span className={styles.ruleProto}>{rule.iface}</span>}
                      {rule.comment && (
                        <span className={styles.ruleComment}>{rule.comment}</span>
                      )}
                    </div>
                    <div className={styles.ruleActions}>
                      {!canManage ? null : rule.is_managed ? (
                        <span className={styles.lockedTag} title={t("RulesPanel.managedHint")}>
                          <MIcon name="lock" size={12} />
                        </span>
                      ) : (
                        <>
                          <Switch
                            checked={rule.enable !== 0}
                            onChange={() => handleToggle(rule)}
                            disabled={busy || rulesRefreshing}
                            ariaLabel={t("RulesPanel.enableSwitch")}
                            title={t("RulesPanel.enableSwitch")}
                          />
                          <button
                            type="button"
                            className={`${styles.ruleBtn} ${styles.ruleBtnDanger}`}
                            disabled={busy || rulesRefreshing}
                            title={t("RulesPanel.deleteRule")}
                            onClick={() => handleDelete(rule)}
                          >
                            <MIcon name="delete" size={14} />
                          </button>
                        </>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* 單機深度資訊（迷你拓撲）在資源詳情的進階設定 */}
          <div className={styles.section}>
            <Link
              to={isAdmin ? `/resource-mgmt/${node.vmid}` : `/my-resources/${node.vmid}`}
              className={styles.detailLink}
            >
              {t("RulesPanel.detailLink")}
              <MIcon name="open_in_new" size={13} />
            </Link>
          </div>
        </>
      )}

      {/* 共用對話框自己 portal 到 body */}
      {addPresence.open && (
        <ConnectionDialog
          fixedVmid={node.vmid}
          fixedName={node.name}
          initialTab="rule"
          closing={addPresence.closing}
          onClose={() => setShowAdd(false)}
          onDone={handleDialogDone}
          onChanged={onChanged}
        />
      )}
    </div>
  );
}
