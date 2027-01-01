import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import styles from "./DomainPage.module.scss";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import LoadingState from "../../../components/LoadingState/LoadingState";
import EmptyState from "../../../components/EmptyState/EmptyState";
import { useToast } from "../../../hooks/useToast";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { CloudflareService } from "../../../services/cloudflare";
import { apiPost } from "../../../services/api";
import {
  useCloudflareCacheUpdater,
  useCloudflareConfigQuery,
  useCloudflareDnsRecordsQuery,
  useCloudflareZonesQuery,
} from "../../../queries/cloudflare";
import { useLoadFailureMessage, useQueryView } from "../../../hooks/useQueryLoadState";
import PageHeader from "../../../components/PageHeader/PageHeader";
import PasswordInput from "../../../components/PasswordInput/PasswordInput";
import { formatDateTime, formatShortDateTime } from "../../../utils/formatDate";
import { beyondUniversalSsl, relativeToZone } from "../../../utils/cloudflareSslCoverage";

/* SRV 需要結構化 data（service/proto/weight/port/target），表單與後端都沒有，所以不提供 */
export const DNS_TYPES = ["A", "AAAA", "CNAME", "TXT", "MX", "NS"];
/* Cloudflare 對 MX 要求 priority；後端 schema 範圍 0–65535 */
const PRIORITY_TYPES = new Set(["MX"]);
const DEFAULT_MX_PRIORITY = 10;
/* 只有這幾種紀錄能經 Cloudflare 代理（同後端 _PROXIABLE_RECORD_TYPES） */
const PROXIABLE_TYPES = new Set(["A", "AAAA", "CNAME", "HTTPS", "SVCB"]);

/** 編輯既有紀錄時，類型不在清單內（例如外部建立的 SRV）也要列出，避免下拉框顯示成別的類型 */
export function recordTypeOptions(currentType) {
  return currentType && !DNS_TYPES.includes(currentType) ? [...DNS_TYPES, currentType] : DNS_TYPES;
}

/**
 * DNS record 表單 → API body。
 * - MX 一定帶 priority（Cloudflare 必填）。
 * - 編輯時一律帶 comment：空字串代表清除備註；新增時空白就不送。
 */
export function buildRecordBody(form, isEdit) {
  const body = {
    type: form.type,
    name: form.name.trim(),
    content: form.content.trim(),
    ttl: Number(form.ttl) || 1,
  };
  /* 只有可代理的類型才送 proxied：其他類型後端不會採用，送了反而讓表單看起來已生效 */
  if (PROXIABLE_TYPES.has(form.type)) body.proxied = Boolean(form.proxied);
  const comment = (form.comment ?? "").trim();
  if (isEdit || comment) body.comment = comment;
  if (PRIORITY_TYPES.has(form.type)) {
    const raw = String(form.priority ?? "").trim();
    const priority = raw === "" ? NaN : Number(raw);
    body.priority = Number.isInteger(priority) && priority >= 0 && priority <= 65535 ? priority : DEFAULT_MX_PRIORITY;
  }
  return body;
}

/**
 * Zone 清單重新載入後的選取：原本選的 zone 還在就換成新物件（沿用同一個 id），
 * 不在了（例如換了另一個帳號的 Token）就改選第一個，避免畫面停在舊帳號的紀錄。
 */
export function pickSelectedZone(prev, items) {
  const kept = prev ? items.find((z) => z.id === prev.id) : undefined;
  return kept ?? items[0] ?? null;
}

function normalizeOptional(value) {
  return typeof value === "string" ? value.trim() || null : value ?? null;
}

/**
 * 連線設定表單 → API body。
 * - account_id 一律送出：後端未送時會把既有值清掉。
 * - 預設 DNS 目標是一對：只有改過其中一邊時才一併送出兩邊，
 *   沒改過就完全不送，讓後端保留目前的設定（例如另一位管理員剛改過的）。
 * - api_token 只在使用者填了新值時送。
 */
export function buildConfigBody(form, initial) {
  const body = { account_id: normalizeOptional(form.account_id) };
  if (form.api_token?.trim()) body.api_token = form.api_token.trim();
  const nextType = normalizeOptional(form.default_dns_target_type);
  const nextValue = normalizeOptional(form.default_dns_target_value);
  if (
    nextType !== normalizeOptional(initial?.default_dns_target_type) ||
    nextValue !== normalizeOptional(initial?.default_dns_target_value)
  ) {
    body.default_dns_target_type = nextType;
    body.default_dns_target_value = nextValue;
  }
  return body;
}

