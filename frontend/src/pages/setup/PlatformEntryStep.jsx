/**
 * 初始化精靈步驟：平台入口（可略過）。
 *
 * 讓 SkyLab 主系統自己也經 Gateway 的 nginx 對外。要先完成 Gateway 步驟；
 * 表單驗證與送出內容和閘道頁的「平台入口」分頁共用（platformEntryForm.js）。
 * 系統不簽發 HTTPS 憑證：要開 HTTPS 而 Gateway 還沒設定憑證時，在這裡順便填
 * 管理員自備的憑證／私鑰路徑（之後在閘道頁「HTTPS 憑證」分頁管理）。
 * 目前的設定走 TanStack Query（queries/setup.js）。
 */

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../../components/MIcon";
import { LoadingSpinner } from "../../components/LoadingState/LoadingState";
import { useQueryView } from "../../hooks/useQueryLoadState";
import { useToast } from "../../hooks/useToast";
import { useSetupCacheUpdater, useSetupPlatformEntryQuery } from "../../queries/setup";
import { SetupService } from "../../services/setup";
import {
  SUGGESTED_CERT_PATH,
  SUGGESTED_KEY_PATH,
  toCertificatePayload,
  validateCertificateForm,
} from "../system/gateway/certificateForm";
import {
  isPlatformFormDirty,
  isValidUpstreamHost,
  toPlatformForm,
  toPlatformPayload,
  toUpstreamTarget,
  validatePlatformForm,
} from "../system/gateway/platformEntryForm";
import { Notice } from "./wizardParts";
import styles from "./SetupPage.module.scss";

const IPV4_PATTERN = /^(\d{1,3}\.){3}\d{1,3}$/;

const APPLIED_GATEWAY_HOST_STORAGE_KEY = "skylab:setup:platform-entry:applied-gateway-host";

/* 平台入口最後一次成功套用到的 Gateway 主機。
 * 後端回傳的設定沒有記錄套用時的 Gateway 主機，所以只有在精靈裡記住
 * 才能判斷 Gateway 主機換過之後，設定還沒套用到目前這台：未定義代表
 * 還沒看過已啟用的設定，第一次看到就以目前的主機當基準。成功套用時
 * 另外寫進 sessionStorage，重新整理精靈後基準還在；讀寫失敗時退回
 * 只靠模組變數（重新整理後會重新以目前主機當基準）。 */
let appliedGatewayHost;
try {
  appliedGatewayHost = sessionStorage.getItem(APPLIED_GATEWAY_HOST_STORAGE_KEY) || undefined;
} catch {
  appliedGatewayHost = undefined;
}

function rememberAppliedGatewayHost(host) {
  if (!host) return;
  appliedGatewayHost = host;
  try {
    sessionStorage.setItem(APPLIED_GATEWAY_HOST_STORAGE_KEY, host);
  } catch {
    /* 儲存不可用時只靠模組變數 */
  }
}

/** 還沒填過上游時的預設值：管理員現在就是直接連著部署機在跑精靈，
 *  網址列是 IP 的話，那個位址多半就是 Gateway 要轉送的目標 */
function withDetectedUpstream(form) {
  if (form.upstream_host) return form;
  const { hostname, port, protocol } = window.location;
  // 127.x 是管理員自己這台的 loopback，Gateway 連不到，不拿來當預設值
  if (!IPV4_PATTERN.test(hostname) || hostname.startsWith("127.") || !isValidUpstreamHost(hostname)) return form;
  return {
    ...form,
    upstream_host: hostname,
    upstream_port: port || (protocol === "https:" ? "443" : "80"),
  };
}

