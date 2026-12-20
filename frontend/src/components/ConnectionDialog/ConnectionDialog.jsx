/**
 * ConnectionDialog — 網路連線／防火牆規則的統一對話框（意圖優先）
 * 三個入口共用：拓撲頁「新增連線」（可由拉線帶入兩端）、資源頁防火牆卡片與
 * 拓撲頁規則面板的「新增規則」（鎖定這台機器）。
 *
 * 使用者先選「要做什麼」，方向由意圖決定，不再自己排來源與目標：
 * - 開放服務給外部（網際網路 → VM）：網址／對外 port／僅開放防火牆三選一，
 *   逐 port 走 publishService，有網域撞名保護；無 port 協定（icmp）走 createConnection。
 * - 讓機器能上網（VM → 網際網路）：不限 port，走 createConnection。
 * - 兩台機器互通（VM → VM）：指定 port 與單向／雙向，走 createConnection。
 * - 自己寫規則：直接寫一條 Proxmox 原始規則，走 createVmRule；不帶 SkyLab: 標記，不上拓撲圖。
 *
 * payload 組裝與驗證在 connectionPayload.js、送出在 submitConnection.js、
 * 意圖推導在 intents.js，三者都是純邏輯且有測試；這個檔案只管表單狀態與呈現。
 *
 * props：
 * - nodes            可選，[{ key, vmid, name }]；沒給就自己抓拓撲（useFirewallTopologyQuery，與防火牆頁共用快取）
 * - intents          可選，要出現哪些意圖（預設四種）；課程環境模板只留「開放服務」與「互通」
 * - unavailableIntents 可選，{ 意圖: 原因 }：卡片照樣列出但反灰、說明換成原因（課程模板的連線／對外服務已達上限）
 * - templateMode     課程環境模板：機器沒有 vmid、網址只填前綴（開課時逐人接亂碼）、對外 port 開課時才配、
 *                    不做網域即時檢查；送出一律交給 onSubmit，不打 API
 * - onSubmit(req)    可選，取代預設的送出（submitRequest）；收到 { kind: "rule"|"inbound"|"edge", ... }，
 *                    回傳 { ok, result } 或 { ok:false, error }
 * - zones            可選，反向代理的 zone 清單；給了就不再自己抓 setupContext
 * - fixedVmid        鎖定機器為這台 VM（資源詳情頁用）；fixedName 為顯示名稱備援
 * - initialSource / initialTarget  拉線帶入的兩端（"internet" 或 vmid 字串），能推導出意圖就直接跳過選意圖
 * - initialTab       "rule" 時預選「自己寫規則」（仍可更改）
 * - service          只給 templateMode 用：編輯模板裡既有的一條發布（鎖定意圖與機器、單一 port），
 *                    結果照樣交給 onSubmit；目前 CourseTemplateEditorPage 尚未帶入，保留作為編輯入口
 * - onDone(result)   全部成功後回呼（呼叫端負責關閉與重新載入）
 * - onChanged()      可選；多筆發布途中失敗時，已成功的部分會先通知一次
 * - onClose / closing
 *
 * 對話框自己 portal 到 body：呼叫端可能在有 overflow:hidden + backdrop-filter 的卡片裡。
 */

import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./ConnectionDialog.module.scss";
import MIcon from "../MIcon";
import Modal from "../Modal/Modal";
import SegmentedControl from "../SegmentedControl/SegmentedControl";
import { focusInvalidField } from "../../utils/focusField";
import { useFirewallTopologyQuery } from "../../queries/firewall";
import { useReverseProxySetupContextQuery } from "../../queries/reverseProxy";
import { toDialogNodes } from "./topologyNodes";
import { ReverseProxyService } from "../../services/reverseProxy";
import PortInput from "./PortInput";
import {
  buildInboundPayload,
  buildOutboundPorts,
  buildPeerPortsPayload,
  buildRulePayload,
  isMultiLevelPrefix,
  isPortless,
  previewTemplateHostname,
  removePublishedRows,
} from "./connectionPayload";
import { submitRequest } from "./submitConnection";
import { INTENT, INTENT_ORDER, INTERNET_KEY, deriveInitialState, endsOf, isVmKey } from "./intents";
import IntentPicker from "./IntentPicker";

export { INTERNET_KEY };

const INBOUND_MODES = ["domain", "port_forward", "firewall_only"];
/* 課程環境模板沒有「僅開放防火牆」：那條規則不限來源，等於對整個實驗室子網開洞 */
const TEMPLATE_INBOUND_MODES = ["domain", "port_forward"];
const CONNECTION_PROTOCOLS = ["tcp", "udp", "icmp", "icmpv6", "sctp"];
const FORWARD_PROTOCOLS = ["tcp", "udp"];
const RULE_PROTOCOLS = ["tcp", "udp", "icmp"];
const AVAILABILITY_DEBOUNCE_MS = 500;
const EMPTY = [];
const NO_SETUP_CONTEXT = Object.freeze({ enabled: false, zones: EMPTY });

