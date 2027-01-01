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
 * - service          編輯既有的一條發布：templateMode 時是模板裡的發布（鎖定意圖與機器、單一 port，
 *                    結果照樣交給 onSubmit）；非 templateMode 時是機器上既有的對外服務，預填原值，
 *                    呼叫端沒給 onSubmit 時送出只換這一個 port 的發布方式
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
import { useLoadError } from "../../hooks/useQueryLoadState";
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
  validPort,
} from "./connectionPayload";
import { submitEditedService, submitRequest } from "./submitConnection";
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

/* 送出驗證失敗時，找出第一個該標紅的 port 欄位在表單裡的位置（[data-port-input] 的順序）：
   每列一個 port 的表單，第一個非空但超出範圍的列；全空時就是第一列 */
function firstInvalidPortInputIndex(rows) {
  const bad = rows.findIndex((row) => !isPortless(row.protocol) && row.port && !validPort(Number(row.port)));
  if (bad >= 0) return bad;
  return rows.findIndex((row) => !isPortless(row.protocol));
}
/* 對外 port 轉發：每列兩個欄位（對外、內部），第一個非空但超出範圍、或只填一邊的欄位 */
function firstInvalidForwardInputIndex(rows) {
  for (let i = 0; i < rows.length; i += 1) {
    const row = rows[i];
    const externalBad = Boolean(row.externalPort) && !validPort(Number(row.externalPort));
    const internalBad = Boolean(row.internalPort) && !validPort(Number(row.internalPort));
    const partial = Boolean(row.externalPort) !== Boolean(row.internalPort);
    if (externalBad || internalBad || partial) {
      if (!row.externalPort || externalBad) return i * 2;
      return i * 2 + 1;
    }
  }
  return 0;
}
function focusFirstInvalidPortInput(form, index) {
  const inputs = form.querySelectorAll("[data-port-input]");
  focusInvalidField(inputs[index] ?? inputs[0]);
}

/* 網域結尾的匹配要取名稱最長的那個：example.edu 與 lab.example.edu 同時存在時，
   app.lab.example.edu 應該拆成開頭 app 加 lab.example.edu，而不是開頭 app.lab */