const EMPTY = Object.freeze([]);
/* 側欄的 zone 清單只取第一頁 50 個（與原本相同） */
const ZONE_PARAMS = Object.freeze({ per_page: 50 });

/* 兩個 Modal 共用的「取消／儲存」列；儲存鈕是 submit，交給外層 form 處理 */
function ModalActions({ loading, onClose }) {
  const { t } = useTranslation("system");
  return (
    <>
      <button type="button" className={styles.btnSecondary} onClick={onClose} disabled={loading}>
        {t("DomainPage.cancel")}
      </button>
      <button type="submit" className={styles.btnPrimary} disabled={loading}>
        {loading ? t("DomainPage.saving") : t("DomainPage.save")}
      </button>
    </>
  );
}

/* ── 供應商設定 Modal ───────────────────────────────────── */

function ConfigModal({ config, loading, closing = false, onClose, onSubmit }) {
  const { t } = useTranslation("system");
  /* 開窗時的初值快照：送出時只跟它比較有沒有改過預設 DNS 目標 */
  const [initialForm] = useState(() => ({
    account_id: config?.account_id ?? "",
    default_dns_target_type: config?.default_dns_target_type ?? "",
    default_dns_target_value: config?.default_dns_target_value ?? "",
  }));
  const [form, setForm] = useState({ ...initialForm, api_token: "" });

  function set(name, value) {
    setForm((prev) => ({ ...prev, [name]: value }));
  }

  function submit(e) {
    e.preventDefault();
    onSubmit(buildConfigBody(form, initialForm));
  }

  /* 外框（遮罩、標題列、Esc、焦點、捲動鎖）交給共用 Modal；儲存中 Esc／點遮罩／× 都不關 */
  return (
    <Modal
      as="form"
      onSubmit={submit}
      closing={closing}
      onClose={onClose}
      busy={loading}
      closeButton
      size="md"
      title={t("DomainPage.configModalTitle")}
      data-guide="domain-config-form"
      closeProps={{ "data-guide": "domain-modal-close" }}
      actions={<ModalActions loading={loading} onClose={onClose} />}
    >
      <label className={styles.field} data-guide="domain-config-credentials">
        <span>Account ID</span>
        <input
          value={form.account_id}
          onChange={(e) => set("account_id", e.target.value)}
          placeholder="Cloudflare Account ID"
        />
      </label>

      <label className={styles.field}>
        {/* 「去哪拿 Token」的連結放在欄位旁，需要時就在手邊 */}
        <span className={styles.labelRow}>
          <span>API Token{config?.has_api_token ? t("DomainPage.leaveBlankUnchanged") : " *"}</span>
          <a
            className={styles.fieldLink}
            href="https://dash.cloudflare.com/profile/api-tokens"
            target="_blank"
            rel="noreferrer"
          >
            {t("DomainPage.tokenGuideLink")}
            <MIcon name="open_in_new" size={13} />
          </a>
        </span>
        <PasswordInput
          value={form.api_token}
          onChange={(e) => set("api_token", e.target.value)}
          placeholder={config?.has_api_token ? t("DomainPage.apiTokenSetPlaceholder") : t("DomainPage.apiTokenPastePlaceholder")}
          required={!config?.has_api_token}
        />
      </label>

      <div className={styles.fieldRow}>
        <label className={styles.field}>
          <span>{t("DomainPage.defaultDnsTargetType")}</span>
          <select
            value={form.default_dns_target_type}
            onChange={(e) => set("default_dns_target_type", e.target.value)}
          >
            <option value="">{t("DomainPage.notSet")}</option>
            <option value="A">{t("DomainPage.dnsTypeA")}</option>
            <option value="CNAME">{t("DomainPage.dnsTypeCname")}</option>
          </select>
        </label>
        <label className={styles.field}>
          <span>{t("DomainPage.defaultDnsTargetValue")}</span>
          <input
            value={form.default_dns_target_value}
            onChange={(e) => set("default_dns_target_value", e.target.value)}
            placeholder={t("DomainPage.dnsTargetValuePlaceholder")}
          />
        </label>
      </div>
    </Modal>
  );
}

/* ── DNS record 編輯 Modal ─────────────────────────────── */