let _uid = 0;
const uid = () => ++_uid;
const newPortRow = (init = {}) => ({ id: uid(), port: "", protocol: "tcp", ...init });
const newForwardRow = (init = {}) => ({ id: uid(), externalPort: "", internalPort: "", protocol: "tcp", ...init });

function modeMeta(mode) {
  if (mode === "domain") return { icon: "language", labelKey: "ConnectionDialog.modeDomain" };
  if (mode === "port_forward") return { icon: "swap_horiz", labelKey: "ConnectionDialog.modePortForward" };
  return { icon: "shield", labelKey: "ConnectionDialog.modeFirewallOnly" };
}

/* ── 一列一個 port：僅開放防火牆、VM→VM 共用 ── */
function PortRows({ rows, setRows, protocols, invalid, single }) {
  const { t } = useTranslation("components");
  const add = () => setRows((r) => [...r, newPortRow()]);
  const remove = (id) => setRows((r) => (r.length > 1 ? r.filter((x) => x.id !== id) : r));
  const update = (id, key, val) =>
    setRows((r) => r.map((x) => (x.id === id ? { ...x, [key]: val } : x)));

  return (
    <div className={styles.portSection}>
      {rows.map((row) => {
        const portless = isPortless(row.protocol);
        const missing = invalid && !portless && !row.port;
        return (
          <div key={row.id} className={styles.portRow}>
            <PortInput
              placeholder={portless ? t("ConnectionDialog.portlessPlaceholder") : t("ConnectionDialog.portPlaceholder")}
              value={portless ? "" : row.port}
              disabled={portless}
              onChange={(v) => update(row.id, "port", v)}
              invalid={missing}
            />
            <select
              value={row.protocol}
              onChange={(e) => update(row.id, "protocol", e.target.value)}
              className={styles.protoSelect}
            >
              {protocols.map((p) => <option key={p} value={p}>{p}</option>)}
            </select>
            {!single && (
              <button
                type="button"
                className={styles.removeBtn}
                onClick={() => remove(row.id)}
                disabled={rows.length === 1}
                aria-label={t("ConnectionDialog.removeRow")}
              >
                <MIcon name="close" size={16} />
              </button>
            )}
          </div>
        );
      })}
      {!single && (
        <button type="button" className={styles.addBtn} onClick={add}>
          <MIcon name="add" size={16} />
          {t("ConnectionDialog.addPort")}
        </button>
      )}
    </div>
  );
}

/* ── 一列一組對外 port → 內部 port ── */
function ForwardRows({ rows, setRows, invalid }) {
  const { t } = useTranslation("components");
  const add = () => setRows((r) => [...r, newForwardRow()]);
  const remove = (id) => setRows((r) => (r.length > 1 ? r.filter((x) => x.id !== id) : r));
  const update = (id, key, val) =>
    setRows((r) => r.map((x) => (x.id === id ? { ...x, [key]: val } : x)));

  return (
    <div className={styles.portSection}>
      <div className={styles.forwardRowHeader}>
        <span>{t("ConnectionDialog.externalPort")}</span>
        <span>{t("ConnectionDialog.internalPort")}</span>
        <span>{t("ConnectionDialog.protocol")}</span>
        <span />
      </div>
      {rows.map((row) => (
        <div key={row.id} className={styles.forwardRow}>
          {/* 對外 port 是自己挑的號碼，不給常用 port 建議；內部 port 才是服務在聽的 port */}
          <PortInput
            suggestions={false}
            placeholder={t("ConnectionDialog.externalPlaceholder")}
            value={row.externalPort}
            onChange={(v) => update(row.id, "externalPort", v)}
            invalid={Boolean(invalid && !row.externalPort)}
          />
          <PortInput
            placeholder={t("ConnectionDialog.internalPlaceholder")}
            value={row.internalPort}
            onChange={(v) => update(row.id, "internalPort", v)}
            invalid={Boolean(invalid && !row.internalPort)}
          />
          <select
            value={row.protocol}
            onChange={(e) => update(row.id, "protocol", e.target.value)}
            className={styles.protoSelect}
          >
            {FORWARD_PROTOCOLS.map((p) => <option key={p} value={p}>{p}</option>)}
          </select>
          <button
            type="button"
            className={styles.removeBtn}
            onClick={() => remove(row.id)}
            disabled={rows.length === 1}
            aria-label={t("ConnectionDialog.removeRow")}
          >
            <MIcon name="close" size={16} />
          </button>
        </div>
      ))}
      <button type="button" className={styles.addBtn} onClick={add}>
        <MIcon name="add" size={16} />
        {t("ConnectionDialog.addMapping")}
      </button>
      <p className={styles.fieldHint}>{t("ConnectionDialog.portForwardHint")}</p>
    </div>
  );
}

