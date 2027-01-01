import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "./AccountSettingsPage.module.scss";
import MIcon from "../../../components/MIcon";
import Modal from "../../../components/Modal/Modal";
import Avatar from "../../../components/Avatar/Avatar";
import PasswordInput from "../../../components/PasswordInput/PasswordInput";
import PasswordRules from "../../../components/PasswordRules/PasswordRules";
import FileDropzone from "../../../components/FileDropzone/FileDropzone";
import TotpEnrollment from "../../../components/TotpEnrollment/TotpEnrollment";
import { useAuth } from "../../../contexts/AuthContext";
import { useUnsavedChangesOptional } from "../../../contexts/UnsavedChangesContext";
import { useToast } from "../../../hooks/useToast";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { AccountService } from "../../../services/account";
import { focusInvalidField } from "../../../utils/focusField";
import { isPasswordStrong } from "../../../utils/passwordPolicy";
import { downscaleImage } from "../../../utils/image/downscaleImage";
import AppearanceTab from "./AppearanceTab";
import AboutTab from "./AboutTab";
import { AppearanceResetButton } from "./AppearanceSettings";
import PageHeader from "../../../components/PageHeader/PageHeader";
import Tabs from "../../../components/Tabs/Tabs";
import { isAdminUser } from "../../../utils/roles";

/* 密碼與刪除帳號都屬「帳號本身」的事，跟個人資料同一個分頁直向堆疊
   （危險區域照慣例壓底）；「關於」放版本、授權與開源元件清單。
   buttonProps 的 data-guide-tab 給頁面導覽切分頁用 */
const TABS = [
  { key: "profile",    labelKey: "AccountSettingsPage.tabProfile",    icon: "person",  buttonProps: { "data-guide-tab": "account-profile" } },
  { key: "appearance", labelKey: "AccountSettingsPage.tabAppearance", icon: "palette", buttonProps: { "data-guide-tab": "account-appearance" } },
  { key: "about",      labelKey: "AccountSettingsPage.tabAbout",      icon: "info",    buttonProps: { "data-guide-tab": "account-about" } },
];

/* ── 個人資料 ───────────────────────────────────────── */