function RecordModal({ record, zoneName, loading, closing = false, onClose, onSubmit }) {
  const { t } = useTranslation("system");
  const isEdit = Boolean(record);
  const [form, setForm] = useState({
    type: record?.type ?? "A",
    name: record?.name ?? "",
    content: record?.content ?? "",
    ttl: record?.ttl ?? 1,
    proxied: record?.proxied ?? false,
    comment: record?.comment ?? "",
    priority: record?.priority ?? DEFAULT_MX_PRIORITY,
  });

  function set(name, value) {
    setForm((prev) => ({ ...prev, [name]: value }));
  }

  function submit(e) {
    e.preventDefault();
    onSubmit(buildRecordBody(form, isEdit));
  }

  /* 經代理且在 zone 底下兩層以上：免費憑證涵蓋不到，只提醒（學校可能買了進階憑證） */
  const deepSubdomain = form.proxied && PROXIABLE_TYPES.has(form.type) && beyondUniversalSsl(form.name, zoneName);

  return (
    <Modal
      as="form"
      onSubmit={submit}
      closing={closing}
      onClose={onClose}
      busy={loading}
      closeButton
      size="md"
      title={isEdit ? t("DomainPage.recordModalEditTitle") : t("DomainPage.recordModalCreateTitle")}
      description={t("DomainPage.ttlHint")}
      data-guide="domain-record-form"
      closeProps={{ "data-guide": "domain-modal-close" }}
      actions={<ModalActions loading={loading} onClose={onClose} />}
    >
      <div className={styles.fieldRow}>
        <label className={styles.field}>
          <span>{t("DomainPage.recordType")}</span>
          <select value={form.type} onChange={(e) => set("type", e.target.value)}>
            {recordTypeOptions(record?.type).map((type) => (
              <option key={type} value={type}>{type}</option>
            ))}
          </select>
        </label>
        <label className={styles.field}>
          <span>TTL</span>
          <input
            type="number"
            min={1}
            value={form.ttl}
            onChange={(e) => set("ttl", e.target.value)}
          />
        </label>
      </div>

      <label className={styles.field}>
        <span>{t("DomainPage.recordName")}</span>
        <input
          value={form.name}
          onChange={(e) => set("name", e.target.value)}
          placeholder={t("DomainPage.recordNamePlaceholder")}
          required
        />
      </label>

      <label className={styles.field}>
        <span>{t("DomainPage.recordContent")}</span>
        <input
          value={form.content}
          onChange={(e) => set("content", e.target.value)}
          placeholder={t("DomainPage.recordContentPlaceholder")}
          required
        />
      </label>

      {PRIORITY_TYPES.has(form.type) && (
        <label className={styles.field}>
          <span>{t("DomainPage.recordPriority")}</span>
          <input
            type="number"
            min={0}
            max={65535}
            step={1}
            value={form.priority}
            onChange={(e) => set("priority", e.target.value)}
            required
          />
        </label>
      )}

      <label className={styles.field}>
        <span>{t("DomainPage.recordComment")}</span>
        <input
          value={form.comment}
          onChange={(e) => set("comment", e.target.value)}
          placeholder={t("DomainPage.optional")}
        />
      </label>

      {/* 只有可代理的類型才顯示：TXT／MX／NS 等類型後端不會採用這個選項 */}
      {PROXIABLE_TYPES.has(form.type) && (
        <label className={styles.checkRow}>
          <input
            type="checkbox"
            checked={form.proxied}
            onChange={(e) => set("proxied", e.target.checked)}
          />
          <span>{t("DomainPage.proxiedLabel")}</span>
        </label>
      )}

      {deepSubdomain && (
        <p className={styles.deepSubdomainNote}>
          <MIcon name="warning" size={16} />
          <span>
            {t("CloudflareSsl.deepSubdomainHint", {
              name: `${relativeToZone(form.name, zoneName)}.${zoneName}`,
              zone: zoneName,
            })}
          </span>
        </p>
      )}
    </Modal>
  );
}

/* ── 主頁 ───────────────────────────────────────────────── */

