/**
 * CredentialsCard — 登入憑證
 * 重設密碼、重新產生平台金鑰、匯入／移除自己的公鑰。
 * 新密碼與新私鑰只在產生後顯示一次；要再看請到總覽分頁。
 */

import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import styles from "../ResourceDetailPage.module.scss";
import MIcon from "../../../../../components/MIcon";
import Modal from "../../../../../components/Modal/Modal";
import PasswordRules from "../../../../../components/PasswordRules/PasswordRules";
import SegmentedControl from "../../../../../components/SegmentedControl/SegmentedControl";
import {
  MACHINE_PASSWORD_MAX_LENGTH,
  machinePasswordIssues,
  machinePasswordRules,
} from "../../../../../utils/machinePassword";
import LoadingState from "../../../../../components/LoadingState/LoadingState";
import ErrorState from "../../../../../components/ErrorState/ErrorState";
import NotFoundState from "../../../../../components/ErrorState/NotFoundState";
import useDialogPresence from "../../../../../hooks/useDialogPresence";
import { useToast } from "../../../../../hooks/useToast";
import { useConfirm } from "../../../../../components/ConfirmDialog/ConfirmProvider";
import { ResourcesService } from "../../../../../services/resources";
import { copyText } from "../../../../../utils/copyText";
import { downloadBlob, isNotFound } from "../../../../../services/api";
import {
  useCredentialsQuery,
  useLoadError,
  useQueryErrorEffect,
  useResourceDetailCacheUpdater,
} from "../../../../../queries/resourceDetail";

/* 與後端比對公鑰的規則一致：只看「類型 + base64」，忽略選項前綴與尾端註解。
   找不到已知類型（註解行、格式異常）時以整行當識別值，不去解析金鑰本體 */
const KEY_TYPES = new Set([
  "ssh-ed25519",
  "ssh-rsa",
  "ssh-dss",
  "ecdsa-sha2-nistp256",
  "ecdsa-sha2-nistp384",
  "ecdsa-sha2-nistp521",
  "sk-ssh-ed25519@openssh.com",
  "sk-ecdsa-sha2-nistp256@openssh.com",
  "ssh-ed25519-cert-v01@openssh.com",
  "ssh-rsa-cert-v01@openssh.com",
  "ecdsa-sha2-nistp256-cert-v01@openssh.com",
  "ecdsa-sha2-nistp384-cert-v01@openssh.com",
  "ecdsa-sha2-nistp521-cert-v01@openssh.com",
  "sk-ssh-ed25519-cert-v01@openssh.com",
  "sk-ecdsa-sha2-nistp256-cert-v01@openssh.com",
]);

function keyIdentity(key) {
  const stripped = String(key ?? "").trim();
  if (!stripped || stripped.startsWith("#")) return stripped;
  const parts = stripped.split(/\s+/);
  for (let index = 0; index < parts.length; index += 1) {
    if (KEY_TYPES.has(parts[index]) && index + 1 < parts.length) {
      return `${parts[index]} ${parts[index + 1]}`;
    }
  }
  return stripped;
}

/**
 * 重設登入密碼：先選「系統產生／自己指定」（互斥，用分段切換），再看要不要填密碼。
 * - 自己指定：規則清單逐條打勾；按送出才把沒達成的標紅（打字途中不整欄變紅）
 * - 執行中的 VM 會自動重新開機：警告做成提示塊放在按鈕正上方，按之前一定看得到
 * - 密碼欄刻意用明碼：剛設的密碼要讓人看清楚，送出後卡片上也會再顯示一次
 */