/* ── 主元件 ── */
export default function ConnectionDialog({
  nodes,
  fixedVmid,
  fixedName,
  initialSource,
  initialTarget,
  initialTab = "connection",
  service,
  onDone,
  onChanged,
  onClose,
  closing = false,
  intents = INTENT_ORDER,
  unavailableIntents,
  templateMode = false,
  onSubmit,
  zones: zonesProp,
}) {
  const { t } = useTranslation("components");
  const fixedKey = fixedVmid != null ? String(fixedVmid) : null;
  const editing = Boolean(service);
  const submit = onSubmit ?? submitRequest;

  /* ── 送出狀態（放前面，換意圖時要一起清） ── */
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const [portsInvalid, setPortsInvalid] = useState(false);
  const editRows = (setter) => (updater) => { setPortsInvalid(false); setError(""); setter(updater); };

  /* ── 意圖與機器 ── */
  const [initial] = useState(() =>
    deriveInitialState({ initialSource, initialTarget, initialTab, fixedKey, editing }),
  );
  const [intent, setIntentState] = useState(initial.intent);
  const [vmKey, setVmKey] = useState(initial.vmKey);
  const [peerSourceKey, setPeerSourceKey] = useState(initial.peerSourceKey);
  const [peerTargetKey, setPeerTargetKey] = useState(initial.peerTargetKey);
  const setIntent = (next) => { setIntentState(next); setError(""); setPortsInvalid(false); };

  const isInbound  = intent === INTENT.PUBLISH;
  const isOutbound = intent === INTENT.OUTBOUND;
  const isVmToVm   = intent === INTENT.PEER;
  const isRule     = intent === INTENT.RULE;

  /* ── 節點清單：沒給就自己抓（與防火牆頁共用拓撲快取；對話框開著時不輪詢）──
     抓不到就當沒有機器，不擋住對話框（與原本相同） */
  const topologyQuery = useFirewallTopologyQuery({ enabled: !nodes, refetchInterval: false });
  const topology = topologyQuery.data;
  const topologyFailed = topology === undefined && topologyQuery.isError;
  const fetchedNodes = useMemo(() => {
    if (topology !== undefined) return toDialogNodes(topology?.nodes);
    return topologyFailed ? EMPTY : null;
  }, [topology, topologyFailed]);

  const nodesLoading = !nodes && fetchedNodes === null;
  const vmNodes = useMemo(() => {
    const list = nodes ?? fetchedNodes ?? EMPTY;
    if (fixedKey && !list.some((n) => n.key === fixedKey)) {
      return [{ key: fixedKey, vmid: fixedVmid, name: fixedName ?? `VM ${fixedVmid}` }, ...list];
    }
    return list;
  }, [nodes, fetchedNodes, fixedKey, fixedVmid, fixedName]);

  const labelOf = (key) =>
    key === INTERNET_KEY
      ? t("ConnectionDialog.gatewayLabel")
      : (vmNodes.find((n) => n.key === key)?.name ?? key);
  const getVmid = (key) => (key === INTERNET_KEY ? null : (vmNodes.find((n) => n.key === key)?.vmid ?? null));

  /* 清單載入後修正無效的機器（拉線帶入的 key 不存在、或還沒選） */
  useEffect(() => {
    if (nodesLoading) return;
    const known = (k) => isVmKey(k) && vmNodes.some((n) => n.key === k);
    const fallback = fixedKey ?? vmNodes[0]?.key ?? "";
    setVmKey((k) => (known(k) ? k : fallback));
    setPeerSourceKey((k) => (known(k) ? k : fallback));
  }, [nodesLoading, vmNodes, fixedKey]);

  /* 互通的另一端必須是另一台已知的機器；來源改成跟目標同一台時目標自動讓位 */
  useEffect(() => {
    if (nodesLoading) return;
    setPeerTargetKey((k) => {
      const ok = isVmKey(k) && k !== peerSourceKey && vmNodes.some((n) => n.key === k);
      return ok ? k : (vmNodes.find((n) => n.key !== peerSourceKey)?.key ?? "");
    });
  }, [nodesLoading, vmNodes, peerSourceKey]);

  const { sourceKey, targetKey } = endsOf(intent, { vmKey, peerSourceKey, peerTargetKey });

  /* ── 入站：發布方式 ── */
  /* 呼叫端已經有 zones（課程編輯器）就不再抓一次；查不到或失敗一律當成沒有可用網址 */
  const setupContextQuery = useReverseProxySetupContextQuery({ enabled: !zonesProp });
  const setupContext = zonesProp
    ? null
    : (setupContextQuery.data ?? (setupContextQuery.isError ? NO_SETUP_CONTEXT : null));
  const zones = useMemo(() => zonesProp ?? setupContext?.zones ?? EMPTY, [zonesProp, setupContext]);
  const domainReady = zonesProp
    ? zones.length > 0
    : Boolean(setupContext) && setupContext.enabled !== false && zones.length > 0;

  const [mode, setModeState] = useState(service?.mode ?? "port_forward");
  const modeTouched = useRef(editing);
  const setMode = (m) => { modeTouched.current = true; setModeState(m); };
  /* 網址可用時預設用網址（使用者還沒選過、也不是編輯既有發布才改）；網址不可用時退回對外 port */
  useEffect(() => {
    if (!setupContext && !zonesProp) return;
    if (domainReady && !modeTouched.current) setModeState("domain");
    if (!domainReady && !editing) setModeState((m) => (m === "domain" ? "port_forward" : m));
  }, [setupContext, zonesProp, domainReady, editing]);
  const modeCards = (templateMode ? TEMPLATE_INBOUND_MODES : INBOUND_MODES)
    .filter((m) => m !== "domain" || domainReady || service?.mode === "domain");

  /* 網址模式：port 直接輸入，或從 PortInput 的常用 port 選單挑 */
  const [domainPort, setDomainPort] = useState(editing ? String(service.port) : "80");
  /* 只有模板編輯會帶 service：zone 與「開頭」（網址前綴）直接從那條發布還原 */
  const [zoneId, setZoneId] = useState(service?.zone_id ?? "");
  const [prefix, setPrefix] = useState(service?.hostname_prefix ?? "");
  const [enableHttps, setEnableHttps] = useState(service?.enable_https ?? true);
  /* 機器的網站預設不讓搜尋引擎收錄，個人網站之類想被搜到的再勾（課程模板的網址一律不收錄，沒有這格） */
  const [allowIndexing, setAllowIndexing] = useState(false);
  const [availability, setAvailability] = useState(null); // { available, reason, message, checking }

  /* zones 抓回來後：目前的 zone 不在清單裡（或還沒選）就預設第一個 */
  useEffect(() => {
    if (!zones.length) return;
    setZoneId((cur) => (cur && zones.some((z) => z.id === cur) ? cur : zones[0].id));
  }, [zones]);

  const selectedZone = zones.find((z) => z.id === zoneId);
  const cleanPrefix = prefix.trim().toLowerCase().replace(/^\.+|\.+$/g, "");
  const fullDomain = templateMode
    ? (selectedZone && cleanPrefix ? previewTemplateHostname(cleanPrefix, selectedZone.name) : "")
    : selectedZone ? (cleanPrefix ? `${cleanPrefix}.${selectedZone.name}` : selectedZone.name) : "";
  /* 網址開頭有「.」就當場說明、不送即時檢查（課程模板的前綴送出時另外檢查） */
  const prefixMultiLevel = !templateMode && isMultiLevelPrefix(prefix);

  /* 網域即時檢查：本系統建的或 Cloudflare 上原本就有的，撞名都提醒。
     模板模式只有前綴，網址開課時才逐人接亂碼組出來，這裡沒有東西可查 */
  useEffect(() => {
    if (templateMode || !isInbound || mode !== "domain" || !fullDomain || prefixMultiLevel) {
      setAvailability(null);
      return undefined;
    }
    let cancelled = false;
    setAvailability({ checking: true });
    const timer = setTimeout(() => {
      ReverseProxyService.checkDomainAvailability(fullDomain)
        .then((res) => !cancelled && setAvailability(res))
        .catch(() => !cancelled && setAvailability(null));
    }, AVAILABILITY_DEBOUNCE_MS);
    return () => { cancelled = true; clearTimeout(timer); };
  }, [templateMode, isInbound, mode, fullDomain, prefixMultiLevel]);

  /* port 列 */
  /* 模板模式的對外 port 只填內部 port 與協定：對外 port 開課時逐位學生配號 */
  const [tplFwdRows, setTplFwdRows] = useState(() => [
    newPortRow(templateMode && service?.mode === "port_forward"
      ? { port: String(service.port), protocol: service.protocol }
      : {}),
  ]);
  const [fwdRows, setFwdRows] = useState(() => [newForwardRow()]);
  const [fwRows, setFwRows] = useState(() => [newPortRow()]);
  const [vmRows, setVmRows] = useState(() => [newPortRow()]);
  const [direction, setDirection] = useState("one_way");

  /* ── 自訂規則 ── */
  const [rule, setRule] = useState({ type: "in", action: "ACCEPT", proto: "tcp", dport: "", source: "", comment: "" });
  const setRuleField = (k, v) => setRule((prev) => ({ ...prev, [k]: v }));
  /* Proxmox 的 dport 一定要搭配協定；icmp 類沒有 port */
  const rulePortDisabled = !rule.proto || isPortless(rule.proto);
  const ruleOverlapsPublish = rule.type === "in" && rule.action === "ACCEPT" && !rule.source.trim() && !rulePortDisabled;

  /* ── 送出 ── */
  /** 錯誤優先顯示後端訊息，沒有才用翻譯；partialFailed 的巢狀訊息也在這裡補齊 */
  const describeError = (err) => {
    if (!err) return "";
    if (err.text) return err.text;
    if (!err.key) return t("ConnectionDialog.createFailed");
    const params = { ...(err.params ?? {}) };
    if ("message" in params && !params.message) {
      params.message = t("ConnectionDialog.createFailed");
    }
    return t(err.key, params);
  };

  async function handleSubmit(e) {
    e.preventDefault();
    const form = e.currentTarget;
    setError("");
    if (!intent) return;

    /* 模板模式的機器沒有 vmid（開課時才會有），只認 key */
    const needVmid = (key) => !templateMode && isVmKey(key) && getVmid(key) == null;

    if (isRule) {
      const vmid = getVmid(vmKey);
      if (needVmid(vmKey) || !isVmKey(vmKey)) { setError(t("ConnectionDialog.noNodes")); return; }
      const built = buildRulePayload(rule);
      if (built.error) { setError(describeError(built.error)); return; }
      setSubmitting(true);
      const res = await submit({ kind: "rule", vmKey, vmid, body: built.body });
      setSubmitting(false);
      if (res.ok) onDone?.(res.result);
      else setError(describeError(res.error));
      return;
    }

    if (isInbound) {
      const vmid = getVmid(vmKey);
      if (needVmid(vmKey) || !isVmKey(vmKey)) { setError(t("ConnectionDialog.noNodes")); return; }
      const built = buildInboundPayload({
        mode,
        domainPort,
        fullDomain,
        enableHttps,
        allowIndexing,
        domainTaken: availability?.available === false,
        domainTakenText: availability?.message ?? null,
        forwardRows: fwdRows,
        firewallRows: fwRows,
        templateMode,
        hostnamePrefix: prefix,
        zoneId,
        templateForwardRows: tplFwdRows,
      });
      if (built.error) {
        setError(describeError(built.error));
        if (built.invalid) {
          setPortsInvalid(true);
          focusInvalidField(form.querySelector("[data-port-input]"));
        }
        return;
      }
      setSubmitting(true);
      const res = await submit({ kind: "inbound", vmKey, vmid, publish: built.publish, raw: built.raw, service });
      setSubmitting(false);
      if (res.ok) { onDone?.(res.result); return; }
      /* 已經成功的那幾條要先讓呼叫端刷新，否則畫面上看不到它們；
         同時從表單拿掉，重送才不會先撞上「此 port 已發布」 */
      if (res.partialDone > 0) onChanged?.();
      if (res.published?.length && !templateMode) {
        if (mode === "port_forward") {
          setFwdRows((rows) => {
            const left = removePublishedRows(rows, res.published, "internalPort");
            return left.length ? left : [newForwardRow()];
          });
        } else if (mode === "firewall_only") {
          setFwRows((rows) => {
            const left = removePublishedRows(rows, res.published, "port");
            return left.length ? left : [newPortRow()];
          });
        }
      }
      setError(describeError(res.error));
      return;
    }

    let ports;
    if (isOutbound) {
      ports = buildOutboundPorts();
    } else if (isVmToVm) {
      const built = buildPeerPortsPayload(vmRows);
      if (built.error) {
        setError(describeError(built.error));
        setPortsInvalid(true);
        focusInvalidField(form.querySelector("[data-port-input]"));
        return;
      }
      ports = built.ports;
    } else {
      return;
    }
    const sourceVmid = getVmid(sourceKey);
    const targetVmid = getVmid(targetKey);
    if (needVmid(sourceKey) || needVmid(targetKey)) {
      setError(t("ConnectionDialog.noNodes"));
      return;
    }

    setSubmitting(true);
    const res = await submit({
      kind: "edge",
      sourceKey,
      targetKey,
      sourceVmid,
      targetVmid,
      ports,
      direction: isVmToVm ? direction : "one_way",
    });
    setSubmitting(false);
    if (res.ok) onDone?.(res.result);
    else setError(describeError(res.error));
  }

  /* ── 文案 ── */
  const title = editing
    ? t("ConnectionDialog.titleEditService")
    : isRule ? t("ConnectionDialog.titleRule") : t("ConnectionDialog.title");
  const submitLabel = submitting
    ? t("ConnectionDialog.working")
    : isRule
      ? t("ConnectionDialog.addRule")
      : editing
        ? t("ConnectionDialog.saveChanges")
        : templateMode
          ? t("ConnectionDialog.addToTemplate")
          : isInbound
            ? t("ConnectionDialog.publish")
            : t("ConnectionDialog.createConnection");
  const machineReady = isVmToVm
    ? isVmKey(peerSourceKey) && isVmKey(peerTargetKey)
    : isVmKey(vmKey);
  const submitDisabled = submitting || nodesLoading || !intent || !machineReady
    || (!templateMode && isInbound && mode === "domain"
      && (prefixMultiLevel || availability?.checking || availability?.available === false));

  const availabilityTone = prefixMultiLevel
    ? styles.hintBad
    : availability?.checking
    ? ""
    : availability?.available === false
      ? styles.hintBad
      : availability?.reason === "unverified"
        ? styles.hintWarn
        : availability?.available
          ? styles.hintOk
          : "";
  const availabilityIcon = prefixMultiLevel
    ? "error"
    : availability?.checking
    ? "hourglass_empty"
    : availability?.available === false
      ? "error"
      : availability?.available
        ? "check_circle"
        : "language";
  const availabilityText = prefixMultiLevel
    ? t("ConnectionDialog.prefixMultiLevel")
    : availability?.checking
    ? t("ConnectionDialog.checkingDomain", { domain: fullDomain })
    : availability?.message
      ? availability.message
      : availability?.available
        ? t("ConnectionDialog.domainAvailable", { domain: fullDomain })
        : fullDomain;

  /* 機器欄位：鎖定（資源頁入口、編輯）就顯示名稱，否則下拉 */
  const machineField = (id, label, value, onPick, { exclude } = {}) => {
    const locked = editing || (fixedKey !== null && value === fixedKey);
    const options = vmNodes.filter((n) => n.key !== exclude);
    return (
      <div className={styles.field}>
        <label className={styles.fieldLabel} htmlFor={id}>{label}</label>
        {locked ? (
          <div className={styles.lockedMachine} id={id}>
            <MIcon name="dns" size={16} />
            <span>{labelOf(value)}</span>
          </div>
        ) : (
          <select
            id={id}
            className={styles.select}
            value={value}
            onChange={(e) => onPick(e.target.value)}
            disabled={nodesLoading}
          >
            {/* 名稱（含擁有者）後面補機器來源，同名機器與老師開放的機器一眼可辨 */}
            {options.map((n) => (
              <option key={n.key} value={n.key}>
                {n.kindLabelKey ? `${n.name} · ${t(n.kindLabelKey)}` : n.name}
              </option>
            ))}
          </select>
        )}
        {nodesLoading && <span className={styles.fieldHint}>{t("ConnectionDialog.loadingNodes")}</span>}
        {!nodesLoading && !locked && options.length === 0 && (
          <span className={styles.fieldHint}>{t("ConnectionDialog.noNodes")}</span>
        )}
      </div>
    );
  };

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；送出中 busy，Esc／點遮罩／× 都不關 */
  return (
    <Modal
      as="form"
      onSubmit={handleSubmit}
      closing={closing}
      onClose={onClose}
      busy={submitting}
      closeButton
      size="md"
      title={title}
      data-guide="connection-dialog"
      closeProps={{ "data-guide": "connection-dialog-close" }}
      actionsProps={{ "data-guide": "connection-dialog-actions" }}
      actions={
        <>
          <button type="button" className={styles.cancelBtn} onClick={onClose} disabled={submitting}>
            {t("ConnectionDialog.cancel")}
          </button>
          <button type="submit" className={styles.confirmBtn} disabled={submitDisabled}>
            {submitLabel}
          </button>
        </>
      }
    >
      <IntentPicker value={intent} onChange={setIntent} locked={editing} intents={intents} unavailable={unavailableIntents} />

      {/* 讓機器能上網：選好機器就能送 */}
      {isOutbound && (
        <>
          {machineField("cd-vm", t("ConnectionDialog.machine"), vmKey, setVmKey)}
          <p className={styles.infoBox}>
            <MIcon name="info" size={16} />
            {t("ConnectionDialog.outboundMessage", { source: labelOf(vmKey) })}
          </p>
        </>
      )}

      {/* 開放服務給外部 */}
      {isInbound && (
        <>
          {machineField("cd-vm", t("ConnectionDialog.machine"), vmKey, setVmKey)}

          <div className={styles.field}>
            <label className={styles.fieldLabel}>{t("ConnectionDialog.publishMethod")}</label>
            {/* 跟「方向」同一顆共用 SegmentedControl：圖示＋標題等高，不因說明長短跑版 */}
            <SegmentedControl
              className={styles.dirToggle}
              options={modeCards.map((m) => {
                const meta = modeMeta(m);
                return { value: m, label: t(meta.labelKey), icon: meta.icon };
              })}
              value={mode}
              onChange={setMode}
              ariaLabel={t("ConnectionDialog.publishMethod")}
            />
            {(setupContext || zonesProp) && !domainReady && (
              <span className={styles.fieldHint}>
                {templateMode
                  ? t("ConnectionDialog.templateNoZoneHint")
                  : (setupContext?.reasons?.[0] ?? t("ConnectionDialog.domainUnavailable"))}
              </span>
            )}
          </div>

          {mode === "domain" && (
            <>
              <div className={styles.formGrid}>
                {/* port 佔滿第一欄，與下一列「網址開頭」同寬同欄線；HTTPS 勾選對齊第二欄 */}
                <div className={styles.field}>
                  <label className={styles.fieldLabel} htmlFor="cd-domain-port">{t("ConnectionDialog.portLabel")}</label>
                  <PortInput
                    id="cd-domain-port"
                    value={domainPort}
                    onChange={(v) => { setError(""); setDomainPort(v); }}
                    placeholder="80"
                  />
                </div>
                <div className={`${styles.field} ${styles.fieldAlignEnd}`}>
                  <label className={styles.checkRow}>
                    <input type="checkbox" checked={enableHttps} onChange={(e) => setEnableHttps(e.target.checked)} />
                    <span>{t("ConnectionDialog.enableHttps")}</span>
                  </label>
                </div>
              </div>
              <div className={styles.formGrid}>
                <div className={styles.field}>
                  <label className={styles.fieldLabel} htmlFor="cd-prefix">
                    {templateMode ? t("ConnectionDialog.templateHostnameLabel") : t("ConnectionDialog.prefixLabel")}
                  </label>
                  <input
                    id="cd-prefix"
                    className={`${styles.textInput} ${prefixMultiLevel ? styles.fieldInvalid : ""}`}
                    aria-invalid={prefixMultiLevel || undefined}
                    aria-describedby={!templateMode && fullDomain ? "cd-domain-hint" : undefined}
                    value={prefix}
                    onChange={(e) => { setError(""); setPrefix(e.target.value); }}
                    placeholder={templateMode ? t("ConnectionDialog.templateHostnamePlaceholder") : t("ConnectionDialog.prefixPlaceholder")}
                  />
                </div>
                <div className={styles.field}>
                  <label className={styles.fieldLabel} htmlFor="cd-zone">{t("ConnectionDialog.zoneLabel")}</label>
                  <select id="cd-zone" className={styles.select} value={zoneId} onChange={(e) => setZoneId(e.target.value)}>
                    {zones.map((z) => <option key={z.id} value={z.id}>.{z.name}</option>)}
                  </select>
                </div>
              </div>
              {templateMode ? (
                <span className={styles.fieldHint}>
                  {t("ConnectionDialog.templateHostnameHint", { example: fullDomain || previewTemplateHostname("app", selectedZone?.name) })}
                </span>
              ) : fullDomain && (
                <span id="cd-domain-hint" className={`${styles.hintLine} ${availabilityTone}`}>
                  {/* 確認網址可用性時沙漏轉圈（全站處理中圖示統一 MIcon spin） */}
                  <MIcon name={availabilityIcon} size={14} spin={Boolean(availability?.checking)} />
                  {availabilityText}
                </span>
              )}
              {!templateMode && (
                <div className={styles.field}>
                  <label className={styles.checkRow}>
                    <input type="checkbox" checked={allowIndexing} onChange={(e) => setAllowIndexing(e.target.checked)} />
                    <span>{t("ConnectionDialog.allowIndexing")}</span>
                  </label>
                  <span className={styles.fieldHint}>{t("ConnectionDialog.allowIndexingHint")}</span>
                </div>
              )}
            </>
          )}

          {mode === "port_forward" && templateMode && (
            <>
              <p className={styles.fieldHint}>{t("ConnectionDialog.templateForwardHint")}</p>
              <PortRows
                rows={tplFwdRows}
                setRows={editRows(setTplFwdRows)}
                protocols={FORWARD_PROTOCOLS}
                invalid={portsInvalid}
                single={editing}
              />
            </>
          )}

          {mode === "port_forward" && !templateMode && (
            <ForwardRows rows={fwdRows} setRows={editRows(setFwdRows)} invalid={portsInvalid} />
          )}

          {mode === "firewall_only" && (
            <>
              <p className={styles.fieldHint}>{t("ConnectionDialog.firewallOnlyHint")}</p>
              <PortRows
                rows={fwRows}
                setRows={editRows(setFwRows)}
                protocols={CONNECTION_PROTOCOLS}
                invalid={portsInvalid}
              />
            </>
          )}
        </>
      )}

      {/* 兩台機器互通 */}
      {isVmToVm && (
        <>
          <div className={styles.formGrid}>
            {machineField("cd-peer-source", t("ConnectionDialog.peerSource"), peerSourceKey, setPeerSourceKey)}
            {machineField("cd-peer-target", t("ConnectionDialog.peerTarget"), peerTargetKey, setPeerTargetKey, { exclude: peerSourceKey })}
          </div>
          <div className={styles.field}>
            <label className={styles.fieldLabel}>{t("ConnectionDialog.direction")}</label>
            <SegmentedControl
              className={styles.dirToggle}
              /* 機器名稱很長，塞進分段會被截斷；分段只寫單向／雙向，完整的「來源 → 目標」放滑過提示 */
              options={[
                {
                  value: "one_way",
                  label: t("ConnectionDialog.oneWay"),
                  buttonProps: { title: `${labelOf(peerSourceKey)} → ${labelOf(peerTargetKey)}` },
                },
                { value: "bidirectional", label: t("ConnectionDialog.bidirectional") },
              ]}
              value={direction}
              onChange={setDirection}
              ariaLabel={t("ConnectionDialog.direction")}
            />
          </div>
          <PortRows rows={vmRows} setRows={editRows(setVmRows)} protocols={CONNECTION_PROTOCOLS} invalid={portsInvalid} />
        </>
      )}

      {/* 自己寫規則 */}
      {isRule && (
        <>
          {machineField("cd-vm", t("ConnectionDialog.machine"), vmKey, setVmKey)}

          <div className={styles.formGrid}>
            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="cd-rule-type">{t("ConnectionDialog.ruleDirection")}</label>
              <select id="cd-rule-type" className={styles.select} value={rule.type} onChange={(e) => setRuleField("type", e.target.value)}>
                <option value="in">{t("ConnectionDialog.ruleIn")}</option>
                <option value="out">{t("ConnectionDialog.ruleOut")}</option>
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="cd-rule-action">{t("ConnectionDialog.ruleAction")}</label>
              <select id="cd-rule-action" className={styles.select} value={rule.action} onChange={(e) => setRuleField("action", e.target.value)}>
                <option value="ACCEPT">{t("ConnectionDialog.actionAccept")}</option>
                <option value="DROP">{t("ConnectionDialog.actionDrop")}</option>
                <option value="REJECT">{t("ConnectionDialog.actionReject")}</option>
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="cd-rule-proto">{t("ConnectionDialog.protocol")}</label>
              <select id="cd-rule-proto" className={styles.select} value={rule.proto} onChange={(e) => setRuleField("proto", e.target.value)}>
                <option value="">{t("ConnectionDialog.anyProtocol")}</option>
                {RULE_PROTOCOLS.map((p) => <option key={p} value={p}>{p}</option>)}
              </select>
            </div>
            <div className={styles.field}>
              <label className={styles.fieldLabel} htmlFor="cd-rule-dport">{t("ConnectionDialog.rulePort")}</label>
              <input
                id="cd-rule-dport"
                className={styles.textInput}
                value={rulePortDisabled ? "" : rule.dport}
                disabled={rulePortDisabled}
                onChange={(e) => { setError(""); setRuleField("dport", e.target.value); }}
                placeholder={rulePortDisabled ? t("ConnectionDialog.portlessPlaceholder") : t("ConnectionDialog.rulePortPlaceholder")}
              />
            </div>
          </div>

          <div className={styles.field}>
            <label className={styles.fieldLabel} htmlFor="cd-rule-addr">
              {rule.type === "in" ? t("ConnectionDialog.ruleSource") : t("ConnectionDialog.ruleDest")}
            </label>
            <input
              id="cd-rule-addr"
              className={styles.textInput}
              value={rule.source}
              onChange={(e) => setRuleField("source", e.target.value)}
              placeholder={t("ConnectionDialog.ruleSourcePlaceholder")}
            />
            <span className={styles.fieldHint}>{t("ConnectionDialog.ruleSourceHint")}</span>
          </div>

          <div className={styles.field}>
            <label className={styles.fieldLabel} htmlFor="cd-rule-comment">{t("ConnectionDialog.ruleComment")}</label>
            <input
              id="cd-rule-comment"
              className={styles.textInput}
              value={rule.comment}
              onChange={(e) => setRuleField("comment", e.target.value)}
              placeholder={t("ConnectionDialog.ruleCommentPlaceholder")}
            />
          </div>

          {ruleOverlapsPublish && (
            <p className={styles.infoBox}>
              <MIcon name="lightbulb" size={16} />
              <span>
                {t("ConnectionDialog.ruleOverlapHint")}{" "}
                <button
                  type="button"
                  className={styles.linkBtn}
                  onClick={() => { setIntent(INTENT.PUBLISH); setMode("firewall_only"); }}
                >
                  {t("ConnectionDialog.ruleOverlapAction")}
                </button>
              </span>
            </p>
          )}
        </>
      )}

      {error && <p className={styles.errorMsg}>{error}</p>}
    </Modal>
  );
}
