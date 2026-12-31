/**
 * SetupPage — 首次安裝初始化精靈（/setup）。
 *
 * 只在後端 `system_setup.completed` 為 false 時有作用：第一步建立管理員
 * 免登入，之後的步驟只接受該管理員的登入 token：
 *   開始 → 管理員 → PVE 連線（可略過）→ IP 網段（可略過）→ Gateway（可略過）
 *   → 平台入口（可略過）→ 完成並登入。
 * 每一步存檔都直接打 /api/v1/setup/*，重新整理後會依 status.steps 顯示「已設定」讓人直接往下走。
 * 完成後呼叫 markSetupCompleted()，登入頁就不會再把人導回來。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import MIcon from "../../components/MIcon";
import Disclosure from "../../components/Disclosure/Disclosure";
import PasswordInput from "../../components/PasswordInput/PasswordInput";
import PasswordRules from "../../components/PasswordRules/PasswordRules";
import Turnstile from "../../components/Turnstile/Turnstile";
import RotatingWelcome from "../../components/RotatingWelcome/RotatingWelcome";
import Stepper from "../../components/Stepper/Stepper";
import { LoadingSpinner } from "../../components/LoadingState/LoadingState";
import { useAuth } from "../../contexts/AuthContext";
import { useTheme } from "../../contexts/ThemeContext";
import { useToast } from "../../hooks/useToast";
import { apiPostForm } from "../../services/api";
import { AuthStorage, getLoginMethods, loginTotp, turnstileHeaders } from "../../services/auth";
import { SetupService } from "../../services/setup";
import { isPasswordStrong } from "../../utils/passwordPolicy";
import { fetchSetupStatus, markSetupCompleted, useSetupStatus } from "./useSetupStatus";
import { pickDefaultNode } from "./setupDefaults";
import { LanguagePicker, Notice } from "./wizardParts";
import GatewayStep from "./GatewayStep";
import PlatformEntryStep from "./PlatformEntryStep";
import styles from "./SetupPage.module.scss";

const STEP_ADMIN = 0;
const STEP_PROXMOX = 1;
const STEP_SUBNET = 2;
const STEP_GATEWAY = 3;
const STEP_PLATFORM = 4;
const STEP_FINISH = 5;
/* key 對應後端 status.steps 的欄位名稱 */
const STEP_KEYS = ["admin", "proxmox", "subnet", "gateway", "platform_entry", "finish"];

const IPV4_PATTERN = "^(\\d{1,3}\\.){3}\\d{1,3}$";

const EMPTY_ADMIN_FORM = {
  email: "",
  full_name: "",
  password: "",
  confirm: "",
  disable_default_admin: true,
};

const EMPTY_PROXMOX_FORM = {
  name: "",
  host: "",
  port: "8006",
  user: "root@pam",
  password: "",
  verify_ssl: false,
  ca_cert: "",
  api_timeout: "30",
  pool_name: "SkyLab",
  iso_storage: "local",
  default_node: "",
};

const EMPTY_SUBNET_FORM = {
  cidr: "",
  gateway: "",
  bridge_name: "vmbr1",
  vlan_tag: "",
  gateway_vm_ip: "",
  platform_ip: "",
  dns_servers: "",
  forward_port_start: "30000",
  forward_port_end: "39999",
  forward_public_host: "",
};

/** 連線欄位的快照：這些改了就要重新測試 */
function connectionSignature(form) {
  return JSON.stringify([
    form.host.trim(),
    form.port,
    form.user.trim(),
    form.password,
    form.verify_ssl,
    form.ca_cert.trim(),
    form.api_timeout,
  ]);
}

function connectionPayload(form) {
  const payload = {
    host: form.host.trim(),
    port: Number(form.port) || 8006,
    user: form.user.trim(),
    password: form.password,
    verify_ssl: Boolean(form.verify_ssl),
    api_timeout: Number(form.api_timeout) || 30,
  };
  if (form.verify_ssl && form.ca_cert.trim()) payload.ca_cert = form.ca_cert.trim();
  return payload;
}

/* ─── 外框 ─────────────────────────────────────────────── */

/* 深／淺色切換：精靈在登入前沒有側欄，這裡自己放一顆；偏好與全站共用（themePreferenceStore） */
function ThemeToggle() {
  const { t } = useTranslation("login");
  const { theme, setMode } = useTheme();
  const dark = theme === "dark";
  const label = dark ? t("SetupPage.themeToLight") : t("SetupPage.themeToDark");
  return (
    <button
      type="button"
      className={styles.themeToggle}
      onClick={() => setMode(dark ? "light" : "dark")}
      aria-label={label}
      title={label}
    >
      <MIcon name={dark ? "light_mode" : "dark_mode"} size={18} />
    </button>
  );
}

/* 卡片寬度跟著內容走：精靈表單用寬卡；歡迎、已完成、載入、錯誤這類內容少的畫面用窄卡。
   背景不疊光暈色球，直接露出全站主題背景（同登入頁、系統內頁） */
function PageShell({ wide = false, children }) {
  return (
    <div className={styles.page}>
      <div className={`${styles.card} ${wide ? styles.cardWide : ""}`}>
        <ThemeToggle />
        {children}
      </div>
    </div>
  );
}

/* 該步驟已在別處完成時的替代畫面：只有說明與上一步／下一步 */
function DoneStep({ title, notice, onBack, onNext }) {
  const { t } = useTranslation("login");
  return (
    <section className={styles.section}>
      <h2 className={styles.sectionTitle}>{title}</h2>
      <Notice icon="check_circle" tone="success">{notice}</Notice>
      <div className={styles.actions}>
        <button type="button" className={styles.btnSecondary} onClick={onBack}>
          <MIcon name="arrow_back" size={18} />
          {t("SetupPage.back")}
        </button>
        <button type="button" className={styles.btnPrimary} onClick={onNext}>
          {t("SetupPage.next")}
          <MIcon name="arrow_forward" size={18} />
        </button>
      </div>
    </section>
  );
}

/* ─── 歡迎：選語言 ───────────────────────────────────────── */

function LanguageWelcome({ onContinue }) {
  const { t } = useTranslation("login");
  return (
    <div className={styles.welcome}>
      <RotatingWelcome className={styles.welcomeTitle} i18nKey="SetupPage.welcomeTitle" />
      <LanguagePicker className={styles.langSwitch} ariaLabel={t("SetupPage.languageLabel")} />
      <button type="button" className={styles.btnPrimary} onClick={onContinue}>
        {t("SetupPage.continue")}
        <MIcon name="arrow_forward" size={18} />
      </button>
    </div>
  );
}