function PasswordModal({ closing, loading, willReboot, isWindows, onClose, onSubmit }) {
  const { t } = useTranslation("personal");
  const [mode, setMode] = useState("generate"); // "generate" | "custom"
  const [password, setPassword] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const inputRef = useRef(null);
  const custom = mode === "custom";
  /* Windows 會拒絕不合複雜度的密碼，重開機後就登不進去 */
  const invalid = custom && machinePasswordIssues(password, { windows: isWindows }).length > 0;
  const flagged = submitted && invalid;

  function changeMode(next) {
    setMode(next);
    setSubmitted(false);
    /* 切到自己指定就把游標放進密碼欄（等欄位掛上來） */
    if (next === "custom") requestAnimationFrame(() => inputRef.current?.focus());
  }

  function submit(e) {
    e.preventDefault();
    if (invalid) {
      setSubmitted(true);
      inputRef.current?.focus();
      return;
    }
    onSubmit(custom ? password : null);
  }

  return (
    <Modal
      as="form"
      onSubmit={submit}
      closing={closing}
      onClose={onClose}
      busy={loading}
      title={t("CredentialsCard.resetPasswordTitle")}
      actions={
        <>
          <button type="button" className={styles.btnSecondary} onClick={onClose} disabled={loading}>
            {t("CredentialsCard.cancel")}
          </button>
          <button type="submit" className={styles.btnPrimary} disabled={loading}>
            {loading
              ? t("CredentialsCard.processing")
              : t(custom ? "CredentialsCard.submitCustom" : "CredentialsCard.submitGenerate")}
          </button>
        </>
      }
    >
      <div className={styles.passwordForm}>
        <SegmentedControl
          fullWidth
          options={[
            { value: "generate", label: t("CredentialsCard.modeGenerate"), icon: "casino" },
            { value: "custom", label: t("CredentialsCard.modeCustom"), icon: "edit" },
          ]}
          value={mode}
          onChange={changeMode}
          ariaLabel={t("CredentialsCard.modeAria")}
        />
        {custom ? (
          <div className={`${styles.field} ${flagged ? styles.fieldInvalid : ""}`}>
            <label htmlFor="cred-pw">{t("CredentialsCard.newPasswordLabel")}</label>
            <input
              ref={inputRef}
              id="cred-pw"
              type="text"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              maxLength={MACHINE_PASSWORD_MAX_LENGTH}
              autoComplete="off"
              spellCheck={false}
              aria-invalid={flagged || undefined}
            />
            <PasswordRules password={password} rules={machinePasswordRules({ windows: isWindows })} invalid={flagged} />
          </div>
        ) : (
          <p className={styles.modeHint}>{t("CredentialsCard.generateHint")}</p>
        )}
        {willReboot && (
          <p className={styles.warnBlock}>
            <MIcon name="warning" size={16} />
            <span>{t("CredentialsCard.rebootWarning")}</span>
          </p>
        )}
      </div>
    </Modal>
  );
}