function ProfileTab({ onDirtyChange }) {
  const { t } = useTranslation("personal");
  const { user, updateUser, retrySession } = useAuth();
  const toast = useToast();
  const [editMode, setEditMode] = useState(false);
  const [saving, setSaving] = useState(false);
  const [form, setForm] = useState({
    full_name: user?.full_name ?? "",
    email: user?.email ?? "",
    avatar_url: user?.avatar_url ?? "",
  });
  const [uploading, setUploading] = useState(false);
  const [emailPending, setEmailPending] = useState("");
  /* 換信箱要先驗目前的密碼（與已啟用兩步驟驗證時的驗證碼），欄位只在
     編輯中且 Email 有改動時出現；送出後一律清掉，不留在表單上 */
  const [emailPassword, setEmailPassword] = useState("");
  const [emailCode, setEmailCode] = useState("");
  const [emailInvalid, setEmailInvalid] = useState({ password: false, code: false });
  const [emailChangeError, setEmailChangeError] = useState(null);
  const credentialRefs = { password: useRef(null), code: useRef(null) };
  /* 與兩步驟驗證區塊同一判斷：使用者資料的 totp_enabled */
  const totpEnabled = Boolean(user?.totp_enabled);

  /* 編輯中且內容與目前值不同就算未儲存：切分頁或跳離時先確認，
     不要把打到一半的修改直接卸載掉。只開啟編輯、還沒改動時不算；
     換信箱的密碼與驗證碼有輸入也算未送出 */
  const profileDirty = editMode && (
    form.full_name.trim() !== (user?.full_name ?? "")
    || form.email.trim() !== (user?.email ?? "")
    || form.avatar_url !== (user?.avatar_url ?? "")
    || Boolean(emailPassword || emailCode)
  );
  useEffect(() => {
    onDirtyChange?.(profileDirty);
    return () => onDirtyChange?.(false);
  }, [profileDirty, onDirtyChange]);

  /* 驗證連結通常在另一個分頁完成，伺服器上的 Email 已換、這個分頁的
     user 還停在舊值：視窗重新取得焦點時重抓一次，確認已等於待驗證
     的信箱就清掉提示；未完成驗證時重抓回來的仍是舊值，提示保留。 */
  useEffect(() => {
    if (!emailPending) return;
    if (user?.email && user.email.toLowerCase() === emailPending.toLowerCase()) {
      setEmailPending("");
      return;
    }
    const handleFocus = () => {
      void retrySession?.();
    };
    window.addEventListener("focus", handleFocus);
    return () => window.removeEventListener("focus", handleFocus);
  }, [emailPending, user?.email, retrySession]);

  function set(name, value) {
    setForm((prev) => ({ ...prev, [name]: value }));
  }

  function setCredential(name, value) {
    if (name === "password") setEmailPassword(value);
    else setEmailCode(value);
    setEmailInvalid((prev) => ({ ...prev, [name]: false }));
    setEmailChangeError(null);
  }

  async function handleAvatarFile(file) {
    // 拖放不受 accept 限制，非圖片先擋下，免得縮圖時才冒出看不懂的錯誤
    if (!file.type.startsWith("image/")) {
      toast.error(t("common:FileDropzone.notAnImage"));
      return;
    }
    setUploading(true);
    try {
      // 頭像顯示尺寸小，縮到 256px 再上傳
      const { blob } = await downscaleImage(file, { maxSize: 256, quality: 0.85 });
      const updated = await AccountService.uploadAvatar(blob);
      updateUser(updated);
      setForm((prev) => ({ ...prev, avatar_url: updated?.avatar_url ?? "" }));
      toast.success(t("ProfileTab.avatarUpdated"));
    } catch (err) {
      toast.error(err?.message ?? t("Error.generic", { ns: "common" }));
    } finally {
      setUploading(false);
    }
  }

  function clearEmailCredentials() {
    setEmailPassword("");
    setEmailCode("");
    setEmailInvalid({ password: false, code: false });
    setEmailChangeError(null);
  }

  function startEdit() {
    setForm({
      full_name: user?.full_name ?? "",
      email: user?.email ?? "",
      avatar_url: user?.avatar_url ?? "",
    });
    clearEmailCredentials();
    setEditMode(true);
  }

  function cancelEdit() {
    clearEmailCredentials();
    setEditMode(false);
  }

  async function handleSubmit(e) {
    e.preventDefault();
    const payload = {};
    /* 先去空白再比較與送出：只留空白時要送 null（清除姓名），
       不能把 " " 當成姓名存進去。 */
    const nextName = form.full_name.trim();
    if (nextName !== (user?.full_name ?? "")) payload.full_name = nextName || null;
    if (form.avatar_url !== (user?.avatar_url ?? "")) payload.avatar_url = form.avatar_url || null;
    const nextEmail = form.email.trim();
    /* 非 local 帳號的 Email 由登入服務管理、畫面也不給改（後端也會擋） */
    const emailChanged = user?.auth_source === "local" && nextEmail !== (user?.email ?? "");

    /* 換信箱等於換登入帳號與密碼重設收件地址：沒驗身分就能拿走帳號，
       所以要先驗目前的密碼（與已啟用兩步驟驗證時的驗證碼）才送出 */
    if (emailChanged) {
      const missing = {
        password: !emailPassword,
        code: totpEnabled && emailCode.replace(/\D/g, "").length !== 6,
      };
      if (missing.password || missing.code) {
        setEmailInvalid(missing);
        focusInvalidField((missing.password ? credentialRefs.password : credentialRefs.code).current);
        return;
      }
    }

    if (Object.keys(payload).length === 0 && !emailChanged) {
      setEditMode(false);
      return;
    }

    setSaving(true);
    try {
      if (Object.keys(payload).length) {
        const updated = await AccountService.update(payload);
        updateUser(updated);
        toast.success(t("ProfileTab.profileUpdated"));
      }
      if (emailChanged) {
        try {
          await AccountService.requestEmailChange({
            email: nextEmail,
            currentPassword: emailPassword,
            totpCode: totpEnabled ? emailCode.replace(/\D/g, "") : undefined,
          });
        } catch (err) {
          /* 密碼或驗證碼錯誤留在表單上提示：新的 Email 保留，
             密碼與驗證碼清掉，等使用者重新輸入 */
          clearEmailCredentials();
          setEmailChangeError(err?.message ?? t("ProfileTab.emailChangeFailed"));
          return;
        }
        clearEmailCredentials();
        setEmailPending(nextEmail);
        toast.success(t("ProfileTab.emailVerificationSent"));
      }
      setEditMode(false);
    } catch (err) {
      toast.error(err?.message ?? t("ProfileTab.updateFailed"));
    } finally {
      setSaving(false);
    }
  }

  const previewAvatarUrl = editMode ? form.avatar_url : user?.avatar_url;

  return (
    <div className={styles.card} data-guide="account-profile-card">
      <h2 className={styles.cardTitle}>{t("ProfileTab.title")}</h2>

      <form className={styles.form} onSubmit={handleSubmit}>
        <div className={styles.avatarRow}>
          <Avatar user={user} src={previewAvatarUrl} size={56} />
          <FileDropzone
            compact
            accept="image/*"
            uploading={uploading}
            title={t("common:FileDropzone.titleImage")}
            onFiles={([file]) => handleAvatarFile(file)}
          />
        </div>

        <label className={styles.field}>
          <span>{t("ProfileTab.nameLabel")}</span>
          {editMode ? (
            <input
              value={form.full_name}
              onChange={(e) => set("full_name", e.target.value)}
              maxLength={30}
              placeholder={t("ProfileTab.namePlaceholder")}
            />
          ) : (
            <p className={styles.readValue}>{user?.full_name || t("ProfileTab.notSet")}</p>
          )}
        </label>

        <label className={styles.field}>
          <span>{t("ProfileTab.emailLabel")}</span>
          {editMode && user?.auth_source === "local" ? (
            <input
              type="email"
              value={form.email}
              onChange={(e) => set("email", e.target.value)}
              required
            />
          ) : (
            <p className={styles.readValue}>{user?.email}</p>
          )}
          {emailPending && <small className={styles.rowMeta}>{t("ProfileTab.emailPending", { email: emailPending })}</small>}
          {user?.auth_source !== "local" && <small className={styles.rowMeta}>{t("ProfileTab.emailManaged")}</small>}
        </label>

        {/* 改 Email 時才需要驗身分：只出現目前的密碼與（啟用時）驗證碼兩個欄位，
            寫法與 autocomplete 比照下方的改密碼表單 */}
        {editMode && user?.auth_source === "local" && form.email.trim() !== (user?.email ?? "") && (
          <>
            <label className={styles.field}>
              <span>{t("ProfileTab.emailChangePasswordLabel")}</span>
              <input
                ref={credentialRefs.password}
                type="password"
                autoComplete="current-password"
                className={emailInvalid.password ? styles.fieldInvalid : undefined}
                value={emailPassword}
                onChange={(e) => setCredential("password", e.target.value)}
                placeholder="••••••••"
              />
            </label>

            {totpEnabled && (
              <label className={styles.field}>
                <span>{t("ProfileTab.emailChangeCodeLabel")}</span>
                <input
                  ref={credentialRefs.code}
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  className={emailInvalid.code ? styles.fieldInvalid : undefined}
                  value={emailCode}
                  onChange={(e) => setCredential("code", e.target.value.replace(/[^\d ]/g, ""))}
                  maxLength={7}
                  placeholder="000000"
                />
              </label>
            )}

            {emailChangeError && <em className={styles.fieldError}>{emailChangeError}</em>}
          </>
        )}

        <label className={styles.field}>
          <span>{t("ProfileTab.avatarUrlLabel")}</span>
          {editMode ? (
            <>
              <input
                type="text"
                /* 已存的 http:// 頭像不驗證：只改姓名也不該被擋；
                   一改網址就只收 https:// 或站內路徑 */
                pattern={form.avatar_url === (user?.avatar_url ?? "") ? undefined : "https://.+|/.*"}
                value={form.avatar_url}
                onChange={(e) => set("avatar_url", e.target.value)}
                placeholder="https://example.com/avatar.png"
              />
              <small className={styles.rowMeta}>{t("ProfileTab.avatarUrlHint")}</small>
            </>
          ) : (
            <p className={styles.readValue}>{user?.avatar_url || t("ProfileTab.notSet")}</p>
          )}
        </label>

        <div className={styles.formActions}>
          {editMode ? (
            <>
              <button type="button" className={styles.btnSecondary} onClick={cancelEdit} disabled={saving}>
                {t("ProfileTab.cancel")}
              </button>
              <button type="submit" className={styles.btnPrimary} disabled={saving}>
                {saving ? t("ProfileTab.saving") : t("ProfileTab.save")}
              </button>
            </>
          ) : (
            <button type="button" className={styles.btnPrimary} onClick={startEdit}>
              <MIcon name="edit" size={16} />
              {t("ProfileTab.edit")}
            </button>
          )}
        </div>
      </form>
    </div>
  );
}