export default function DomainPage() {
  const { t } = useTranslation("system");
  const toast = useToast();
  const confirm = useConfirm();
  /* 使用者點選的 zone id；實際選取由 pickSelectedZone 對照目前清單算出（不在了就改選第一個） */
  const [selectedZoneId, setSelectedZoneId] = useState(null);
  const [testing, setTesting] = useState(false);
  const [saving, setSaving] = useState(false);
  /* 預設 DNS 目標改過之後仍指向舊目標的受管紀錄筆數；-1 代表無法確認。
     只在存檔回應帶筆數時顯示，重新套用成功或全數套用完就清掉 */
  const [staleDnsPrompt, setStaleDnsPrompt] = useState(null);
  const [reapplying, setReapplying] = useState(false);
  /* 開連線設定前重抓設定中的狀態：等待期間停用按鈕，避免重複觸發或誤以為沒反應 */
  const [openingConfig, setOpeningConfig] = useState(false);
  /* 輸入框的字與按 Enter 送出、實際拿去查詢的關鍵字，都記下是哪個 zone 的：
     換 zone（點選，或原本的 zone 在重新載入後不見了）時兩者自動變回空字串 */
  const [searchDraft, setSearchDraft] = useState({ zoneId: null, text: "" });
  const [submittedSearch, setSubmittedSearch] = useState({ zoneId: null, text: "" });
  const [modal, setModal] = useState(null); // { kind: "config", seq } | { kind: "record", record?, seq }
  const modalPresence = useDialogPresence(modal);
  const cloudflareCache = useCloudflareCacheUpdater();
  const queryClient = useQueryClient();
  /* 每次開啟紀錄對話框給一個遞增序號當 key：關閉的離場動畫還沒播完就再開另一筆時，
     presence 會沿用同一個元件實例，表單就殘留前一筆的內容 */
  const recordModalSeq = useRef(0);
  /* 連線設定同理：序號只在重抓成功、開窗時才遞增，ConfigModal 以它當 key，
     關閉動畫還沒播完就重開時才會以重抓後的設定重新初始化 */
  const configModalSeq = useRef(0);

  /* 連線設定、zone 清單、DNS 紀錄走 TanStack Query；原本只在進頁與操作後重抓，不背景輪詢 */
  const configQuery = useCloudflareConfigQuery();
  const config = configQuery.data ?? null;
  const isConfigured = config?.is_configured;
  /* 讀取失敗（沒資料就失敗）要和「成功讀到、但 is_configured 為 false」分開：
     前者顯示錯誤與重試，不要把讀不到的設定誤當成尚未連線、讓人用空表單覆寫既有設定 */
  const configView = useQueryView(configQuery);
  const configLoadError = configView.error;
  /* 有快取時重抓失敗也要提示（例如開窗前重抓、或測試連線後的重抓）；錯誤畫面仍用 configView.error */
  const configLoadFailureMessage = useLoadFailureMessage(
    configQuery,
    t("DomainPage.toastLoadConfigFailed"),
  );
  useEffect(() => {
    if (configLoadFailureMessage) toast.error(configLoadFailureMessage);
  }, [configLoadFailureMessage, toast]);

  const zonesQuery = useCloudflareZonesQuery(ZONE_PARAMS);
  const zones = zonesQuery.data?.items ?? EMPTY;
  const zonesView = useQueryView(zonesQuery);
  const loadingZones = zonesView.loading;
  const zonesError = zonesQuery.error;
  useEffect(() => {
    /* 只有尚未設定連線時才不提示；已設定卻讀不到 zone（例如 Token 失效也會回 400）
       必須顯示錯誤，否則畫面看起來像 zone 全部消失 */
    if (zonesError && isConfigured) toast.error(zonesError?.message ?? t("DomainPage.toastLoadZonesFailed"));
  }, [zonesError, isConfigured, toast, t]);
  const selectedZone = pickSelectedZone(selectedZoneId == null ? null : { id: selectedZoneId }, zones);
  const currentZoneId = selectedZone?.id ?? null;
  /* 刪除請求進行中使用者可能已經換 zone：完成時用 ref 判斷目前還在同一個 zone 才更新關鍵字 */
  const currentZoneIdRef = useRef(currentZoneId);
  useEffect(() => {
    currentZoneIdRef.current = currentZoneId;
  }, [currentZoneId]);
  /* 非同步操作完成時要讀「完成當下」的輸入框與視窗狀態，closure 裡的 state 已經過時 */
  const searchDraftRef = useRef(searchDraft);
  useEffect(() => {
    searchDraftRef.current = searchDraft;
  }, [searchDraft]);
  const modalRef = useRef(modal);
  useEffect(() => {
    modalRef.current = modal;
  }, [modal]);
  const search = searchDraft.zoneId === currentZoneId ? searchDraft.text : "";
  const recordKeyword = submittedSearch.zoneId === currentZoneId ? submittedSearch.text : "";
  const setSearch = (text) => setSearchDraft({ zoneId: currentZoneId, text });
  const setRecordKeyword = (text) => setSubmittedSearch({ zoneId: currentZoneId, text });

  /* 每個 zone＋關鍵字一份快取，畫面只看目前那組：快速切換 zone 時，較晚回來的舊 zone 回應
     只會寫進舊 zone 的快取，蓋不掉目前 zone 的紀錄（否則編輯／刪除會拿 A 的 record id 打到 B 的 zone） */
  const recordsQuery = useCloudflareDnsRecordsQuery(selectedZone?.id, {
    per_page: 100,
    search: recordKeyword || undefined,
  });
  const records = recordsQuery.data?.items ?? EMPTY;
  const recordsView = useQueryView(recordsQuery);
  const loadingRecords = recordsView.loading;
  const recordsError = recordsQuery.error;
  useEffect(() => {
    if (recordsError) toast.error(recordsError?.message ?? t("DomainPage.toastLoadRecordsFailed"));
  }, [recordsError, toast, t]);

  /* 換 zone 時清掉搜尋框與關鍵字（A → B → A 也不會把 A 先前打的字帶回來）；點同一個 zone 不動 */
  function selectZone(zone) {
    if (zone.id === currentZoneId) return;
    setSelectedZoneId(zone.id);
    setSearchDraft({ zoneId: zone.id, text: "" });
    setSubmittedSearch({ zoneId: zone.id, text: "" });
  }

  function openRecordModal(record) {
    recordModalSeq.current += 1;
    setModal({ kind: "record", record, seq: recordModalSeq.current });
  }

  /* 按 Enter：關鍵字沒變就重抓，變了換 key 自然會抓 */
  function submitSearch() {
    if (search === recordKeyword) recordsQuery.refetch();
    else setRecordKeyword(search);
  }

  /* 新增／修改／刪除後：用完成當下輸入框的字重查，並把該 zone 其他關鍵字的快取一起標成過期。
     完成時若已經換到別個 zone，就不要把舊 zone 的關鍵字寫回去覆蓋新 zone 已送出的搜尋；
     同一個 zone 內若使用者已改關鍵字並按 Enter，也要用新的字，不要寫回操作開始時的舊字 */
  function refreshRecords(zoneId) {
    if (currentZoneIdRef.current === zoneId) {
      const draft = searchDraftRef.current;
      setSubmittedSearch({ zoneId, text: draft.zoneId === zoneId ? draft.text : "" });
    }
    cloudflareCache.invalidateDnsRecords(zoneId);
  }

  /* 開連線設定前先重抓設定，避免用進頁時的舊快取填表單、把別人改過的值寫回去。
     重抓失敗就不要開窗：以舊快取填表單、存檔時可能把別人改過的值寫回去。
     失敗的提示由載入失敗提示處理，這裡只負責不開窗；序號只在重抓成功後才遞增。
     等待期間若已開了其他視窗（例如 DNS 紀錄），重抓完成後不要把連線設定蓋上去 */
  async function openConfigModal() {
    if (openingConfig || modalRef.current) return;
    setOpeningConfig(true);
    try {
      const result = await configQuery.refetch();
      if (result?.isError) return;
      if (result?.data === undefined && configQuery.data === undefined) return;
      if (modalRef.current) return;
      configModalSeq.current += 1;
      setModal({ kind: "config", seq: configModalSeq.current });
    } finally {
      setOpeningConfig(false);
    }
  }

  async function handleSaveConfig(body) {
    setSaving(true);
    const previousZoneId = currentZoneId;
    try {
      const updated = await CloudflareService.updateConfig(body);
      cloudflareCache.setConfig(updated);
      toast.success(t("DomainPage.toastConfigSaved"));
      setModal(null);
      if ("default_dns_target_type" in body || "default_dns_target_value" in body) {
        if (updated?.has_default_dns_target === false) {
          /* 預設目標被清空時沒有新目標可以重新套用：不要提示，否則按了只會
             得到「請先設定預設 DNS 目標」的錯誤；順便清掉先前的提示 */
          setStaleDnsPrompt(null);
        } else {
          /* 預設目標改了既有紀錄不會自動跟著改：存檔回應帶筆數就提示，
             回應拿不到筆數（null）時也要提示，因為可能有紀錄還指向舊目標 */
          setStaleDnsPrompt(
            updated?.stale_dns_record_count == null
              ? -1
              : updated.stale_dns_record_count > 0
                ? updated.stale_dns_record_count
                : null,
          );
        }
      }
      /* 換了 Token 可能是另一個帳號：先等 zone 清單用新 Token 重抓完，選取才會跟著
         換到新帳號的 zone；在此之前不要讓紀錄失效，否則舊 zone id 會用新 Token 重抓
         並跳出權限錯誤。舊 zone 不在新清單裡時，把它的紀錄快取整個移除，之後的全域
         失效不會再把它抓回來；zone 清單重抓失敗時也不讓紀錄失效，錯誤由 zone 面板處理 */
      let refreshedZones = null;
      try {
        refreshedZones = await zonesView.retry();
      } catch {
        refreshedZones = null;
      }
      if (refreshedZones && !refreshedZones.isError) {
        const newZoneIds = new Set((refreshedZones.data?.items ?? []).map((zone) => zone.id));
        if (previousZoneId && !newZoneIds.has(previousZoneId)) {
          queryClient.removeQueries({ queryKey: ["cloudflare", "dnsRecords", String(previousZoneId)] });
        }
        cloudflareCache.invalidateDnsRecords();
      }
    } catch (err) {
      toast.error(err?.message ?? t("DomainPage.toastSaveConfigFailed"));
    } finally {
      setSaving(false);
    }
  }

  async function handleReapplyDns() {
    setReapplying(true);
    try {
      const result = await apiPost("/api/v1/cloudflare/config/reapply-dns", {});
      if ((result?.failed_count ?? 0) > 0) {
        setStaleDnsPrompt(result.failed_count);
        toast.error(
          t("DomainPage.toastReapplyDnsPartial", {
            updated: result.updated_count ?? 0,
            failed: result.failed_count,
          }),
        );
      } else {
        setStaleDnsPrompt(null);
        toast.success(
          t("DomainPage.toastReapplyDnsSuccess", { count: result?.updated_count ?? 0 }),
        );
        cloudflareCache.invalidateDnsRecords();
      }
    } catch (err) {
      toast.error(err?.message ?? t("DomainPage.toastReapplyDnsFailed"));
    } finally {
      setReapplying(false);
    }
  }

  async function handleTest() {
    setTesting(true);
    try {
      const res = await CloudflareService.testConfig();
      if (res.success) toast.success(res.message || t("DomainPage.toastConnectSuccess"));
      else toast.error(res.message || t("DomainPage.toastConnectFailed"));
      configQuery.refetch();
    } catch (err) {
      toast.error(err?.message ?? t("DomainPage.toastConnectTestFailed"));
    } finally {
      setTesting(false);
    }
  }

  async function handleSaveRecord(body) {
    if (!selectedZone) return;
    const zoneId = selectedZone.id;
    setSaving(true);
    try {
      if (modal?.record) {
        await CloudflareService.updateDnsRecord(zoneId, modal.record.id, body);
        toast.success(t("DomainPage.toastRecordUpdated"));
      } else {
        await CloudflareService.createDnsRecord(zoneId, body);
        toast.success(t("DomainPage.toastRecordCreated"));
      }
      setModal(null);
      refreshRecords(zoneId);
    } catch (err) {
      toast.error(err?.message ?? t("DomainPage.toastSaveRecordFailed"));
    } finally {
      setSaving(false);
    }
  }

  /* 刪除 DNS 紀錄：共用確認框；送出中 saving 擋住重複點擊 */
  async function handleDeleteRecord(record) {
    if (!selectedZone || !record || saving) return;
    const zoneId = selectedZone.id;
    const ok = await confirm({
      title: t("DomainPage.deleteRecordTitle"),
      message: t("DomainPage.deleteRecordConfirm", { name: record.name, type: record.type }),
      confirmText: t("DomainPage.delete"),
      cancelText: t("DomainPage.cancel"),
      danger: true,
    });
    if (!ok) return;
    setSaving(true);
    try {
      await CloudflareService.deleteDnsRecord(zoneId, record.id);
      toast.success(t("DomainPage.toastRecordDeleted"));
      refreshRecords(zoneId);
    } catch (err) {
      toast.error(err?.message ?? t("DomainPage.toastDeleteFailed"));
    } finally {
      setSaving(false);
    }
  }

  const accountId = config?.account_id;
  const verifiedAt = config?.last_verified_at;
  /* 32 字元的 Account ID 只留頭尾，完整值與精確時間放滑過提示（連線設定裡也看得到） */
  const statusMeta = [
    accountId && `${t("DomainPage.accountLabel")}${accountId.length > 12 ? `${accountId.slice(0, 4)}…${accountId.slice(-4)}` : accountId}`,
    verifiedAt && `${t("DomainPage.lastVerifiedLabel")}${formatShortDateTime(verifiedAt)}`,
  ].filter(Boolean).join(" · ");
  const statusTitle = [
    accountId && `${t("DomainPage.accountLabel")}${accountId}`,
    verifiedAt && `${t("DomainPage.lastVerifiedLabel")}${formatDateTime(verifiedAt)}`,
  ].filter(Boolean).join("\n");

  return (
    <div className={styles.page}>
      <PageHeader title={t("DomainPage.pageTitle")}>
        <div className={styles.headerActions} data-guide="domain-connect">
          {/* noopener,noreferrer：新分頁不能透過 window.opener 反向操作本站 */}
          <button
            type="button"
            className={styles.btnSecondary}
            onClick={() => window.open("https://dash.cloudflare.com", "_blank", "noopener,noreferrer")}
          >
            <MIcon name="open_in_new" size={16} />
            Cloudflare Dashboard
          </button>
          <button type="button" className={styles.btnSecondary} onClick={handleTest} disabled={testing || !isConfigured}>
            <MIcon name="wifi_tethering" size={16} />
            {testing ? t("DomainPage.testing") : t("DomainPage.testConnection")}
          </button>
          {/* 已連線才在頁首放「連線設定」；還沒連線時下方空狀態那顆就是入口（導覽也改點它） */}
          {isConfigured && (
            <button type="button" className={styles.btnPrimary} onClick={openConfigModal} disabled={openingConfig} data-guide="domain-settings-open">
              <MIcon name="settings" size={16} />
              {t("DomainPage.connectionSettings")}
            </button>
          )}
        </div>
      </PageHeader>

      {config && (
        <div className={styles.statusRow}>
          <div className={styles.connStatus} title={statusTitle || undefined} data-guide="domain-status">
            <span className={`${styles.badge} ${isConfigured ? styles.badge_success : styles.badge_danger}`}>
              <MIcon name={isConfigured ? "check_circle" : "error"} size={13} />
              {isConfigured ? t("DomainPage.connected") : t("DomainPage.notSet")}
            </span>
            {statusMeta && <span className={styles.connMeta}>{statusMeta}</span>}
          </div>
        </div>
      )}

      {staleDnsPrompt !== null && (
        <div className={styles.deepSubdomainNote}>
          <MIcon name="warning" size={16} />
          <span>
            {staleDnsPrompt === -1
              ? t("DomainPage.staleDnsRecordsUnknownNotice")
              : t("DomainPage.staleDnsRecordsNotice", { count: staleDnsPrompt })}
          </span>
          <button type="button" className={styles.btnSecondary} onClick={handleReapplyDns} disabled={reapplying}>
            {reapplying ? t("DomainPage.reapplyingDns") : t("DomainPage.reapplyDns")}
          </button>
        </div>
      )}

      {configLoadError ? (
        <EmptyState
          icon="error"
          title={configLoadError?.message ?? t("DomainPage.toastLoadConfigFailed")}
          action={<button type="button" className={styles.btnSecondary} onClick={() => configView.retry()}><MIcon name="refresh" size={16} />{t("Error.retry", { ns: "common" })}</button>}
        />
      ) : !isConfigured && config && !loadingZones ? (
        <EmptyState
          icon="domain"
          title={t("DomainPage.emptyNotConnected")}
          action={<button type="button" className={styles.btnPrimary} onClick={openConfigModal} disabled={openingConfig} data-guide="domain-settings-open"><MIcon name="settings" size={16} />{t("DomainPage.connectionSettings")}</button>}
        />
      ) : (
        <div className={styles.workbench}>
          {/* Zone 側欄 */}
          <div className={styles.zonePanel} data-guide="domain-zones">
            <h2 className={styles.panelTitle}>{t("DomainPage.zonesTitle", { count: zones.length })}</h2>
            {loadingZones ? (
              <LoadingState />
            ) : zonesView.error ? (
              <>
                <p className={styles.panelEmpty}>{zonesView.error?.message ?? t("DomainPage.toastLoadZonesFailed")}</p>
                <button type="button" className={styles.btnSecondary} onClick={() => zonesView.retry()}><MIcon name="refresh" size={16} />{t("Error.retry", { ns: "common" })}</button>
              </>
            ) : zones.length === 0 ? (
              <p className={styles.panelEmpty}>{t("DomainPage.noZonesFound")}</p>
            ) : (
              <div className={styles.zoneList}>
                {zones.map((zone) => (
                  <button
                    key={zone.id}
                    type="button"
                    className={selectedZone?.id === zone.id ? styles.zoneItemActive : styles.zoneItem}
                    onClick={() => selectZone(zone)}
                  >
                    <span className={styles.zoneName}>{zone.name}</span>
                    <span className={`${styles.badge} ${zone.status === "active" ? styles.badge_success : styles.badge_muted}`}>
                      {zone.status}
                    </span>
                  </button>
                ))}
              </div>
            )}
          </div>

          {/* DNS record 主區 */}
          <div className={styles.recordPanel}>
            <div className={styles.recordToolbar} data-guide="domain-records">
              <div className={styles.searchBox}>
                <MIcon name="search" size={16} />
                <input
                  value={search}
                  onChange={(e) => setSearch(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && selectedZone) submitSearch();
                  }}
                  placeholder={t("DomainPage.recordSearchPlaceholder")}
                  disabled={!selectedZone}
                />
              </div>
              <button
                type="button"
                className={styles.btnPrimary}
                onClick={() => openRecordModal()}
                disabled={!selectedZone}
                data-guide="domain-record-open"
              >
                <MIcon name="add" size={16} />
                {t("DomainPage.addRecord")}
              </button>
            </div>

            {!selectedZone ? (
              <p className={styles.panelEmpty}>{t("DomainPage.selectZoneFirst")}</p>
            ) : loadingRecords ? (
              <LoadingState text={t("DomainPage.loadingRecords")} />
            ) : recordsView.error ? (
              <>
                <p className={styles.panelEmpty}>{recordsView.error?.message ?? t("DomainPage.toastLoadRecordsFailed")}</p>
                <button type="button" className={styles.btnSecondary} onClick={() => recordsView.retry()}><MIcon name="refresh" size={16} />{t("Error.retry", { ns: "common" })}</button>
              </>
            ) : records.length === 0 ? (
              <p className={styles.panelEmpty}>{t("DomainPage.noRecordsInZone")}</p>
            ) : (
              <div className={styles.list}>
                {records.map((r) => (
                  <div key={r.id} className={styles.row}>
                    <div className={styles.rowIcon}>
                      <MIcon name="dns" size={20} />
                    </div>
                    <div className={styles.rowMain}>
                      <span className={styles.rowName} title={r.name}>{r.name}</span>
                      {(() => {
                        const meta = `${r.type} · ${r.content} · TTL ${r.ttl === 1 ? "Auto" : r.ttl}${r.comment ? ` · ${r.comment}` : ""}`;
                        return <span className={styles.rowMeta} title={meta}>{meta}</span>;
                      })()}
                    </div>
                    {/* 一眼分出哪些紀錄是本系統的對外網址建的、哪些是外部自己加的 */}
                    <span
                      className={`${styles.badge} ${r.managed_by_system ? styles.badge_success : styles.badge_muted}`}
                      title={r.managed_by_system
                        ? t("DomainPage.managedBySystemHint", { vmid: r.managed_vmid ?? "-" })
                        : t("DomainPage.externalRecordHint")}
                    >
                      <MIcon name={r.managed_by_system ? "verified" : "public"} size={12} />
                      {r.managed_by_system
                        ? t("DomainPage.managedBySystem", { vmid: r.managed_vmid ?? "-" })
                        : t("DomainPage.externalRecord")}
                    </span>
                    {r.proxied != null && (
                      <span className={`${styles.badge} ${r.proxied ? styles.badge_info : styles.badge_muted}`}>
                        {r.proxied ? "Proxied" : "DNS only"}
                      </span>
                    )}
                    <div className={styles.rowActions}>
                      <button
                        type="button"
                        className={styles.actionBtn}
                        title={t("DomainPage.edit")}
                        onClick={() => openRecordModal(r)}
                      >
                        <MIcon name="edit" size={16} />
                      </button>
                      <button
                        type="button"
                        className={styles.actionBtnDanger}
                        title={t("DomainPage.delete")}
                        disabled={saving}
                        onClick={() => handleDeleteRecord(r)}
                      >
                        <MIcon name="delete" size={16} />
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {modalPresence.item?.kind === "config" && (
        <ConfigModal
          key={modalPresence.item.seq}
          config={config}
          loading={saving}
          closing={modalPresence.closing}
          onClose={() => setModal(null)}
          onSubmit={handleSaveConfig}
        />
      )}
      {modalPresence.item?.kind === "record" && (
        <RecordModal
          key={modalPresence.item.seq}
          record={modalPresence.item.record}
          zoneName={selectedZone?.name ?? ""}
          loading={saving}
          closing={modalPresence.closing}
          onClose={() => setModal(null)}
          onSubmit={handleSaveRecord}
        />
      )}
    </div>
  );
}