export default function PlatformEntryStep({ gatewayReady, onSaved, onSkip, onBack, onNext }) {
  const { t } = useTranslation("login");
  /* 欄位名稱與錯誤訊息沿用閘道頁那一份，兩邊用語才會一致 */
  const { t: ts } = useTranslation("system");
  const toast = useToast();
  const setupCache = useSetupCacheUpdater();
  /* 使用者改過的欄位；沒改過（null）就照目前的設定顯示 */
  const [formDraft, setFormDraft] = useState(null);
  const [cert, setCert] = useState({ ssl_certificate_path: "", ssl_certificate_key_path: "" });
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  /* 憑證已設定時，點了「改用其他憑證」才顯示路徑欄位並在送出時帶上新路徑 */
  const [editingCertificate, setEditingCertificate] = useState(false);
  /* 卸載後不再寫入元件內的 state：存檔期間點步驟列離開時，
   * 請求仍會跑完，成功仍要回報給父層記下結果（父層只在還停在
   * 這一步時才前進），錯誤也要能用 toast 看到 */
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const entryQuery = useSetupPlatformEntryQuery({ enabled: gatewayReady });
  const config = entryQuery.data ?? null;
  /* 第一次看到已啟用的設定時，記下當時的主機當作套用的基準 */
  useEffect(() => {
    if (config?.enabled && appliedGatewayHost === undefined && config.gateway_host) {
      appliedGatewayHost = config.gateway_host;
    }
  }, [config]);
  const { loading, error: loadError } = useQueryView(entryQuery);
  const loadErrorText = loadError ? (loadError.message ?? t("SetupPage.platformLoadFailed")) : "";
  // 精靈裡存檔就是要啟用，不提供「存成草稿」
  const loadedForm = config ? withDetectedUpstream({ ...toPlatformForm(config), enabled: true }) : null;
  const form = formDraft ?? loadedForm;

  function setField(name, value) {
    setFormDraft((prev) => ({ ...(prev ?? loadedForm), [name]: value }));
    if (name === "upstream_host" || name === "upstream_port") setTestResult(null);
  }

  /* 取消更換憑證：回到已設定的憑證，不送出剛填的路徑 */
  function cancelCertificateChange() {
    setEditingCertificate(false);
    setCert({ ssl_certificate_path: "", ssl_certificate_key_path: "" });
    setError("");
  }

  async function handleTest() {
    const target = toUpstreamTarget(form);
    if (!target) return;
    setError("");
    setTesting(true);
    try {
      const result = await SetupService.testPlatformEntryUpstream(target);
      if (mountedRef.current) setTestResult(result);
    } catch (err) {
      if (mountedRef.current) {
        setTestResult({ reachable: false, detail: err?.message ?? ts("GatewayPage.platformTestFailed") });
      }
    } finally {
      if (mountedRef.current) setTesting(false);
    }
  }

  async function handleSubmit(e) {
    e.preventDefault();
    setError("");
    const formError = validatePlatformForm(form);
    if (formError) {
      setError(ts(`GatewayPage.${formError}`));
      return;
    }
    const needsCert = form.enable_https && (!config.certificate_configured || editingCertificate);
    if (needsCert) {
      const certPayload = toCertificatePayload(cert);
      if (!certPayload.ssl_certificate_path || !certPayload.ssl_certificate_key_path) {
        setError(t("SetupPage.platformErrorCertificate"));
        return;
      }
      const certError = validateCertificateForm(cert);
      if (certError) {
        setError(ts(`GatewayPage.${certError}`));
        return;
      }
    }
    setSaving(true);
    try {
      const payload = { ...toPlatformPayload(form), ...(needsCert ? toCertificatePayload(cert) : {}) };
      const result = await SetupService.savePlatformEntry(payload);
      /* 套用的 Gateway 主機以回傳值為準（沒有就用送出時的目前主機） */
      rememberAppliedGatewayHost(result?.gateway_host || config.gateway_host);
      /* 快取與提示不受卸載影響：使用者中途換步驟，回來時仍看得到最新設定 */
      setupCache.setPlatformEntry(result);
      toast.success(t("SetupPage.platformSaved"));
      if (mountedRef.current) {
        // 表單留著剛送出的內容（不改回伺服器整理過的值），只換掉比對用的設定
        setFormDraft(form);
        setEditingCertificate(false);
        setCert({ ssl_certificate_path: "", ssl_certificate_key_path: "" });
      }
      /* 成功回報不受卸載影響：父層要記下結果，好讓摘要與步驟打勾
       * 跟得上實際已啟用的設定；是否前進由父層依目前步驟決定 */
      onSaved(result);
    } catch (err) {
      const message = err?.message ?? t("SetupPage.platformSaveFailed");
      /* toast 讓離開這一步之後也看得到錯誤；還在這一步時內聯錯誤也留著 */
      toast.error(message);
      if (mountedRef.current) setError(message);
    } finally {
      if (mountedRef.current) setSaving(false);
    }
  }

  if (!gatewayReady) {
    return (
      <section className={styles.section}>
        <h2 className={styles.sectionTitle}>{t("SetupPage.platformTitle")}</h2>
        <Notice>{t("SetupPage.platformNeedsGateway")}</Notice>
        <div className={styles.actions}>
          <button type="button" className={styles.btnSecondary} onClick={onBack}>
            <MIcon name="arrow_back" size={18} />
            {t("SetupPage.back")}
          </button>
          <button type="button" className={styles.btnPrimary} onClick={onSkip}>
            {t("SetupPage.next")}
            <MIcon name="arrow_forward" size={18} />
          </button>
        </div>
      </section>
    );
  }

  /* 沒有設定可比對時（讀不到，或換身分清快取後重讀失敗）一律停在這裡，草稿留著 */
  if (loading || !form || !config) {
    return (
      <section className={styles.section}>
        <h2 className={styles.sectionTitle}>{t("SetupPage.platformTitle")}</h2>
        {loading
          ? <div className={styles.center} role="status" aria-label={ts("GatewayPage.platformLoading")}><LoadingSpinner size={32} /></div>
          : <p className={styles.error}>{loadErrorText}</p>}
        <div className={styles.actions}>
          <button type="button" className={styles.btnSecondary} onClick={onBack}>
            <MIcon name="arrow_back" size={18} />
            {t("SetupPage.back")}
          </button>
          <button type="button" className={styles.btnSecondary} onClick={onSkip}>
            {t("SetupPage.skip")}
          </button>
        </div>
      </section>
    );
  }

  const busy = saving || testing;
  /* Gateway 主機在這次精靈裡換過：舊主機上的套用不算，目前這台還沒收到設定 */
  const gatewayChanged = Boolean(
    config.enabled
    && appliedGatewayHost !== undefined
    && config.gateway_host
    && appliedGatewayHost !== config.gateway_host,
  );
  const needsCert = form.enable_https && (!config.certificate_configured || editingCertificate);
  // 已經啟用、表單沒動過、沒在換憑證、且套用在目前這台 Gateway 上：這一步等於做完了，主要按鈕改成「下一步」
  const alreadyApplied = config.enabled
    && !isPlatformFormDirty(form, config)
    && !editingCertificate
    && !gatewayChanged;

  return (
    <form className={styles.section} onSubmit={handleSubmit}>
      <h2 className={styles.sectionTitle}>{t("SetupPage.platformTitle")}</h2>
      <p className={styles.sectionDesc}>{t("SetupPage.platformDesc")}</p>

      {alreadyApplied && (
        <Notice icon="check_circle" tone="success">
          {t("SetupPage.platformDoneNotice")} <code className={styles.code}>{config.domain}</code>
        </Notice>
      )}

      {gatewayChanged && !alreadyApplied && (
        <Notice icon="warning">
          {t("SetupPage.platformGatewayChangedNotice", { host: config.gateway_host })}
        </Notice>
      )}

      <div className={styles.formGrid}>
        <label className={`${styles.field} ${styles.fieldWide}`}>
          <span>{ts("GatewayPage.platformDomain")} *</span>
          <input
            value={form.domain}
            onChange={(e) => setField("domain", e.target.value)}
            placeholder="skylab.example.com"
            spellCheck={false}
            disabled={busy}
            required
          />
        </label>
        <label className={styles.field}>
          <span>{ts("GatewayPage.platformUpstreamHost")} *</span>
          <input
            value={form.upstream_host}
            onChange={(e) => setField("upstream_host", e.target.value)}
            placeholder="192.168.100.20"
            spellCheck={false}
            disabled={busy}
            required
          />
        </label>
        <label className={styles.field}>
          <span>{ts("GatewayPage.platformUpstreamPort")}</span>
          <input
            type="number"
            min={1}
            max={65535}
            value={form.upstream_port}
            onChange={(e) => setField("upstream_port", e.target.value)}
            disabled={busy}
          />
        </label>
      </div>

      <label className={styles.checkRow}>
        <input
          type="checkbox"
          checked={form.enable_https}
          onChange={(e) => setField("enable_https", e.target.checked)}
          disabled={busy}
        />
        <span>{ts("GatewayPage.platformHttps")}</span>
      </label>

      {/* 憑證已設定時仍可更換：例如路徑已存進去、但平台入口因涵蓋範圍失敗，
          重抓後 certificate_configured 會變 true，欄位不能就此消失 */}
      {form.enable_https && config.certificate_configured && !editingCertificate && (
        <div className={styles.testRow}>
          <button
            type="button"
            className={styles.btnSecondary}
            onClick={() => setEditingCertificate(true)}
            disabled={busy}
          >
            <MIcon name="edit" size={18} />
            {t("SetupPage.platformChangeCertificate")}
          </button>
        </div>
      )}

      {needsCert && (
        <div className={styles.formGrid}>
          <label className={`${styles.field} ${styles.fieldWide}`}>
            <span>{ts("GatewayPage.certPath")} *</span>
            <input
              value={cert.ssl_certificate_path}
              onChange={(e) => setCert((prev) => ({ ...prev, ssl_certificate_path: e.target.value }))}
              placeholder={SUGGESTED_CERT_PATH}
              spellCheck={false}
              disabled={busy}
            />
          </label>
          <label className={`${styles.field} ${styles.fieldWide}`}>
            <span>{ts("GatewayPage.certKeyPath")} *</span>
            <input
              value={cert.ssl_certificate_key_path}
              onChange={(e) => setCert((prev) => ({ ...prev, ssl_certificate_key_path: e.target.value }))}
              placeholder={SUGGESTED_KEY_PATH}
              spellCheck={false}
              disabled={busy}
            />
            <small className={styles.fieldHint}>{t("SetupPage.platformCertificateHint")}</small>
          </label>
        </div>
      )}

      {editingCertificate && (
        <div className={styles.testRow}>
          <button
            type="button"
            className={styles.btnSecondary}
            onClick={cancelCertificateChange}
            disabled={busy}
          >
            {t("SetupPage.platformCancelCertificateChange")}
          </button>
        </div>
      )}

      <div className={styles.testRow}>
        <button
          type="button"
          className={styles.btnSecondary}
          onClick={handleTest}
          disabled={busy || !toUpstreamTarget(form)}
        >
          <MIcon name={testing ? "sync" : "network_check"} size={18} spin={testing} />
          {testing ? ts("GatewayPage.platformTesting") : ts("GatewayPage.platformTestUpstream")}
        </button>
      </div>

      {testResult && (
        <div className={`${styles.testResult} ${testResult.reachable ? styles.testResult_ok : styles.testResult_fail}`}>
          <MIcon name={testResult.reachable ? "check_circle" : "error"} size={20} />
          <div><strong>{testResult.detail}</strong></div>
        </div>
      )}

      <Notice>
        {t("SetupPage.platformAfterNotice", { host: config.gateway_host || "<Gateway IP>" })}
      </Notice>

      {error && <p className={styles.error}>{error}</p>}

      <div className={styles.actions}>
        <button type="button" className={styles.btnSecondary} onClick={onBack} disabled={busy}>
          <MIcon name="arrow_back" size={18} />
          {t("SetupPage.back")}
        </button>
        <div className={styles.actionGroup}>
          {alreadyApplied ? (
            <button type="button" className={styles.btnPrimary} onClick={onNext}>
              {t("SetupPage.next")}
              <MIcon name="arrow_forward" size={18} />
            </button>
          ) : (
            <>
              <button type="button" className={styles.btnSecondary} onClick={onSkip} disabled={busy}>
                {t("SetupPage.skip")}
              </button>
              <button type="submit" className={styles.btnPrimary} disabled={busy}>
                {saving ? t("SetupPage.saving") : t("SetupPage.saveAndNext")}
                {!saving && <MIcon name="arrow_forward" size={18} />}
              </button>
            </>
          )}
        </div>
      </div>
    </form>
  );
}