function zoneMatchesDomain(zone, domain) {
  return domain === zone.name || domain.endsWith(`.${zone.name}`);
}
function longestMatchingZone(zones, domain) {
  return zones
    .filter((z) => zoneMatchesDomain(z, domain))
    .reduce((best, z) => (!best || z.name.length > best.name.length ? z : best), null);
}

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

  /* 有一列超出範圍時只標那一列（空列被驗證忽略）；全空時才標所有空列 */
  const anyBadPort = rows.some((row) => !isPortless(row.protocol) && row.port && !validPort(Number(row.port)));
  return (
    <div className={styles.portSection}>
      {rows.map((row) => {
        const portless = isPortless(row.protocol);
        const missing = invalid && !portless && (anyBadPort
          ? Boolean(row.port) && !validPort(Number(row.port))
          : !row.port);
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
function ForwardRows({ rows, setRows, invalid, single = false }) {
  const { t } = useTranslation("components");
  const add = () => setRows((r) => [...r, newForwardRow()]);
  const remove = (id) => setRows((r) => (r.length > 1 ? r.filter((x) => x.id !== id) : r));
  const update = (id, key, val) =>
    setRows((r) => r.map((x) => (x.id === id ? { ...x, [key]: val } : x)));

  /* 只有一列有問題時只標那一列的壞欄位（空列被驗證忽略）；全空時才標所有欄位 */
  const anyFilled = rows.some((row) => row.externalPort || row.internalPort);
  const rowHasBadField = (row) => (Boolean(row.externalPort) && !validPort(Number(row.externalPort)))
    || (Boolean(row.internalPort) && !validPort(Number(row.internalPort)))
    || Boolean(row.externalPort) !== Boolean(row.internalPort);
  const fieldInvalid = (row, value) => Boolean(invalid)
    && (anyFilled
      ? rowHasBadField(row) && (!value || !validPort(Number(value)))
      : !value);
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
            invalid={fieldInvalid(row, row.externalPort)}
          />
          <PortInput
            placeholder={t("ConnectionDialog.internalPlaceholder")}
            value={row.internalPort}
            onChange={(v) => update(row.id, "internalPort", v)}
            invalid={fieldInvalid(row, row.internalPort)}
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
            disabled={single || rows.length === 1}
            aria-label={t("ConnectionDialog.removeRow")}
          >
            <MIcon name="close" size={16} />
          </button>
        </div>
      ))}
      {!single && (
        <button type="button" className={styles.addBtn} onClick={add}>
          <MIcon name="add" size={16} />
          {t("ConnectionDialog.addMapping")}
        </button>
      )}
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
  const modeTouched = useRef(editing);
  const editRows = (setter) => (updater) => {
    /* 編輯過 port 列就算動過發布欄位：網域環境回來時不要再把發布方式換掉 */
    modeTouched.current = true;
    setPortsInvalid(false); setError(""); setter(updater);
  };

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
  /* useLoadError：沒有資料時背景重抓會把 isError 暫時清掉，直接看它畫面會在載入中與失敗間跳 */
  const topologyLoad = useLoadError(topologyQuery);
  const topology = topologyQuery.data;
  const topologyFailed = Boolean(topologyLoad.error);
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

  /* 機器暫時不在清單裡時，記住最後一次看到的名稱，讓下拉顯示原本那台而不是清單第一台 */
  const [lastSeenNames, setLastSeenNames] = useState({});
  useEffect(() => {
    setLastSeenNames((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const n of vmNodes) {
        if (n.name && next[n.key] !== n.name) {
          next[n.key] = n.name;
          changed = true;
        }
      }
      return changed ? next : prev;
    });
  }, [vmNodes]);

  const labelOf = (key) =>
    key === INTERNET_KEY
      ? t("ConnectionDialog.gatewayLabel")
      : (vmNodes.find((n) => n.key === key)?.name ?? key);
  const getVmid = (key) => (key === INTERNET_KEY ? null : (vmNodes.find((n) => n.key === key)?.vmid ?? null));

  /* 只在還沒選過（空值）時補預設值：選過或拉線帶入的機器即使暫時不在清單裡
     （例如某條 PVE 連線短暫列不出機器）也保留原本的 key，不要無聲換成清單第一台 */
  useEffect(() => {
    if (nodesLoading) return;
    const fallback = fixedKey ?? vmNodes[0]?.key ?? "";
    setVmKey((k) => (k ? k : fallback));
    setPeerSourceKey((k) => (k ? k : fallback));
  }, [nodesLoading, vmNodes, fixedKey]);

  /* 互通的另一端必須跟來源不同：來源改成跟目標同一台時目標讓位；
     目標只是暫時不在清單裡時保留原本的 key，不自動換成別台 */
  useEffect(() => {
    if (nodesLoading) return;
    setPeerTargetKey((k) => {
      if (!k || k === peerSourceKey) {
        return vmNodes.find((n) => n.key !== peerSourceKey)?.key ?? "";
      }
      return k;
    });
  }, [nodesLoading, vmNodes, peerSourceKey]);

  const keyMissing = (key) => !nodesLoading && isVmKey(key) && !vmNodes.some((n) => n.key === key);
  const vmKeyMissing = keyMissing(vmKey);
  const peerSourceMissing = keyMissing(peerSourceKey);
  const peerTargetMissing = keyMissing(peerTargetKey);

  const { sourceKey, targetKey } = endsOf(intent, { vmKey, peerSourceKey, peerTargetKey });

  /* ── 入站：發布方式 ── */
  /* 呼叫端已經有 zones（課程編輯器）就不再抓一次；查不到或失敗一律當成沒有可用網址 */
  const setupContextQuery = useReverseProxySetupContextQuery({ enabled: !zonesProp });
  const setupContextLoad = useLoadError(setupContextQuery);
  const setupContext = zonesProp
    ? null
    : (setupContextQuery.data ?? (setupContextLoad.error ? NO_SETUP_CONTEXT : null));
  /* 還沒拿到結果時先不顯示發布方式的表單：等預設方式確定再顯示，避免填到一半被換掉 */
  const setupContextPending = !zonesProp && setupContext === null;
  const zones = useMemo(() => zonesProp ?? setupContext?.zones ?? EMPTY, [zonesProp, setupContext]);
  const domainReady = zonesProp
    ? zones.length > 0
    : Boolean(setupContext) && setupContext.enabled !== false && zones.length > 0;

  /* 編輯既有發布時，拓撲給的 port 沒有 mode 欄位：由網域／對外 port 反推，
     跟 buildFlow 的 portMode 同一個規則（呼叫端傳 mode 時照傳的用） */
  const [mode, setModeState] = useState(() => service?.mode
    ?? (service?.domain ? "domain" : service?.external_port ? "port_forward" : service ? "firewall_only" : "port_forward"));
  const setMode = (m) => {
    modeTouched.current = true;
    /* 換方式時上一種方式的錯誤與紅框一起清掉，不要套到新方式的欄位上 */
    setError("");
    setPortsInvalid(false);
    setModeState(m);
  };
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
  const [allowIndexing, setAllowIndexing] = useState(service?.allow_indexing ?? false);
  const [availability, setAvailability] = useState(null); // { available, reason, message, checking }

  /* zones 抓回來後：目前的 zone 不在清單裡（或還沒選）就預設第一個。
     編輯既有網址時，完整網域要拆回「開頭＋zone」：zones 載入前拆不了，
     一到就找尾綴對得上的 zone 還原，免得開頭被換成第一個 zone */
  const domainSplitDone = useRef(false);
  useEffect(() => {
    if (!zones.length) return;
    if (editing && !templateMode && service?.domain && !domainSplitDone.current) {
      const zone = longestMatchingZone(zones, service.domain);
      if (zone) {
        domainSplitDone.current = true;
        setZoneId(zone.id);
        setPrefix(service.domain === zone.name ? "" : service.domain.slice(0, -(zone.name.length + 1)));
        return;
      }
    }
    if (domainSplitDone.current) return;
    setZoneId((cur) => (cur && zones.some((z) => z.id === cur) ? cur : zones[0].id));
  }, [zones, editing, templateMode, service]);

  const selectedZone = zones.find((z) => z.id === zoneId);
  /* 編輯既有網址時，原網域的結尾不在清單裡（例如 zone 已被移除）：預填第一個 zone
     並留空開頭之外，要明說原網域已不在清單裡，不能讓使用者以為網址沒變 */
  const domainZoneMissing = Boolean(editing && !templateMode && service?.domain && zones.length > 0
    && !longestMatchingZone(zones, service.domain));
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
    /* 編輯時網址沒變就是自己的：即時檢查會把自己算成占用，後端替換時已排除自己的紀錄 */
    if (editing && !templateMode && service?.domain && fullDomain === service.domain) {
      setAvailability({ available: true });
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
  }, [templateMode, isInbound, mode, fullDomain, prefixMultiLevel, editing, service]);

  /* port 列 */
  /* 模板模式的對外 port 只填內部 port 與協定：對外 port 開課時逐位學生配號 */
  const [tplFwdRows, setTplFwdRows] = useState(() => [
    newPortRow(templateMode && service?.mode === "port_forward"
      ? { port: String(service.port), protocol: service.protocol }
      : {}),
  ]);
  const [fwdRows, setFwdRows] = useState(() => [
    editing && !templateMode && service?.external_port
      ? newForwardRow({
        externalPort: String(service.external_port),
        internalPort: String(service.port ?? ""),
        protocol: service.protocol ?? "tcp",
      })
      : newForwardRow(),
  ]);
  const [fwRows, setFwRows] = useState(() => [
    editing && !templateMode && !service?.domain && !service?.external_port && service?.port
      ? newPortRow({ port: String(service.port), protocol: service.protocol ?? "tcp" })
      : newPortRow(),
  ]);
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

  /* 逾時時後端可能還在依序查 Cloudflare、寫 PVE 規則並同步 Gateway：送出流程
     會在錯誤上帶 timeout 旗標（408 或逾時錯誤），據此判斷。不要當成確定失敗——
     先讓呼叫端重抓拓撲，提示使用者確認後再決定要不要重送 */
  const isTimeoutResult = (res) => Boolean(res?.error?.timeout);
  const showTimeout = () => {
    onChanged?.();
    setError(t("ConnectionDialog.timeoutMayStillApply"));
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
      else if (isTimeoutResult(res)) showTimeout();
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
          const index = mode === "port_forward" && !templateMode
            ? firstInvalidForwardInputIndex(fwdRows)
            : firstInvalidPortInputIndex(mode === "port_forward" ? tplFwdRows : fwRows);
          focusFirstInvalidPortInput(form, index);
        }
        return;
      }
      if (editing && !templateMode && !onSubmit) {
        /* 編輯既有對外服務：只換這一個 port 的發布方式（呼叫端給了 onSubmit 時不走這裡） */
        setSubmitting(true);
        const res = await submitEditedService({
          vmid,
          current: { port: service.port, protocol: service.protocol ?? "tcp" },
          publish: built.publish,
          raw: built.raw,
        });
        setSubmitting(false);
        if (res.ok) { onDone?.(res.result); return; }
        if (isTimeoutResult(res)) { showTimeout(); return; }
        setError(describeError(res.error));
        return;
      }
      setSubmitting(true);
      const res = await submit({ kind: "inbound", vmKey, vmid, publish: built.publish, raw: built.raw, service });
      setSubmitting(false);
      if (res.ok) { onDone?.(res.result); return; }
      /* 已經成功的那幾條先從表單拿掉，逾時與一般失敗都要做：重送才不會先撞上
         「此 port 已發布」。onChanged 只在下面兩條路徑擇一呼叫一次 */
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
      if (isTimeoutResult(res)) { showTimeout(); return; }
      /* 已經成功的那幾條要先讓呼叫端刷新，否則畫面上看不到它們 */
      if (res.partialDone > 0) onChanged?.();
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
        focusFirstInvalidPortInput(form, firstInvalidPortInputIndex(vmRows));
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
    else if (isTimeoutResult(res)) showTimeout();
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
    ? isVmKey(peerSourceKey) && isVmKey(peerTargetKey) && !peerSourceMissing && !peerTargetMissing
    : isVmKey(vmKey) && !vmKeyMissing;
  const submitDisabled = submitting || nodesLoading || !intent || !machineReady
    || (isInbound && setupContextPending)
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
    /* 選過的機器暫時不在清單裡時，補一個停用的選項維持原本的 value，
       否則瀏覽器會顯示清單第一台、使用者改選畫面上那台也不會觸發 change */
    const showMissingOption = !locked && keyMissing(value);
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
            {showMissingOption && (
              <option value={value} disabled>
                {lastSeenNames[value] ?? value}
              </option>
            )}
            {/* 名稱（含擁有者）後面補機器來源，同名機器與老師開放的機器一眼可辨 */}
            {options.map((n) => (
              <option key={n.key} value={n.key}>
                {n.kindLabelKey ? `${n.name} · ${t(n.kindLabelKey)}` : n.name}
              </option>
            ))}
          </select>
        )}
        {nodesLoading && <span className={styles.fieldHint}>{t("ConnectionDialog.loadingNodes")}</span>}
        {topologyFailed && !locked && (
          <>
            <span className={styles.fieldHint}>{t("ConnectionDialog.nodesLoadFailed")}</span>
            <button type="button" className={styles.addBtn} onClick={() => topologyLoad.retry()}>
              {t("ConnectionDialog.retry")}
            </button>
          </>
        )}
        {!nodesLoading && !locked && !topologyFailed && keyMissing(value) && (
          <span className={styles.fieldHint}>{t("ConnectionDialog.machineUnavailable")}</span>
        )}
        {!nodesLoading && !locked && !topologyFailed && !keyMissing(value) && options.length === 0 && (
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
                return {
                  value: m,
                  label: t(meta.labelKey),
                  icon: meta.icon,
                  buttonProps: setupContextPending ? { disabled: true } : undefined,
                };
              })}
              value={mode}
              onChange={setMode}
              ariaLabel={t("ConnectionDialog.publishMethod")}
            />
            {setupContextPending && (
              <span className={styles.fieldHint}>{t("ConnectionDialog.loadingPublishMethods")}</span>
            )}
            {(setupContext || zonesProp) && !domainReady && (
              <span className={styles.fieldHint}>
                {templateMode
                  ? t("ConnectionDialog.templateNoZoneHint")
                  : (setupContext?.reasons?.[0] ?? t("ConnectionDialog.domainUnavailable"))}
              </span>
            )}
          </div>

          {!setupContextPending && mode === "domain" && (
            <>
              <div className={styles.formGrid}>
                {/* port 佔滿第一欄，與下一列「網址開頭」同寬同欄線；HTTPS 勾選對齊第二欄 */}
                <div className={styles.field}>
                  <label className={styles.fieldLabel} htmlFor="cd-domain-port">{t("ConnectionDialog.portLabel")}</label>
                  <PortInput
                    id="cd-domain-port"
                    value={domainPort}
                    onChange={(v) => { modeTouched.current = true; setError(""); setDomainPort(v); }}
                    placeholder="80"
                  />
                </div>
                <div className={`${styles.field} ${styles.fieldAlignEnd}`}>
                  <label className={styles.checkRow}>
                    <input type="checkbox" checked={enableHttps} onChange={(e) => { modeTouched.current = true; setEnableHttps(e.target.checked); }} />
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
                    onChange={(e) => { modeTouched.current = true; setError(""); setPrefix(e.target.value); }}
                    placeholder={templateMode ? t("ConnectionDialog.templateHostnamePlaceholder") : t("ConnectionDialog.prefixPlaceholder")}
                  />
                </div>
                <div className={styles.field}>
                  <label className={styles.fieldLabel} htmlFor="cd-zone">{t("ConnectionDialog.zoneLabel")}</label>
                  <select id="cd-zone" className={styles.select} value={zoneId} onChange={(e) => { modeTouched.current = true; setZoneId(e.target.value); }}>
                    {zones.map((z) => <option key={z.id} value={z.id}>.{z.name}</option>)}
                  </select>
                </div>
              </div>
              {domainZoneMissing && (
                <span className={`${styles.hintLine} ${styles.hintWarn}`}>
                  <MIcon name="warning" size={14} />
                  {t("ConnectionDialog.domainZoneMissing", { domain: service.domain })}
                </span>
              )}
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
                    <input type="checkbox" checked={allowIndexing} onChange={(e) => { modeTouched.current = true; setAllowIndexing(e.target.checked); }} />
                    <span>{t("ConnectionDialog.allowIndexing")}</span>
                  </label>
                  <span className={styles.fieldHint}>{t("ConnectionDialog.allowIndexingHint")}</span>
                </div>
              )}
            </>
          )}

          {!setupContextPending && mode === "port_forward" && templateMode && (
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

          {!setupContextPending && mode === "port_forward" && !templateMode && (
            <ForwardRows rows={fwdRows} setRows={editRows(setFwdRows)} invalid={portsInvalid} single={editing} />
          )}

          {!setupContextPending && mode === "firewall_only" && (
            <>
              <p className={styles.fieldHint}>{t("ConnectionDialog.firewallOnlyHint")}</p>
              <PortRows
                rows={fwRows}
                setRows={editRows(setFwRows)}
                protocols={CONNECTION_PROTOCOLS}
                invalid={portsInvalid}
                single={editing}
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