/* 只由 AdvancedSettingsTab 在 can_manage 時掛載，卡片內不再重複判斷權限 */
export default function CredentialsCard({ vmid, onShowOverview }) {
  const { t } = useTranslation("personal");
  const toast = useToast();
  const confirm = useConfirm();
  const detailCache = useResourceDetailCacheUpdater();
  /* 每次載入失敗都提示；第一次就失敗時換成錯誤狀態（可重試），不能讓轉圈圈一直轉 */
  const infoQuery = useCredentialsQuery(vmid);
  useQueryErrorEffect(infoQuery, (err) => {
    toast.error(err?.message ?? t("Error.generic", { ns: "common" }));
  });
  const info = infoQuery.data ?? null;
  /* 錯誤狀態在之後的重抓期間維持、不閃轉圈圈，按重試才回到載入中（見 useLoadError） */
  const { error: loadError, retry: retryInfo } = useLoadError(infoQuery);
  const loading = !info && !loadError && (infoQuery.isPending || infoQuery.isFetching);
  const [busy, setBusy] = useState(false);
  const [showPassword, setShowPassword] = useState(false);
  const passwordPresence = useDialogPresence(showPassword);
  /* 剛產生／設定的密碼或私鑰：{ kind: "password"|"key", value, stored, pendingMessage }
     stored＝平台有保管（系統產生的密碼、平台金鑰），之後到總覽還看得到；自己指定的密碼平台只存雜湊。
     pendingMessage＝還沒生效（要重新開機）時的說明；馬上生效就是 null，toast 已經講過了 */
  const [secret, setSecret] = useState(null);
  const [newKey, setNewKey] = useState("");
  const [copied, setCopied] = useState(false);
  const copiedTimerRef = useRef(null);

  /* 重設密碼、換金鑰後：這張卡與詳情（是否保管密碼）重抓；總覽帳密區的快取直接清空，
     切到總覽時不會看到舊密碼或舊私鑰 */
  const reloadAfterChange = () => Promise.all([
    detailCache.invalidateCredentials(vmid),
    detailCache.resetSshKey(vmid),
    detailCache.invalidateDetail(vmid),
  ]);
  /* 公鑰清單由回應就地更新，不必重抓 */
  const setAuthorizedKeys = (keys) => detailCache.setCredentials(
    vmid,
    (prev) => (prev ? { ...prev, authorized_keys: keys } : prev),
  );

  /* 卸載時清掉「已複製」的還原計時器，不讓已消失的元件被 setState */
  useEffect(() => () => clearTimeout(copiedTimerRef.current), []);

  /* 憑證查詢不輪詢、切回視窗也不重抓：機器可能在別處開了機，
     這裡的 running 會停在舊值。切回這個分頁時主動重抓，
     免得按鈕停用狀態與重開機警告跟著舊值走 */
  useEffect(() => {
    const refresh = () => { void detailCache.invalidateCredentials(vmid); };
    const onVisibilityChange = () => {
      if (document.visibilityState !== "hidden") refresh();
    };
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [vmid]);

  const copy = async (text) => {
    if (await copyText(text)) {
      setCopied(true);
      clearTimeout(copiedTimerRef.current);
      copiedTimerRef.current = setTimeout(() => setCopied(false), 2000);
    } else {
      toast.error(t("CredentialsCard.copyFailed"));
    }
  };

  /* 開對話框前先取一次最新狀態：重開機警告要看當下是不是執行中，
     不能用掛載時那份可能已過期的 running 判斷 */
  async function openPasswordDialog() {
    if (passwordResetBlocked) return;
    const result = await infoQuery.refetch();
    if (result?.data?.supports_password_reset === false) return;
    setShowPassword(true);
  }

  async function handleResetPassword(password) {
    setBusy(true);
    try {
      const res = await ResourcesService.resetPassword(vmid, password);
      setShowPassword(false);
      setSecret({
        kind: "password",
        value: res.password,
        stored: password == null,
        pendingMessage: res.applied_immediately ? null : res.message,
      });
      toast.success(res.message);
      await reloadAfterChange();
    } catch (err) {
      if (err?.timeout || err?.status === 408 || err?.status === 504) {
        /* 逾時不代表失敗：後端可能還在等機器重開，密碼已寫入、只是回應還沒回來。
           代理逾時回 504 也是同一種情況。關掉對話框避免重按（會撞到還在占用的租約），
           改提示稍後到總覽確認並重抓 */
        setShowPassword(false);
        toast.warning(t("CredentialsCard.resetTimeout"));
        await reloadAfterChange();
      } else {
        toast.error(err?.message ?? t("CredentialsCard.resetFailed"));
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleRegenerateKey() {
    const ok = await confirm({
      title: t("CredentialsCard.regenerateTitle"),
      /* QEMU 只改 PVE 的 sshkeys 清單，機器內的 authorized_keys 要重新開機
         並經 guest agent 清理才會移除舊金鑰，不能跟 LXC 一樣說立刻失效 */
      message: t(info?.resource_type === "qemu"
        ? "CredentialsCard.regenerateMessageQemu"
        : "CredentialsCard.regenerateMessage"),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      const res = await ResourcesService.regenerateSshKey(vmid);
      setSecret({
        kind: "key",
        value: res.ssh_private_key,
        stored: true,
        pendingMessage: res.applied_immediately ? null : res.message,
      });
      toast.success(res.message);
      await reloadAfterChange();
    } catch (err) {
      if (err?.timeout || err?.status === 408) {
        /* 逾時只代表瀏覽器等不及，後端可能還在寫容器內的金鑰：重抓憑證並提示可能仍在套用，不要當成失敗 */
        toast.warning(t("CredentialsCard.keyChangeTimeout"));
        await reloadAfterChange();
      } else {
        toast.error(err?.message ?? t("CredentialsCard.regenerateFailed"));
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleAddKey(e) {
    e.preventDefault();
    const key = newKey.trim();
    if (!key) return;
    setBusy(true);
    try {
      const res = await ResourcesService.addAuthorizedKey(vmid, key);
      await setAuthorizedKeys(res.authorized_keys);
      setNewKey("");
      toast.success(res.message);
    } catch (err) {
      if (err?.timeout || err?.status === 408) {
        /* 逾時只代表瀏覽器等不及，後端可能還在寫容器內的金鑰：重抓憑證並提示可能仍在套用，不要當成失敗 */
        toast.warning(t("CredentialsCard.keyChangeTimeout"));
        await reloadAfterChange();
      } else {
        toast.error(err?.message ?? t("CredentialsCard.addKeyFailed"));
      }
    } finally {
      setBusy(false);
    }
  }

  async function handleRemoveKey(key) {
    const ok = await confirm({
      title: t("CredentialsCard.removeKeyTitle"),
      /* 同重新產生金鑰：QEMU 的舊公鑰要重新開機並經 guest agent 清理才移除，
         還沒清理前持有私鑰的人仍可登入 */
      message: t(info?.resource_type === "qemu"
        ? "CredentialsCard.removeKeyMessageQemu"
        : "CredentialsCard.removeKeyMessage"),
      danger: true,
    });
    if (!ok) return;
    setBusy(true);
    try {
      const res = await ResourcesService.removeAuthorizedKey(vmid, key);
      await setAuthorizedKeys(res.authorized_keys);
      toast.success(res.message);
    } catch (err) {
      if (err?.timeout || err?.status === 408) {
        /* 逾時只代表瀏覽器等不及，後端可能還在寫容器內的金鑰：重抓憑證並提示可能仍在套用，不要當成失敗 */
        toast.warning(t("CredentialsCard.keyChangeTimeout"));
        await reloadAfterChange();
      } else {
        toast.error(err?.message ?? t("CredentialsCard.removeKeyFailed"));
      }
    } finally {
      setBusy(false);
    }
  }

  const platformIdentity = info?.platform_public_key ? keyIdentity(info.platform_public_key) : null;
  /* 註解行與空行不是金鑰：後端為了重寫檔案會原樣保留它們，介面上不列出來 */
  const visibleKeys = (info?.authorized_keys ?? []).filter((key) => {
    const trimmed = String(key).trim();
    return trimmed && !trimmed.startsWith("#");
  });
  const requiresRunning = info?.requires_running && !info?.running;
  const passwordResetBlocked = info?.supports_password_reset === false;
  const overviewLinkKey = info?.has_login_password
    ? "CredentialsCard.passwordWhere"
    : info?.platform_public_key
      ? "CredentialsCard.privateKeyWhere"
      : null;

  return (
    <div className={styles.card}>
      <div className={styles.cardHeader}>
        <div>
          <h2 className={styles.cardTitle}>
            <MIcon name="key" size={18} />
            {t("CredentialsCard.title")}
          </h2>
          {/* 卡片層級的說明一律放在大標下方（cardDesc），不在內文自成一行 */}
          {requiresRunning && (
            <p className={`${styles.cardDesc} ${styles.hintWarn}`}>
              <MIcon name="warning" size={14} />
              <span>{t("CredentialsCard.requiresRunning")}</span>
            </p>
          )}
          {passwordResetBlocked && (
            <p className={`${styles.cardDesc} ${styles.hintWarn}`}>
              <MIcon name="warning" size={14} />
              <span>{t("CredentialsCard.passwordResetUnsupported")}</span>
            </p>
          )}
          {info?.resource_type === "qemu" && (
            <p className={styles.cardDesc}>{t("CredentialsCard.cloudInitNote")}</p>
          )}
        </div>
        {info && (
          <div className={styles.headerActions}>
            <button type="button" className={styles.btnSecondary} disabled={busy || requiresRunning || passwordResetBlocked} onClick={openPasswordDialog}>
              <MIcon name="password" size={16} />
              {t("CredentialsCard.resetPassword")}
            </button>
            <button type="button" className={styles.btnSecondary} disabled={busy || requiresRunning} onClick={handleRegenerateKey}>
              <MIcon name="autorenew" size={16} />
              {t("CredentialsCard.regenerateKey")}
            </button>
          </div>
        )}
      </div>
      <div className={styles.cardBody}>
        {loadError && !info ? (
          isNotFound(loadError) ? <NotFoundState /> : <ErrorState onRetry={() => retryInfo()} />
        ) : loading || !info ? (
          <LoadingState text={t("CredentialsCard.loading")} />
        ) : (
          <>
            <div className={styles.factGrid}>
              <div className={styles.fact}>
                <span className={styles.factLabel}>{t("CredentialsCard.usernameLabel")}</span>
                <span className={`${styles.factValue} ${styles.credentialValue} ${styles.monoText}`}>
                  {info.username ?? t("CredentialsCard.usernameDefault")}
                </span>
              </div>
              <div className={styles.fact}>
                <span className={styles.factLabel}>{t("CredentialsCard.passwordLabel")}</span>
                <span className={`${styles.factValue} ${styles.credentialValue}`}>
                  {info.has_login_password
                    ? t("CredentialsCard.passwordStored")
                    : info.has_custom_login_password
                      ? t("CredentialsCard.passwordCustom")
                      : t("CredentialsCard.passwordUnknown")}
                </span>
                {/* 連結只承諾總覽真的查得到的東西：沒保管密碼就只提私鑰，兩者都沒有就不顯示 */}
                {onShowOverview && overviewLinkKey && (
                  <button type="button" className={styles.textLink} onClick={onShowOverview}>
                    {t(overviewLinkKey)}
                  </button>
                )}
              </div>
            </div>

            {/* 剛產生的密碼／私鑰：一般內容區塊，值本身用正常字級，複製鈕緊貼在旁邊 */}
            {secret && (
              <div className={styles.secretBox} role="status">
                <div className={styles.secretHead}>
                  <span className={styles.secretTitle}>
                    <MIcon name={secret.kind === "password" ? "password" : "key"} size={16} />
                    {t(secret.kind === "password" ? "CredentialsCard.newPasswordTitle" : "CredentialsCard.newKeyTitle")}
                  </span>
                  <span className={styles.secretNote}>
                    {t(secret.stored ? "CredentialsCard.secretStoredNote" : "CredentialsCard.secretOnceNote")}
                  </span>
                </div>
                {secret.kind === "password" ? (
                  <div className={styles.secretValueRow}>
                    <code className={styles.secretValue}>{secret.value}</code>
                    <button type="button" className={styles.btnSecondary} onClick={() => copy(secret.value)}>
                      <MIcon name={copied ? "check" : "content_copy"} size={16} />
                      {copied ? t("CredentialsCard.copied") : t("CredentialsCard.copy")}
                    </button>
                  </div>
                ) : (
                  <>
                    <pre className={styles.keyPre}>{secret.value}</pre>
                    <div className={styles.keyActions}>
                      <button type="button" className={styles.btnSecondary} onClick={() => copy(secret.value)}>
                        <MIcon name={copied ? "check" : "content_copy"} size={16} />
                        {copied ? t("CredentialsCard.copied") : t("CredentialsCard.copy")}
                      </button>
                      <button
                        type="button"
                        className={styles.btnSecondary}
                        onClick={() => downloadBlob(new Blob([secret.value], { type: "text/plain" }), `id_ed25519_vm${vmid}`)}
                      >
                        <MIcon name="download" size={16} />
                        {t("CredentialsCard.download")}
                      </button>
                    </div>
                  </>
                )}
                {secret.pendingMessage && (
                  <span className={styles.secretPending}>
                    <MIcon name="schedule" size={14} />
                    {secret.pendingMessage}
                  </span>
                )}
                <button type="button" className={`${styles.ghostBtn} ${styles.secretDone}`} onClick={() => setSecret(null)}>
                  <MIcon name="check" size={16} />
                  {t("CredentialsCard.secretDone")}
                </button>
              </div>
            )}

            {/* 機器停止時讀不到公鑰、也不能新增：整區收起，上方的「請先開機」提示已說明原因 */}
            {!requiresRunning && (
            <div className={styles.rowStack}>
              <span className={styles.factLabel}>{t("CredentialsCard.authorizedKeysLabel")}</span>
              {visibleKeys.length === 0 ? (
                <p className={styles.mutedText}>{t("CredentialsCard.noKeys")}</p>
              ) : (
                <div className={styles.keyList}>
                  {visibleKeys.map((key) => {
                    const isPlatform = platformIdentity && keyIdentity(key) === platformIdentity;
                    return (
                      <div key={key} className={styles.keyItem}>
                        <MIcon name={isPlatform ? "verified_user" : "vpn_key"} size={16} />
                        <span className={styles.keyText} title={key}>{key}</span>
                        {isPlatform ? (
                          <span className={`${styles.badge} ${styles.badge_info}`}>{t("CredentialsCard.platformKey")}</span>
                        ) : (
                          <button
                            type="button"
                            className={`${styles.rpIconBtn} ${styles.rpIconBtnDanger}`}
                            disabled={busy}
                            title={t("CredentialsCard.removeKey")}
                            onClick={() => handleRemoveKey(key)}
                          >
                            <MIcon name="delete" size={16} />
                          </button>
                        )}
                      </div>
                    );
                  })}
                </div>
              )}
              <form className={styles.inlineForm} onSubmit={handleAddKey}>
                <textarea
                  rows={2}
                  value={newKey}
                  onChange={(e) => setNewKey(e.target.value)}
                  placeholder={t("CredentialsCard.addKeyPlaceholder")}
                  disabled={busy}
                />
                <button type="submit" className={styles.btnSecondary} disabled={busy || !newKey.trim()}>
                  <MIcon name="add" size={16} />
                  {t("CredentialsCard.addKey")}
                </button>
              </form>
            </div>
            )}
          </>
        )}
      </div>

      {passwordPresence.open && (
        <PasswordModal
          closing={passwordPresence.closing}
          loading={busy}
          willReboot={info?.resource_type === "qemu" && info?.running}
          isWindows={Boolean(info?.is_windows)}
          onClose={() => setShowPassword(false)}
          onSubmit={handleResetPassword}
        />
      )}
    </div>
  );
}