/* ─── 步驟 1：管理員 ─────────────────────────────────────── */

/* 管理員建立後只把登入 token 存進 AuthStorage，不走 useAuth().login()：
   login() 會立起登入後服務檢查與首次登入引導，精靈還沒完成就被攔下。
   token 存好後，後續 /setup 請求會自動帶 Authorization，後端才認得
   這是剛建立的管理員本人；完成精靈時 FinishStep 仍用正式登入進系統。
   帳號綁了兩步驟驗證時第一階段只回挑戰 token：回傳給呼叫端切到驗證碼
   畫面，驗證碼通過後由 loginTotp 存入正式 token。 */
async function requestSetupAdminToken(email, password, { turnstileToken } = {}) {
  const tokens = await apiPostForm(
    "/api/v1/login/access-token",
    { username: email, password },
    { headers: turnstileHeaders(turnstileToken) },
  );
  if (tokens?.totp_required) {
    return { totpToken: tokens.totp_token };
  }
  AuthStorage.setTokens(tokens);
  return null;
}

export function AdminStep({ alreadyDone, savedEmail, onSaved, onBack, onNext }) {
  const { t } = useTranslation("login");
  const toast = useToast();
  const { user } = useAuth();
  const [form, setForm] = useState(EMPTY_ADMIN_FORM);
  const [loginForm, setLoginForm] = useState({ email: "", password: "" });
  const [showLogin, setShowLogin] = useState(false);
  const [totpChallenge, setTotpChallenge] = useState(null);
  const [totpCode, setTotpCode] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  /* 送出時密碼不合複雜度規則：規則清單把未滿足的項目標紅 */
  const [rulesFlagged, setRulesFlagged] = useState(false);
  const [turnstileSiteKey, setTurnstileSiteKey] = useState("");
  const [turnstileToken, setTurnstileToken] = useState("");
  const turnstileRef = useRef(null);
  const set = (name, value) => setForm((prev) => ({ ...prev, [name]: value }));
  const setLogin = (name, value) => setLoginForm((prev) => ({ ...prev, [name]: value }));
  const turnstilePending = Boolean(turnstileSiteKey) && !turnstileToken;

  /* 後端啟用 Turnstile 時，登入（自動或手動）都要帶機器人驗證 token；
     取不到登入方式時先不顯示驗證框，後端啟用時送出會回錯誤訊息 */
  useEffect(() => {
    let cancelled = false;
    getLoginMethods()
      .then((methods) => {
        if (!cancelled) setTurnstileSiteKey(methods?.turnstile_site_key ?? "");
      })
      .catch(() => {
        if (!cancelled) setTurnstileSiteKey("");
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const resetTurnstile = () => {
    setTurnstileToken("");
    turnstileRef.current?.reset();
  };

  /* 管理員已建好但沒有登入身分（換瀏覽器、清掉儲存或 token 過期）時，
     後續步驟一律 403：只能先登入，不能直接往下 */
  const needsLogin = alreadyDone && !user && !AuthStorage.getAccessToken();

  async function handleSubmit(e) {
    e.preventDefault();
    setError("");
    if (turnstilePending) {
      setError(t("LoginPage.turnstileRequired"));
      return;
    }
    if (!isPasswordStrong(form.password)) {
      setRulesFlagged(true);
      setError(t("PasswordRules.notMet", { ns: "common" }));
      return;
    }
    if (form.password !== form.confirm) {
      setError(t("SetupPage.passwordMismatch"));
      return;
    }
    setSaving(true);
    try {
      const result = await SetupService.createAdmin({
        email: form.email.trim(),
        full_name: form.full_name.trim() || null,
        password: form.password,
        disable_default_admin: Boolean(form.disable_default_admin),
      });
      toast.success(result.created ? t("SetupPage.adminSaved") : t("SetupPage.adminTakenOver"));
      /* 管理員已建好：先取得登入 token，後續步驟才帶得上身分。
         自動登入失敗（例如接管的帳號綁了兩步驟驗證、或 Turnstile 沒過）
         就切到登入表單讓使用者自己登入，不要讓他卡在沒身分的精靈裡 */
      try {
        const challenge = await requestSetupAdminToken(result.email, form.password, {
          turnstileToken,
        });
        if (challenge) {
          setLoginForm({ email: result.email, password: "" });
          setShowLogin(true);
          resetTurnstile();
          setTotpChallenge({
            totpToken: challenge.totpToken,
            email: result.email,
            password: form.password,
          });
          return;
        }
      } catch {
        resetTurnstile();
        setLoginForm({ email: result.email, password: "" });
        setShowLogin(true);
        setError(t("SetupPage.adminLoginFailed"));
        return;
      }
      onSaved({ email: result.email, password: form.password });
    } catch (err) {
      resetTurnstile();
      setError(err?.message ?? t("SetupPage.adminSaveFailed"));
    } finally {
      setSaving(false);
    }
  }

  async function handleLoginSubmit(e) {
    e.preventDefault();
    setError("");
    if (turnstilePending) {
      setError(t("LoginPage.turnstileRequired"));
      return;
    }
    setSaving(true);
    try {
      const challenge = await requestSetupAdminToken(loginForm.email.trim(), loginForm.password, {
        turnstileToken,
      });
      if (challenge) {
        resetTurnstile();
        setTotpChallenge({
          totpToken: challenge.totpToken,
          email: loginForm.email.trim(),
          password: loginForm.password,
        });
        return;
      }
      onSaved({ email: loginForm.email.trim(), password: loginForm.password });
    } catch (err) {
      resetTurnstile();
      setError(err?.message ?? t("SetupPage.adminLoginFailed"));
    } finally {
      setSaving(false);
    }
  }

  async function handleTotpSubmit(e) {
    e.preventDefault();
    setError("");
    const digits = totpCode.replace(/\D/g, "");
    if (digits.length !== 6) {
      setError(t("LoginPage.totpCodeLength"));
      return;
    }
    setSaving(true);
    try {
      await loginTotp(totpChallenge.totpToken, digits);
      onSaved({ email: totpChallenge.email, password: totpChallenge.password });
    } catch (err) {
      setError(err?.message ?? t("LoginPage.totpErrorDefault"));
      setTotpCode("");
    } finally {
      setSaving(false);
    }
  }

  if (totpChallenge) {
    return (
      <form className={styles.section} onSubmit={handleTotpSubmit}>
        <h2 className={styles.sectionTitle}>{t("LoginPage.totpTitle")}</h2>
        <p className={styles.sectionDesc}>{t("LoginPage.totpHelp")}</p>
        <div className={styles.formGrid}>
          <label className={styles.field}>
            <span>{t("LoginPage.totpCodeLabel")} *</span>
            <input
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              pattern="[0-9 ]*"
              maxLength={7}
              placeholder="000000"
              value={totpCode}
              onChange={(e) => setTotpCode(e.target.value.replace(/[^\d ]/g, ""))}
              disabled={saving}
              required
            />
          </label>
        </div>
        {error && <p className={styles.error}>{error}</p>}
        <div className={styles.actions}>
          <button
            type="button"
            className={styles.btnSecondary}
            onClick={() => {
              setTotpChallenge(null);
              setTotpCode("");
              setError("");
            }}
            disabled={saving}
          >
            <MIcon name="arrow_back" size={18} />
            {t("LoginPage.backToLogin")}
          </button>
          <button type="submit" className={styles.btnPrimary} disabled={saving}>
            {saving ? t("LoginPage.totpVerifying") : t("LoginPage.totpVerify")}
          </button>
        </div>
      </form>
    );
  }

  if (showLogin || needsLogin) {
    return (
      <form className={styles.section} onSubmit={handleLoginSubmit}>
        <h2 className={styles.sectionTitle}>{t("SetupPage.adminLoginTitle")}</h2>
        <p className={styles.sectionDesc}>{t("SetupPage.adminLoginDesc")}</p>
        <div className={styles.formGrid}>
          <label className={styles.field}>
            <span>{t("SetupPage.emailLabel")} *</span>
            <input
              type="email"
              autoComplete="username"
              value={loginForm.email}
              onChange={(e) => setLogin("email", e.target.value)}
              placeholder={t("SetupPage.emailPlaceholder")}
              disabled={saving}
              required
            />
          </label>
          <label className={styles.field}>
            <span>{t("SetupPage.passwordLabel")} *</span>
            <PasswordInput
              autoComplete="current-password"
              value={loginForm.password}
              onChange={(e) => setLogin("password", e.target.value)}
              placeholder={t("SetupPage.passwordPlaceholder")}
              disabled={saving}
              required
            />
          </label>
        </div>
        {turnstileSiteKey && (
          <Turnstile
            ref={turnstileRef}
            siteKey={turnstileSiteKey}
            action="login"
            onToken={setTurnstileToken}
          />
        )}
        {error && <p className={styles.error}>{error}</p>}
        <div className={styles.actions}>
          <button type="button" className={styles.btnSecondary} onClick={onBack} disabled={saving}>
            <MIcon name="arrow_back" size={18} />
            {t("SetupPage.back")}
          </button>
          <button
            type="submit"
            className={styles.btnPrimary}
            disabled={saving || turnstilePending}
          >
            {saving ? t("SetupPage.saving") : t("SetupPage.adminLoginSubmit")}
            {!saving && <MIcon name="arrow_forward" size={18} />}
          </button>
        </div>
      </form>
    );
  }

  if (alreadyDone) {
    return (
      <section className={styles.section}>
        <h2 className={styles.sectionTitle}>{t("SetupPage.adminTitle")}</h2>
        <Notice icon="check_circle" tone="success">
          {t("SetupPage.adminDoneNotice")}
          {savedEmail ? <> <code className={styles.code}>{savedEmail}</code></> : null}
        </Notice>
        <div className={styles.actions}>
          <button type="button" className={styles.btnSecondary} onClick={onBack}>
            <MIcon name="arrow_back" size={18} />
            {t("SetupPage.back")}
          </button>
          <button type="button" className={styles.btnPrimary} onClick={onNext}>
            {t("SetupPage.next")}
            <MIcon name="arrow_forward" size={18} />
          </button>
        </div>
      </section>
    );
  }

  return (
    <form className={styles.section} onSubmit={handleSubmit}>
      <h2 className={styles.sectionTitle}>{t("SetupPage.adminTitle")}</h2>
      <p className={styles.sectionDesc}>{t("SetupPage.adminDesc")}</p>

      <div className={styles.formGrid}>
        <label className={styles.field}>
          <span>{t("SetupPage.emailLabel")} *</span>
          <input
            type="email"
            autoComplete="username"
            value={form.email}
            onChange={(e) => set("email", e.target.value)}
            placeholder={t("SetupPage.emailPlaceholder")}
            disabled={saving}
            required
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.fullNameLabel")}</span>
          <input
            value={form.full_name}
            onChange={(e) => set("full_name", e.target.value)}
            placeholder={t("SetupPage.fullNamePlaceholder")}
            disabled={saving}
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.passwordLabel")} *</span>
          <PasswordInput
            autoComplete="new-password"
            value={form.password}
            onChange={(e) => set("password", e.target.value)}
            placeholder={t("SetupPage.passwordPlaceholder")}
            disabled={saving}
            required
          />
          <PasswordRules password={form.password} invalid={rulesFlagged} />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.confirmPasswordLabel")} *</span>
          <PasswordInput
            autoComplete="new-password"
            value={form.confirm}
            onChange={(e) => set("confirm", e.target.value)}
            placeholder={t("SetupPage.confirmPasswordPlaceholder")}
            disabled={saving}
            required
          />
        </label>
      </div>

      <label className={styles.checkRow}>
        <input
          type="checkbox"
          checked={Boolean(form.disable_default_admin)}
          onChange={(e) => set("disable_default_admin", e.target.checked)}
          disabled={saving}
        />
        <span>
          {t("SetupPage.disableDefaultAdmin")}
          <small>{t("SetupPage.disableDefaultAdminHint")}</small>
        </span>
      </label>

      {turnstileSiteKey && (
        <Turnstile
          ref={turnstileRef}
          siteKey={turnstileSiteKey}
          action="login"
          onToken={setTurnstileToken}
        />
      )}

      {error && <p className={styles.error}>{error}</p>}

      <div className={styles.actions}>
        <button type="button" className={styles.btnSecondary} onClick={onBack} disabled={saving}>
          <MIcon name="arrow_back" size={18} />
          {t("SetupPage.back")}
        </button>
        <button type="submit" className={styles.btnPrimary} disabled={saving || turnstilePending}>
          {saving ? t("SetupPage.saving") : t("SetupPage.saveAndNext")}
          {!saving && <MIcon name="arrow_forward" size={18} />}
        </button>
      </div>
    </form>
  );
}

/* ─── 步驟 2：PVE 連線 ───────────────────────────────────── */

function storageLabel(s, t) {
  return t("SetupPage.storageOption", {
    name: s.storage,
    type: s.storage_type ?? "-",
    avail: Math.round(s.avail_gb),
  }) + (s.is_shared ? "" : ` @ ${s.nodes.join(", ")}`);
}

/* 測試成功後挑 ISO storage：原本選的若仍在這次偵測到的可放 ISO 清單中就保留，
   否則才改用 local、再不行用第一個可放 ISO 的（換主機或只改逾時重測時，
   使用者選過的 storage 不能被悄悄換掉） */
function pickIsoStorage(prevIso, storages) {
  const list = storages ?? [];
  if (prevIso && list.some((s) => s.can_iso && s.storage === prevIso)) return prevIso;
  return list.find((s) => s.can_iso && s.storage === "local")?.storage
    ?? list.find((s) => s.can_iso)?.storage
    ?? prevIso;
}

/* 後端對非共享 storage 逐節點各回一筆，同名的（例如叢集各節點的 local）
   選項 value 相同時受控 select 只能對到第一個；依名稱去重並合併節點，
   儲存的仍只是一個名稱 */
function dedupeIsoStorages(storages) {
  const byName = new Map();
  for (const s of storages ?? []) {
    const existing = byName.get(s.storage);
    if (!existing) {
      byName.set(s.storage, { ...s, nodes: [...(s.nodes ?? [])] });
    } else {
      for (const node of s.nodes ?? []) {
        if (!existing.nodes.includes(node)) existing.nodes.push(node);
      }
    }
  }
  return [...byName.values()];
}

export function ProxmoxStep({ alreadyDone, onSaved, onSkip, onBack, onNext, refreshStatus }) {
  const { t } = useTranslation("login");
  const toast = useToast();
  const [form, setForm] = useState(EMPTY_PROXMOX_FORM);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] = useState(null);
  const [testedSignature, setTestedSignature] = useState(null);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  /* 上一次測試自動帶入的連線名稱：欄位值仍等於它時才重新帶入，
     使用者自己改過的名稱一律保留（換主機再測時不能把舊主機的節點名稱存進新連線） */
  const [autoFilledName, setAutoFilledName] = useState("");
  const set = (name, value) => setForm((prev) => ({ ...prev, [name]: value }));

  const stale = Boolean(testResult?.success) && connectionSignature(form) !== testedSignature;
  const tested = Boolean(testResult?.success) && !stale;
  const isoStorages = useMemo(
    () => dedupeIsoStorages((testResult?.storages ?? []).filter((s) => s.can_iso)),
    [testResult],
  );

  async function handleTest() {
    setError("");
    setTesting(true);
    try {
      const result = await SetupService.testProxmox(connectionPayload(form));
      setTestResult(result);
      setTestedSignature(connectionSignature(form));
      if (result.success) {
        // 用偵測到的資料帶入預設值：主節點、能放 ISO 的 storage
        // （機器磁碟放哪個 storage 之後在「儲存空間」頁設定，這裡不問）
        const primary = result.nodes.find((n) => n.is_primary) ?? result.nodes[0];
        const suggestedName = result.is_cluster ? "cluster" : primary?.name || form.host;
        setAutoFilledName(suggestedName);
        setForm((prev) => ({
          ...prev,
          default_node: pickDefaultNode(prev.default_node, result.nodes),
          iso_storage: pickIsoStorage(prev.iso_storage, result.storages),
          name: !prev.name || prev.name === autoFilledName ? suggestedName : prev.name,
        }));
      }
    } catch (err) {
      setTestResult({ success: false, error: err?.message ?? t("SetupPage.testFailed") });
      setTestedSignature(null);
    } finally {
      setTesting(false);
    }
  }

  async function handleSubmit(e) {
    e.preventDefault();
    setError("");
    if (!tested) {
      setError(t("SetupPage.testFirst"));
      return;
    }
    setSaving(true);
    try {
      const result = await SetupService.createProxmox({
        ...connectionPayload(form),
        name: form.name.trim(),
        pool_name: form.pool_name.trim() || "SkyLab",
        iso_storage: form.iso_storage.trim() || "local",
        default_node: form.default_node.trim() || null,
        is_default: true,
        enabled: true,
      });
      if (result.sync_error) {
        toast.warning(t("SetupPage.proxmoxSavedSyncFailed", { error: result.sync_error }));
      } else {
        toast.success(t("SetupPage.proxmoxSaved", {
          nodes: result.nodes.length,
          storages: result.storage_count,
        }));
      }
      onSaved(result);
    } catch (err) {
      /* 後端先寫入連線、再同步節點：逾時或回應遺失時連線可能已經建好，
         只顯示錯誤會讓使用者重送撞名或多出一筆。重讀一次進度，
         若 steps.proxmox 已是 true 就當作已存好往下走 */
      let fresh = null;
      if (typeof refreshStatus === "function") {
        try {
          fresh = await refreshStatus();
        } catch {
          fresh = null;
        }
      }
      if (fresh?.steps?.proxmox) {
        toast.success(t("SetupPage.proxmoxDoneNotice"));
        onSaved(null);
        return;
      }
      setError(err?.message ?? t("SetupPage.proxmoxSaveFailed"));
    } finally {
      setSaving(false);
    }
  }

  if (alreadyDone) {
    return (
      <DoneStep
        title={t("SetupPage.proxmoxTitle")}
        notice={t("SetupPage.proxmoxDoneNotice")}
        onBack={onBack}
        onNext={onNext}
      />
    );
  }

  const busy = testing || saving;

  return (
    <form className={styles.section} onSubmit={handleSubmit}>
      <h2 className={styles.sectionTitle}>{t("SetupPage.proxmoxTitle")}</h2>
      <p className={styles.sectionDesc}>{t("SetupPage.proxmoxDesc")}</p>

      <div className={styles.formGrid}>
        <label className={`${styles.field} ${styles.fieldWide}`}>
          <span>{t("SetupPage.hostLabel")} *</span>
          <input
            value={form.host}
            onChange={(e) => set("host", e.target.value)}
            placeholder={t("SetupPage.hostPlaceholder")}
            disabled={busy}
            required
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.portLabel")}</span>
          <input
            type="number"
            min={1}
            max={65535}
            value={form.port}
            onChange={(e) => set("port", e.target.value)}
            disabled={busy}
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.apiTimeoutLabel")}</span>
          <input
            type="number"
            min={1}
            max={300}
            value={form.api_timeout}
            onChange={(e) => set("api_timeout", e.target.value)}
            disabled={busy}
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.apiUserLabel")} *</span>
          <input
            value={form.user}
            onChange={(e) => set("user", e.target.value)}
            placeholder="root@pam"
            disabled={busy}
            required
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.pvePasswordLabel")} *</span>
          <PasswordInput
            autoComplete="off"
            value={form.password}
            onChange={(e) => set("password", e.target.value)}
            placeholder={t("SetupPage.pvePasswordPlaceholder")}
            disabled={busy}
            required
          />
        </label>
      </div>

      <label className={styles.checkRow}>
        <input
          type="checkbox"
          checked={Boolean(form.verify_ssl)}
          onChange={(e) => set("verify_ssl", e.target.checked)}
          disabled={busy}
        />
        <span>{t("SetupPage.verifySsl")}</span>
      </label>
      {form.verify_ssl && (
        <label className={styles.field}>
          <span>{t("SetupPage.caCertLabel")}</span>
          <textarea
            rows={4}
            value={form.ca_cert}
            onChange={(e) => set("ca_cert", e.target.value)}
            placeholder="-----BEGIN CERTIFICATE-----"
            spellCheck={false}
            disabled={busy}
          />
        </label>
      )}

      <div className={styles.testRow}>
        <button
          type="button"
          className={styles.btnSecondary}
          onClick={handleTest}
          disabled={busy || !form.host.trim() || !form.user.trim() || !form.password}
        >
          <MIcon name={testing ? "sync" : "network_check"} size={18} spin={testing} />
          {testing ? t("SetupPage.testing") : t("SetupPage.testConnection")}
        </button>
        {stale && <span className={styles.hintWarn}>{t("SetupPage.retestHint")}</span>}
      </div>

      {testResult && !stale && (
        <div className={`${styles.testResult} ${testResult.success ? styles.testResult_ok : styles.testResult_fail}`}>
          <MIcon name={testResult.success ? "check_circle" : "error"} size={20} />
          <div>
            <strong>
              {testResult.success
                ? (testResult.is_cluster
                  ? t("SetupPage.testSuccessCluster", { count: testResult.nodes.length })
                  : t("SetupPage.testSuccessSingle"))
                : (testResult.error || t("SetupPage.testFailed"))}
            </strong>
            {testResult.success && (
              <div className={styles.nodeChips} aria-label={t("SetupPage.detectedNodes")}>
                {testResult.nodes.map((n) => (
                  <span key={n.name} className={styles.nodeChip}>
                    <MIcon name={n.is_primary ? "star" : "dns"} size={14} />
                    {n.name}
                    <small>{n.host}</small>
                  </span>
                ))}
              </div>
            )}
            {testResult.success && testResult.storage_failed_nodes?.length > 0 && (
              <p className={styles.hintWarn} role="alert">
                {t("SetupPage.storageReadPartialWarning", { nodes: testResult.storage_failed_nodes.join(", ") })}
              </p>
            )}
          </div>
        </div>
      )}

      {tested && (
        <>
          <h3 className={styles.subTitle}>{t("SetupPage.resourceTitle")}</h3>
          <p className={styles.sectionDesc}>{t("SetupPage.resourceDesc")}</p>
          <div className={styles.formGrid}>
            <label className={styles.field}>
              <span>{t("SetupPage.connectionName")} *</span>
              <input
                value={form.name}
                onChange={(e) => set("name", e.target.value)}
                placeholder={t("SetupPage.connectionNamePlaceholder")}
                disabled={busy}
                required
              />
            </label>
            <label className={styles.field}>
              <span>{t("SetupPage.poolName")}</span>
              <input
                value={form.pool_name}
                onChange={(e) => set("pool_name", e.target.value)}
                placeholder="SkyLab"
                disabled={busy}
              />
            </label>
            <label className={styles.field}>
              <span>{t("SetupPage.defaultNode")}</span>
              <select value={form.default_node} onChange={(e) => set("default_node", e.target.value)} disabled={busy}>
                <option value="">{t("SetupPage.autoChoose")}</option>
                {testResult.nodes.map((n) => (
                  <option key={n.name} value={n.name}>{n.name}</option>
                ))}
              </select>
            </label>
            <label className={styles.field}>
              <span>{t("SetupPage.isoStorage")}</span>
              {isoStorages.length > 0 ? (
                <select value={form.iso_storage} onChange={(e) => set("iso_storage", e.target.value)} disabled={busy}>
                  {isoStorages.map((s) => (
                    <option key={`${s.storage}-${s.nodes.join(",")}`} value={s.storage}>{storageLabel(s, t)}</option>
                  ))}
                </select>
              ) : (
                <>
                  <input value={form.iso_storage} onChange={(e) => set("iso_storage", e.target.value)} disabled={busy} />
                  <small className={styles.fieldHint}>{t("SetupPage.noIsoStorage")}</small>
                </>
              )}
            </label>
          </div>
        </>
      )}

      {error && <p className={styles.error}>{error}</p>}

      <div className={styles.actions}>
        <button type="button" className={styles.btnSecondary} onClick={onBack} disabled={busy}>
          <MIcon name="arrow_back" size={18} />
          {t("SetupPage.back")}
        </button>
        <div className={styles.actionGroup}>
          <button type="button" className={styles.btnSecondary} onClick={onSkip} disabled={busy}>
            {t("SetupPage.skip")}
          </button>
          <button type="submit" className={styles.btnPrimary} disabled={busy || !tested}>
            {saving ? t("SetupPage.saving") : t("SetupPage.saveAndNext")}
            {!saving && <MIcon name="arrow_forward" size={18} />}
          </button>
        </div>
      </div>
    </form>
  );
}

/* ─── 步驟 3：IP 網段 ────────────────────────────────────── */

export function SubnetStep({ alreadyDone, onSaved, onSkip, onBack, onNext }) {
  const { t } = useTranslation("login");
  const toast = useToast();
  const [form, setForm] = useState(EMPTY_SUBNET_FORM);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const vlanInputRef = useRef(null);
  const set = (name, value) => setForm((prev) => ({ ...prev, [name]: value }));

  async function handleSubmit(e) {
    e.preventDefault();
    setError("");
    /* 表單用 noValidate：進階設定收合時欄位是 inert，原生驗證會擋下送出
       卻顯示不了提示。改在這裡驗證並顯示錯誤訊息 */
    const ipv4Pattern = new RegExp(IPV4_PATTERN);
    if (!form.cidr.trim() || !form.bridge_name.trim() || !form.gateway.trim() || !form.gateway_vm_ip.trim()) {
      setError(t("SetupPage.subnetMissingRequired"));
      return;
    }
    if (
      !ipv4Pattern.test(form.gateway.trim())
      || !ipv4Pattern.test(form.gateway_vm_ip.trim())
      || (form.platform_ip.trim() && !ipv4Pattern.test(form.platform_ip.trim()))
    ) {
      setError(t("SetupPage.subnetInvalidIp"));
      return;
    }
    /* type="number" 輸入不成數字的內容（例如 1e）時瀏覽器給的 value 是空字串，
       會被當成沒填 VLAN；原生驗證關掉後要靠 validity.badInput 擋下 */
    if (vlanInputRef.current?.validity?.badInput) {
      setError(t("SetupPage.subnetInvalidVlan"));
      return;
    }
    if (form.vlan_tag.trim()) {
      const vlan = Number(form.vlan_tag);
      if (!Number.isInteger(vlan) || vlan < 1 || vlan > 4094) {
        setError(t("SetupPage.subnetInvalidVlan"));
        return;
      }
    }
    const portStart = Number(form.forward_port_start);
    const portEnd = Number(form.forward_port_end);
    if (
      !Number.isInteger(portStart)
      || !Number.isInteger(portEnd)
      || !(1024 <= portStart && portStart <= portEnd && portEnd <= 65535)
    ) {
      setError(t("SetupPage.subnetPortRangeInvalid"));
      return;
    }
    setSaving(true);
    try {
      const result = await SetupService.configureSubnet({
        cidr: form.cidr.trim(),
        gateway: form.gateway.trim(),
        bridge_name: form.bridge_name.trim(),
        vlan_tag: form.vlan_tag.trim() ? Number(form.vlan_tag) : null,
        gateway_vm_ip: form.gateway_vm_ip.trim(),
        platform_ip: form.platform_ip.trim() || null,
        dns_servers: form.dns_servers.trim() || null,
        extra_blocked_subnets: [],
        forward_port_start: Number(form.forward_port_start) || 30000,
        forward_port_end: Number(form.forward_port_end) || 39999,
        forward_public_host: form.forward_public_host.trim() || null,
      });
      toast.success(t("SetupPage.subnetSaved", { total: result.total_ips }));
      onSaved(result);
    } catch (err) {
      setError(err?.message ?? t("SetupPage.subnetSaveFailed"));
    } finally {
      setSaving(false);
    }
  }

  if (alreadyDone) {
    return (
      <DoneStep
        title={t("SetupPage.subnetTitle")}
        notice={t("SetupPage.subnetDoneNotice")}
        onBack={onBack}
        onNext={onNext}
      />
    );
  }

  return (
    <form className={styles.section} onSubmit={handleSubmit} noValidate>
      <h2 className={styles.sectionTitle}>{t("SetupPage.subnetTitle")}</h2>
      <p className={styles.sectionDesc}>{t("SetupPage.subnetDesc")}</p>

      <div className={styles.formGrid}>
        <label className={styles.field}>
          <span>{t("SetupPage.cidrLabel")} *</span>
          <input
            value={form.cidr}
            onChange={(e) => set("cidr", e.target.value)}
            placeholder={t("SetupPage.cidrPlaceholder")}
            disabled={saving}
            required
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.bridgeLabel")} *</span>
          <input
            value={form.bridge_name}
            onChange={(e) => set("bridge_name", e.target.value)}
            placeholder={t("SetupPage.bridgePlaceholder")}
            disabled={saving}
            required
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.gatewayLabel")} *</span>
          <input
            value={form.gateway}
            onChange={(e) => set("gateway", e.target.value)}
            placeholder={t("SetupPage.gatewayPlaceholder")}
            pattern={IPV4_PATTERN}
            disabled={saving}
            required
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.gatewayVmIpLabel")} *</span>
          <input
            value={form.gateway_vm_ip}
            onChange={(e) => set("gateway_vm_ip", e.target.value)}
            placeholder={t("SetupPage.gatewayVmIpPlaceholder")}
            pattern={IPV4_PATTERN}
            disabled={saving}
            required
          />
        </label>
        {/* 選填：主系統在實驗室網段內的 IP，有填就保留、不會配給 VM / LXC */}
        <label className={styles.field}>
          <span>{t("SetupPage.platformIpLabel")}</span>
          <input
            value={form.platform_ip}
            onChange={(e) => set("platform_ip", e.target.value)}
            placeholder={t("SetupPage.platformIpPlaceholder")}
            pattern={IPV4_PATTERN}
            disabled={saving}
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.vlanLabel")}</span>
          <input
            ref={vlanInputRef}
            type="number" min="1" max="4094" step="1"
            value={form.vlan_tag}
            onChange={(e) => set("vlan_tag", e.target.value)}
            placeholder={t("SetupPage.vlanPlaceholder")}
            disabled={saving}
          />
        </label>
        <label className={styles.field}>
          <span>{t("SetupPage.dnsLabel")}</span>
          <input
            value={form.dns_servers}
            onChange={(e) => set("dns_servers", e.target.value)}
            placeholder={t("SetupPage.dnsPlaceholder")}
            disabled={saving}
          />
        </label>
      </div>

      {/* 進階設定：共用收合列（白底細框、與輸入框同寬），右邊標「選填」與箭頭；展開後兩個欄位並排與上方對齊 */}
      <Disclosure icon="tune" label={t("SetupPage.advancedToggle")} meta={t("SetupPage.advancedOptional")}>
        <div className={styles.formGrid}>
          {/* 起—迄是同一個欄位：一個標籤、一組成對控制項 */}
          <div className={styles.field}>
            <span>{t("SetupPage.forwardPortPool")}</span>
            <div className={styles.portPair}>
              <input
                type="number"
                min={1024}
                max={65535}
                aria-label={t("SetupPage.forwardPortPoolStart")}
                value={form.forward_port_start}
                onChange={(e) => set("forward_port_start", e.target.value)}
                disabled={saving}
              />
              <span aria-hidden="true">–</span>
              <input
                type="number"
                min={1024}
                max={65535}
                aria-label={t("SetupPage.forwardPortPoolEnd")}
                value={form.forward_port_end}
                onChange={(e) => set("forward_port_end", e.target.value)}
                disabled={saving}
              />
            </div>
          </div>
          <label className={styles.field}>
            <span>{t("SetupPage.forwardPublicHost")}</span>
            <input
              value={form.forward_public_host}
              onChange={(e) => set("forward_public_host", e.target.value)}
              placeholder={t("SetupPage.forwardPublicHostPlaceholder")}
              disabled={saving}
            />
          </label>
        </div>
      </Disclosure>

      {error && <p className={styles.error}>{error}</p>}

      <div className={styles.actions}>
        <button type="button" className={styles.btnSecondary} onClick={onBack} disabled={saving}>
          <MIcon name="arrow_back" size={18} />
          {t("SetupPage.back")}
        </button>
        <div className={styles.actionGroup}>
          <button type="button" className={styles.btnSecondary} onClick={onSkip} disabled={saving}>
            {t("SetupPage.skip")}
          </button>
          <button type="submit" className={styles.btnPrimary} disabled={saving}>
            {saving ? t("SetupPage.saving") : t("SetupPage.saveAndNext")}
            {!saving && <MIcon name="arrow_forward" size={18} />}
          </button>
        </div>
      </div>
    </form>
  );
}

/* ─── 步驟 4：完成 ───────────────────────────────────────── */

export function FinishStep({ steps, adminCreds, proxmoxResult, subnetResult, gatewayConfig, platformResult, onBack }) {
  const { t } = useTranslation("login");
  const toast = useToast();
  const navigate = useNavigate();
  const { login } = useAuth();
  const [finishing, setFinishing] = useState(false);
  const [error, setError] = useState("");

  async function handleFinish() {
    setError("");
    setFinishing(true);
    try {
      try {
        await SetupService.complete();
      } catch (err) {
        /* 後端可能已經標記完成、只是回應遺失（逾時、斷線），或另一個分頁已完成。
           重問一次狀態：completed 已是 true 就當作成功，不要卡在重複的 403 */
        const fresh = await fetchSetupStatus({ force: true }).catch(() => null);
        if (!fresh?.completed) throw err;
      }
      markSetupCompleted();
      if (adminCreds) {
        try {
          await login(adminCreds.email, adminCreds.password);
          navigate("/dashboard", { replace: true });
          return;
        } catch {
          // 完成了但自動登入失敗（例如 token 驗證暫時失敗）：退回登入頁手動登入
        }
      }
      toast.success(t("SetupPage.finishedGoLogin"));
      navigate("/login", { replace: true });
    } catch (err) {
      setError(err?.message ?? t("SetupPage.finishFailed"));
      setFinishing(false);
    }
  }

  const proxmoxText = proxmoxResult
    ? t("SetupPage.summaryProxmoxNodes", {
      name: proxmoxResult.name,
      host: proxmoxResult.host,
      count: proxmoxResult.nodes.length,
    })
    : steps.proxmox ? t("SetupPage.summaryConfigured") : t("SetupPage.summarySkipped");
  const subnetText = subnetResult
    ? [
        subnetResult.cidr,
        subnetResult.bridge_name,
        subnetResult.vlan_tag != null ? `VLAN ${subnetResult.vlan_tag}` : null,
      ].filter(Boolean).join(" · ")
    : steps.subnet ? t("SetupPage.summaryConfigured") : t("SetupPage.summarySkipped");
  const gatewayText = gatewayConfig?.is_configured
    ? `${gatewayConfig.ssh_user}@${gatewayConfig.host}`
    : steps.gateway ? t("SetupPage.summaryConfigured") : t("SetupPage.summarySkipped");
  const platformText = platformResult?.enabled
    ? `${platformResult.enable_https ? "https" : "http"}://${platformResult.domain}`
    : steps.platform_entry ? t("SetupPage.summaryConfigured") : t("SetupPage.summarySkipped");

  return (
    <section className={styles.section}>
      <h2 className={styles.sectionTitle}>{t("SetupPage.finishTitle")}</h2>
      <p className={styles.sectionDesc}>{t("SetupPage.finishDesc")}</p>

      <dl className={styles.summary}>
        <div>
          <dt><MIcon name="admin_panel_settings" size={18} />{t("SetupPage.summaryAdmin")}</dt>
          <dd>{adminCreds?.email ?? t("SetupPage.summaryConfigured")}</dd>
        </div>
        <div>
          <dt><MIcon name="dns" size={18} />{t("SetupPage.summaryProxmox")}</dt>
          <dd className={!proxmoxResult && !steps.proxmox ? styles.muted : undefined}>{proxmoxText}</dd>
        </div>
        <div>
          <dt><MIcon name="lan" size={18} />{t("SetupPage.summarySubnet")}</dt>
          <dd className={!subnetResult && !steps.subnet ? styles.muted : undefined}>{subnetText}</dd>
        </div>
        <div>
          <dt><MIcon name="router" size={18} />{t("SetupPage.summaryGateway")}</dt>
          <dd className={!steps.gateway ? styles.muted : undefined}>{gatewayText}</dd>
        </div>
        <div>
          <dt><MIcon name="public" size={18} />{t("SetupPage.summaryPlatform")}</dt>
          <dd className={!steps.platform_entry ? styles.muted : undefined}>{platformText}</dd>
        </div>
      </dl>

      {error && <p className={styles.error}>{error}</p>}

      <div className={styles.actions}>
        <button type="button" className={styles.btnSecondary} onClick={onBack} disabled={finishing}>
          <MIcon name="arrow_back" size={18} />
          {t("SetupPage.back")}
        </button>
        <button type="button" className={styles.btnPrimary} onClick={handleFinish} disabled={finishing}>
          {finishing ? t("SetupPage.finishing") : t("SetupPage.finishAndLogin")}
          {!finishing && <MIcon name="rocket_launch" size={18} />}
        </button>
      </div>
    </section>
  );
}

/* ─── 頁面 ─────────────────────────────────────────────── */

export default function SetupPage() {
  const { t } = useTranslation("login");
  const { user } = useAuth();
  const { status, loading, error, refresh } = useSetupStatus();
  const [started, setStarted] = useState(false);
  const [step, setStep] = useState(STEP_ADMIN);
  const [adminCreds, setAdminCreds] = useState(null);
  const [adminDone, setAdminDone] = useState(false);
  const [proxmoxResult, setProxmoxResult] = useState(null);
  const [subnetResult, setSubnetResult] = useState(null);
  const [gatewayConfig, setGatewayConfig] = useState(null);
  const [platformResult, setPlatformResult] = useState(null);

  useEffect(() => {
    document.title = `${t("SetupPage.title")} · SkyLab`;
  }, [t]);

  const steps = useMemo(() => ({
    admin: Boolean(status?.steps?.admin) || adminDone,
    proxmox: Boolean(status?.steps?.proxmox) || Boolean(proxmoxResult),
    subnet: Boolean(status?.steps?.subnet) || Boolean(subnetResult),
    gateway: Boolean(status?.steps?.gateway) || Boolean(gatewayConfig?.is_configured),
    platform_entry: Boolean(status?.steps?.platform_entry) || Boolean(platformResult?.enabled),
  }), [status, adminDone, proxmoxResult, subnetResult, gatewayConfig, platformResult]);

  const stepLabels = useMemo(() => [
    t("SetupPage.stepAdmin"),
    t("SetupPage.stepProxmox"),
    t("SetupPage.stepSubnet"),
    t("SetupPage.stepGateway"),
    t("SetupPage.stepPlatform"),
    t("SetupPage.stepFinish"),
  ], [t]);

  const goTo = useCallback((next) => setStep(next), []);

  /* 真正進入精靈步驟（不是載入、錯誤、已完成或歡迎畫面）時用寬卡 */
  const wizard = Boolean(status) && !status.completed && started;

  let body;
  if (loading && !status) {
    body = (
      <div className={styles.center}>
        <LoadingSpinner size={36} />
        <p className={styles.sectionDesc}>{t("SetupPage.loading")}</p>
      </div>
    );
  } else if (!status) {
    body = (
      <div className={styles.center}>
        <MIcon name="cloud_off" size={40} />
        <p className={styles.sectionDesc}>{error?.message || t("Error.generic", { ns: "common" })}</p>
        <button type="button" className={styles.btnPrimary} onClick={refresh}>
          <MIcon name="refresh" size={18} />
          {t("SetupPage.retry")}
        </button>
      </div>
    );
  } else if (status.completed) {
    body = (
      <div className={styles.center}>
        <MIcon name="verified" size={40} />
        <h2 className={styles.sectionTitle}>{t("SetupPage.completedTitle")}</h2>
        <p className={styles.sectionDesc}>{t("SetupPage.completedDesc")}</p>
        <a className={styles.btnPrimary} href={user ? "/dashboard" : "/login"}>
          {user ? t("SetupPage.goDashboard") : t("SetupPage.goLogin")}
          <MIcon name="arrow_forward" size={18} />
        </a>
      </div>
    );
  } else if (!started) {
    body = <LanguageWelcome onContinue={() => setStarted(true)} />;
  } else {
    body = (
      <>
        {/* 共用步驟列：打勾＝那一步真的設定好了（略過的不打勾）；只能點回走過的步驟 */}
        <div className={styles.wizardTop}>
          <Stepper
            ariaLabel={t("SetupPage.stepsAriaLabel")}
            steps={STEP_KEYS.map((key, index) => ({
              key,
              label: stepLabels[index],
              done: key !== "finish" && steps[key],
              disabled: index > step,
            }))}
            activeKey={STEP_KEYS[step]}
            onSelect={(key) => goTo(STEP_KEYS.indexOf(key))}
          />
        </div>
        {step === STEP_ADMIN && (
          <AdminStep
            alreadyDone={steps.admin}
            savedEmail={adminCreds?.email}
            onSaved={(saved) => {
              setAdminCreds({ email: saved.email, password: saved.password });
              setAdminDone(true);
              setStep(STEP_PROXMOX);
            }}
            onBack={() => setStarted(false)}
            onNext={() => setStep(STEP_PROXMOX)}
          />
        )}
        {step === STEP_PROXMOX && (
          <ProxmoxStep
            alreadyDone={steps.proxmox}
            refreshStatus={refresh}
            onSaved={(result) => {
              setProxmoxResult(result);
              setStep(STEP_SUBNET);
            }}
            onSkip={() => setStep(STEP_SUBNET)}
            onBack={() => setStep(STEP_ADMIN)}
            onNext={() => setStep(STEP_SUBNET)}
          />
        )}
        {step === STEP_SUBNET && (
          <SubnetStep
            alreadyDone={steps.subnet}
            onSaved={(result) => {
              setSubnetResult(result);
              setStep(STEP_GATEWAY);
            }}
            onSkip={() => setStep(STEP_GATEWAY)}
            onBack={() => setStep(STEP_PROXMOX)}
            onNext={() => setStep(STEP_GATEWAY)}
          />
        )}
        {step === STEP_GATEWAY && (
          <GatewayStep
            onConfigured={setGatewayConfig}
            onSkip={() => setStep(STEP_PLATFORM)}
            onBack={() => setStep(STEP_SUBNET)}
            onNext={() => setStep(STEP_PLATFORM)}
          />
        )}
        {step === STEP_PLATFORM && (
          <PlatformEntryStep
            gatewayReady={steps.gateway}
            onSaved={(result) => {
              setPlatformResult(result);
              /* 存檔期間使用者可能已從步驟列跳走：只有還停在平台入口時才前進 */
              setStep((current) => (current === STEP_PLATFORM ? STEP_FINISH : current));
            }}
            onSkip={() => setStep(STEP_FINISH)}
            onBack={() => setStep(STEP_GATEWAY)}
            onNext={() => setStep(STEP_FINISH)}
          />
        )}
        {step === STEP_FINISH && (
          <FinishStep
            steps={steps}
            adminCreds={adminCreds}
            proxmoxResult={proxmoxResult}
            subnetResult={subnetResult}
            gatewayConfig={gatewayConfig}
            platformResult={platformResult}
            onBack={() => setStep(STEP_PLATFORM)}
          />
        )}
      </>
    );
  }

  return (
    <PageShell wide={wizard}>
      {/* 精靈步驟、載入中、讀取失敗顯示「初始設定」大標；
         已完成頁的內容本身就說明了狀態，大標只留給螢幕閱讀器；歡迎畫面的歡迎語本身就是 h1 */}
      {status?.completed ? (
        <h1 className={styles.srOnly}>{t("SetupPage.title")}</h1>
      ) : (started || !status) && (
        <header className={styles.header}>
          <h1 className={styles.title}>{t("SetupPage.title")}</h1>
        </header>
      )}
      {body}
    </PageShell>
  );
}