/* ── 密碼 ───────────────────────────────────────────── */

function PasswordSection({ onDirtyChange }) {
  const { t } = useTranslation("personal");
  const { user } = useAuth();
  const toast = useToast();
  const [form, setForm] = useState({ current: "", next: "", confirm: "" });
  const [saving, setSaving] = useState(false);
  const [invalid, setInvalid] = useState({});
  /* 送出過且新密碼不合規則：規則清單把未滿足的項目標紅，直到成功更新為止 */
  const [rulesFlagged, setRulesFlagged] = useState(false);
  const fieldRefs = { current: useRef(null), next: useRef(null), confirm: useRef(null) };

  /* 任一欄位有輸入就算未儲存：切分頁或跳離時先確認，不要把打到一半的
     密碼直接卸載掉。放在 LDAP 提前返回之前，維持 hook 呼叫順序 */
  const passwordDirty = Boolean(form.current || form.next || form.confirm);
  useEffect(() => {
    onDirtyChange?.(passwordDirty);
    return () => onDirtyChange?.(false);
  }, [passwordDirty, onDirtyChange]);

  /* LDAP 帳號的登入密碼由目錄管理，平台存的只是隨機雜湊，這裡的表單
     填了也一定失敗；Google 帳號若已用忘記密碼設定過本地密碼仍可用，
     前端沒有「是否設過本地密碼」的欄位可區分，所以只對 LDAP 隱藏。 */
  if (user?.auth_source === "ldap") {
    return (
      <div className={styles.card} data-guide="account-password">
        <h2 className={styles.cardTitle}>{t("PasswordTab.title")}</h2>
        <p className={styles.rowMeta}>{t("PasswordTab.passwordManaged")}</p>
      </div>
    );
  }

  function set(name, value) {
    setForm((prev) => ({ ...prev, [name]: value }));
    setInvalid((prev) => ({ ...prev, [name]: false }));
  }

  const mismatch = form.confirm.length > 0 && form.next !== form.confirm;

  async function handleSubmit(e) {
    e.preventDefault();
    const missing = {
      current: !form.current,
      next: !isPasswordStrong(form.next),
      confirm: !form.confirm || form.next !== form.confirm,
    };
    if (missing.current || missing.next || missing.confirm) {
      setInvalid(missing);
      setRulesFlagged(missing.next);
      const key = ["current", "next", "confirm"].find((name) => missing[name]);
      focusInvalidField(fieldRefs[key].current);
      return;
    }
    setSaving(true);
    try {
      await AccountService.updatePassword(form.current, form.next);
      toast.success(t("PasswordTab.passwordUpdated"));
      setForm({ current: "", next: "", confirm: "" });
      setRulesFlagged(false);
    } catch (err) {
      toast.error(err?.message ?? t("PasswordTab.updateFailed"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className={styles.card} data-guide="account-password">
      <h2 className={styles.cardTitle}>{t("PasswordTab.title")}</h2>
      {user?.auth_source === "google" && (
        <p className={styles.rowMeta}>{t("PasswordTab.googleHint")}</p>
      )}

      <form className={styles.form} onSubmit={handleSubmit}>
        <label className={styles.field}>
          <span>{t("PasswordTab.currentLabel")}</span>
          {/* 目前密碼只驗身分，不提供顯示／隱藏切換（眼睛鈕只留給要核對輸入的新密碼） */}
          <input
            ref={fieldRefs.current}
            type="password"
            autoComplete="current-password"
            className={invalid.current ? styles.fieldInvalid : undefined}
            value={form.current}
            onChange={(e) => set("current", e.target.value)}
            placeholder="••••••••"
          />
        </label>

        <label className={styles.field}>
          <span>{t("PasswordTab.newLabel")}</span>
          <PasswordInput
            ref={fieldRefs.next}
            className={invalid.next ? styles.fieldInvalid : undefined}
            value={form.next}
            onChange={(e) => set("next", e.target.value)}
            placeholder={t("PasswordTab.newPlaceholder")}
          />
          <PasswordRules password={form.next} invalid={rulesFlagged} />
        </label>

        <label className={styles.field}>
          <span>{t("PasswordTab.confirmLabel")}</span>
          <PasswordInput
            ref={fieldRefs.confirm}
            className={invalid.confirm ? styles.fieldInvalid : undefined}
            value={form.confirm}
            onChange={(e) => set("confirm", e.target.value)}
            placeholder={t("PasswordTab.confirmPlaceholder")}
          />
          {mismatch && <em className={styles.fieldError}>{t("PasswordTab.mismatch")}</em>}
        </label>

        <div className={styles.formActions}>
          <button type="submit" className={styles.btnPrimary} disabled={saving}>
            {saving ? t("PasswordTab.updating") : t("PasswordTab.updatePassword")}
          </button>
        </div>
      </form>
    </div>
  );
}

/* ── 兩步驟驗證 ─────────────────────────────────────── */

function TwoFactorSection() {
  const { t } = useTranslation("personal");
  const { user, updateUser } = useAuth();
  const toast = useToast();
  const enabled = Boolean(user?.totp_enabled);
  /* 管理員在使用者資料勾了「強制兩步驟驗證」時不能自行停用 */
  const enforced = Boolean(user?.totp_required);
  const [dialog, setDialog] = useState(null); // null | "enable" | "disable"
  const presence = useDialogPresence(dialog);
  const [code, setCode] = useState("");
  const [disabling, setDisabling] = useState(false);
  const codeRef = useRef(null);
  const refocusRef = useRef(false);

  function closeDialog() {
    if (disabling) return;
    setDialog(null);
    setCode("");
  }

  function handleEnabled() {
    updateUser({ totp_enabled: true, totp_setup_required: false });
    toast.success(t("TwoFactorSection.enabledToast"));
    setDialog(null);
  }

  async function handleDisable(e) {
    e.preventDefault();
    const digits = code.replace(/\D/g, "");
    if (digits.length !== 6) {
      codeRef.current?.focus();
      return;
    }
    setDisabling(true);
    try {
      await AccountService.disableTotp(digits);
      updateUser({ totp_enabled: false });
      toast.success(t("TwoFactorSection.disabledToast"));
      setDialog(null);
      setCode("");
    } catch (err) {
      toast.error(err?.message ?? t("TwoFactorSection.codeInvalid"));
      setCode("");
      /* 此刻輸入框仍是 disabled（disabling），focus 無效；等 disabling
         解除後再聚焦，與 TotpEnrollment 的處理方式相同。 */
      refocusRef.current = true;
    } finally {
      setDisabling(false);
    }
  }

  useEffect(() => {
    if (!disabling && refocusRef.current) {
      refocusRef.current = false;
      codeRef.current?.focus();
    }
  }, [disabling]);

  const activeDialog = presence.item;

  return (
    <>
      <div className={styles.card} data-guide="account-two-factor">
        <h2 className={styles.cardTitle}>{t("TwoFactorSection.title")}</h2>

        <div className={styles.twoFactorStatus}>
          <div className={styles.twoFactorText}>
            <strong>
              {enabled ? t("TwoFactorSection.statusOn") : t("TwoFactorSection.statusOff")}
            </strong>
            <span>
              {enabled ? t("TwoFactorSection.descOn") : t("TwoFactorSection.descOff")}
            </span>
          </div>
        </div>

        <div className={styles.formActions}>
          {enabled ? (
            <button
              type="button"
              className={styles.btnSecondary}
              onClick={() => setDialog("disable")}
              disabled={enforced}
              title={enforced ? t("TwoFactorSection.enforcedHint") : undefined}
            >
              {t("TwoFactorSection.disable")}
            </button>
          ) : (
            <button type="button" className={styles.btnPrimary} onClick={() => setDialog("enable")}>
              {t("TwoFactorSection.enable")}
            </button>
          )}
        </div>
        {enabled && enforced && (
          <p className={styles.twoFactorHint}>{t("TwoFactorSection.enforcedHint")}</p>
        )}
      </div>

      {activeDialog === "enable" && (
        <TotpEnrollment onConfirmed={handleEnabled} onCancel={closeDialog}>
          {({ content, actions, busy }) => (
            <Modal
              closing={presence.closing}
              onClose={closeDialog}
              busy={busy}
              closeButton
              size="md"
              title={t("TwoFactorSection.enableTitle")}
              closeProps={{ "aria-label": t("TwoFactorSection.close") }}
              actions={actions}
            >
              {content}
            </Modal>
          )}
        </TotpEnrollment>
      )}

      {activeDialog === "disable" && (
        <Modal
          as="form"
          onSubmit={handleDisable}
          closing={presence.closing}
          onClose={closeDialog}
          busy={disabling}
          closeButton
          role="alertdialog"
          icon={<span className={styles.confirmTitleIcon}><MIcon name="warning" size={20} /></span>}
          title={t("TwoFactorSection.disableTitle")}
          description={t("TwoFactorSection.disableDesc")}
          actions={
            <>
              <button
                type="button"
                className={styles.btnSecondary}
                onClick={closeDialog}
                disabled={disabling}
              >
                {t("TwoFactorSection.cancel")}
              </button>
              <button
                type="submit"
                className={styles.btnDanger}
                disabled={disabling || code.replace(/\D/g, "").length !== 6}
              >
                {disabling ? t("TwoFactorSection.disabling") : t("TwoFactorSection.confirmDisable")}
              </button>
            </>
          }
        >
          <input
            ref={codeRef}
            className={`${styles.confirmInput} ${styles.otpInput}`}
            type="text"
            inputMode="numeric"
            autoComplete="one-time-code"
            maxLength={7}
            placeholder="000000"
            value={code}
            onChange={(e) => setCode(e.target.value.replace(/[^\d ]/g, ""))}
            disabled={disabling}
            autoFocus
          />
        </Modal>
      )}
    </>
  );
}

/* ── 危險區域 ───────────────────────────────────────── */

function DangerZoneSection() {
  const { t } = useTranslation("personal");
  const { user, logout } = useAuth();
  const isAdmin = isAdminUser(user);
  const toast = useToast();
  const [showConfirm, setShowConfirm] = useState(false);
  const confirmDialog = useDialogPresence(showConfirm);
  const [confirmText, setConfirmText] = useState("");
  const [deleting, setDeleting] = useState(false);
  const confirmWord = t("DangerZoneTab.confirmWord");

  /* 關閉一律清掉輸入：否則打完確認字再取消，下次開啟按鈕已是可按狀態 */
  function closeConfirm() {
    if (deleting) return;
    setShowConfirm(false);
    setConfirmText("");
  }

  async function handleDelete() {
    setDeleting(true);
    try {
      await AccountService.delete();
      toast.success(t("DangerZoneTab.accountDeleted"));
      logout();
    } catch (err) {
      /* 後端拒絕（例如仍持有已開通的機器）：提示後把確認框收起來，
         不然使用者看到錯誤卻還停在「確定刪除」的畫面上（2026-11-06 ntub 實測） */
      toast.error(err?.message ?? t("DangerZoneTab.deleteFailed"));
      setDeleting(false);
      setShowConfirm(false);
      setConfirmText("");
    }
  }

  return (
    <>
      <div className={`${styles.card} ${styles.dangerCard}`} data-guide="account-delete">
        <h2 className={styles.cardTitle}>{t("DangerZoneTab.title")}</h2>
        <p className={styles.dangerDesc}>
          {t("DangerZoneTab.descPart1")}<strong>{t("DangerZoneTab.descBold")}</strong>{t("DangerZoneTab.descPart2")}
        </p>
        <div className={styles.formActions}>
          <button
            type="button"
            className={styles.btnDanger}
            onClick={() => setShowConfirm(true)}
            disabled={isAdmin}
            title={isAdmin ? t("DangerZoneTab.adminCannotDelete") : undefined}
          >
            {t("DangerZoneTab.deleteAccount")}
          </button>
        </div>
        {isAdmin && <p className={styles.rowMeta}>{t("DangerZoneTab.adminCannotDelete")}</p>}
      </div>

      {confirmDialog.open && (
        /* 共用 Modal 會 portal 到 body，不受 .dangerCard 的 backdrop-filter 影響 */
        <Modal
          closing={confirmDialog.closing}
          onClose={closeConfirm}
          busy={deleting}
          role="alertdialog"
          icon={<span className={styles.confirmTitleIcon}><MIcon name="warning" size={20} /></span>}
          title={t("DangerZoneTab.confirmTitle")}
          description={
            <>
              {t("DangerZoneTab.confirmDescPart1")}<strong>{t("DangerZoneTab.confirmDescBold")}</strong>{t("DangerZoneTab.confirmDescPart2")} <code className={styles.confirmWord}>{confirmWord}</code> {t("DangerZoneTab.confirmDescPart3")}
            </>
          }
          actions={
            <>
              <button
                type="button"
                className={styles.btnSecondary}
                onClick={closeConfirm}
                disabled={deleting}
              >
                {t("DangerZoneTab.cancel")}
              </button>
              <button
                type="button"
                className={styles.btnDanger}
                disabled={confirmText !== confirmWord || deleting}
                onClick={handleDelete}
              >
                {deleting ? t("DangerZoneTab.deleting") : t("DangerZoneTab.confirmDelete")}
              </button>
            </>
          }
        >
          <input
            className={styles.confirmInput}
            value={confirmText}
            onChange={(e) => setConfirmText(e.target.value)}
            placeholder={t("DangerZoneTab.confirmPlaceholder", { word: confirmWord })}
            disabled={deleting}
            autoFocus
          />
        </Modal>
      )}
    </>
  );
}

/* ── Page ───────────────────────────────────────────── */

export default function AccountSettingsPage() {
  const { t } = useTranslation("personal");
  const [activeTab, setActiveTab] = useState("profile");
  /* 換分頁會卸載目前分頁（打到一半的回饋就沒了）：有未送出的內容先問，跟側欄導覽同一套 */
  const unsaved = useUnsavedChangesOptional();
  /* 個人資料與密碼兩個表單同時掛著，守衛只有一個 dirty 值：
     各自回報後在這裡聚合，否則後掛載的表單會把前一個的登記蓋掉 */
  const [profileDirty, setProfileDirty] = useState(false);
  const [passwordDirty, setPasswordDirty] = useState(false);
  const handleProfileDirty = useCallback((dirty) => setProfileDirty(dirty), []);
  const handlePasswordDirty = useCallback((dirty) => setPasswordDirty(dirty), []);
  useEffect(() => {
    unsaved?.setDirty(profileDirty || passwordDirty);
  }, [profileDirty, passwordDirty, unsaved]);
  useEffect(() => () => unsaved?.setDirty(false), [unsaved]);
  const switchTab = async (key) => {
    if (key === activeTab) return;
    if (unsaved && !(await unsaved.confirmLeave())) return;
    setActiveTab(key);
  };

  return (
    <div className={styles.page}>
      <PageHeader title={t("AccountSettingsPage.title")} />

      {/* 分頁列：外觀分頁的「重設為系統預設值」放右側，一進頁面就看得到
          （原本壓在表單最底，使用者反映會直接忽略） */}
      <div className={styles.tabBar} data-guide="account-tabs">
        <Tabs
          options={TABS.map((tab) => ({
            value: tab.key,
            label: t(tab.labelKey),
            icon: tab.icon,
            buttonProps: tab.buttonProps,
          }))}
          value={activeTab}
          onChange={switchTab}
          ariaLabel={t("AccountSettingsPage.title")}
        />
        {activeTab === "appearance" && <AppearanceResetButton />}
      </div>

      <div className={styles.content}>
        {activeTab === "profile" && (
          <div className={styles.profileGrid}>
            <ProfileTab onDirtyChange={handleProfileDirty} />
            <div className={styles.profileSide}>
              <PasswordSection onDirtyChange={handlePasswordDirty} />
              <TwoFactorSection />
            </div>
            {/* 寬螢幕排在左欄個資卡下方，窄螢幕照 DOM 順序壓在最底 */}
            <DangerZoneSection />
          </div>
        )}
        {activeTab === "appearance" && <AppearanceTab />}
        {activeTab === "about" && <AboutTab />}
      </div>
    </div>
  );
}
