import { useState } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../../../components/MIcon";
import PasswordRules from "../../../components/PasswordRules/PasswordRules";
import { AccountService } from "../../../services/account";
import { isPasswordStrong } from "../../../utils/passwordPolicy";
import { useOctoScene, useOctoSubmit } from "../octoMood";
import BackButton from "./BackButton";
import PasswordField from "./PasswordField";
import styles from "../LoginPage.module.scss";

/** 重設密碼：從重設信的連結（帶 token）進來，設定新密碼 */
export default function ResetView({ token, onDone }) {
  const { t } = useTranslation("login");
  const { loading, error, fail, run } = useOctoSubmit();
  useOctoScene("reset");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const [success, setSuccess] = useState(false);
  // 連結過期或已用過時，在這裡直接重新寄一封，不必自己改網址
  const [requestEmail, setRequestEmail] = useState("");
  const [requestLoading, setRequestLoading] = useState(false);
  const [requestError, setRequestError] = useState("");
  const [requestSent, setRequestSent] = useState(false);
  // 只有伺服器拒絕連結（400，例如 token 過期或已用過）才顯示重新寄送；
  // 本地檢查的錯誤（密碼不符規則、兩次密碼不一致）連結仍有效，不該顯示
  const [linkRejected, setLinkRejected] = useState(false);

  const handleSubmit = async (e) => {
    e.preventDefault();
    setSubmitted(true);
    setLinkRejected(false);
    if (!isPasswordStrong(password)) {
      fail(t("PasswordRules.notMet", { ns: "common" }));
      return;
    }
    if (password !== confirm) {
      fail(t("LoginPage.passwordMismatch"));
      return;
    }
    const { ok } = await run(
      async () => {
        try {
          return await AccountService.resetPassword(token, password);
        } catch (err) {
          if (err?.status === 400) setLinkRejected(true);
          throw err;
        }
      },
      t("LoginPage.resetPasswordErrorDefault"),
    );
    if (ok) setSuccess(true);
  };

  const handleRequestReset = async (e) => {
    e.preventDefault();
    setRequestError("");
    setRequestSent(false);
    setRequestLoading(true);
    try {
      await AccountService.requestPasswordRecovery(requestEmail);
      setRequestSent(true);
    } catch (err) {
      setRequestError(err?.message ?? t("LoginPage.forgotPasswordErrorDefault"));
    } finally {
      setRequestLoading(false);
    }
  };

  return (
    <>
      <BackButton onClick={onDone} disabled={loading}>
        {t("LoginPage.backToLogin")}
      </BackButton>
      <h1 className={styles.title}>{t("LoginPage.resetPasswordTitle")}</h1>

      {success ? (
        <div className={styles.successBox}>
          <MIcon name="check_circle" size={32} />
          <p>{t("LoginPage.resetPasswordSuccess")}</p>
          <button type="button" className={styles.btn} onClick={onDone}>
            {t("LoginPage.goToLogin")}
          </button>
        </div>
      ) : (
        <>
        <form className={styles.form} onSubmit={handleSubmit}>
          <PasswordField
            id="reset-password"
            label={t("LoginPage.newPasswordLabel")}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            disabled={loading}
          >
            <PasswordRules password={password} invalid={submitted} />
          </PasswordField>

          <PasswordField
            id="reset-confirm"
            label={t("LoginPage.confirmNewPasswordLabel")}
            value={confirm}
            onChange={(e) => setConfirm(e.target.value)}
            disabled={loading}
            placeholder={t("LoginPage.confirmNewPasswordPlaceholder")}
          />

          {error && <p className={styles.error}>{error}</p>}

          <button type="submit" className={styles.btn} disabled={loading}>
            {loading ? t("LoginPage.updating") : t("LoginPage.updatePassword")}
          </button>
        </form>

        {linkRejected && (
          <form className={styles.form} onSubmit={handleRequestReset}>
            <div className={styles.field}>
              <label htmlFor="reset-request-email">{t("LoginPage.emailLabel")}</label>
              <input
                id="reset-request-email"
                type="email"
                placeholder={t("LoginPage.emailPlaceholderExample")}
                value={requestEmail}
                onChange={(e) => setRequestEmail(e.target.value)}
                disabled={requestLoading}
                required
              />
            </div>

            {requestError && <p className={styles.error}>{requestError}</p>}
            {requestSent ? (
              <p className={styles.hint}>{t("LoginPage.resetLinkSent")}</p>
            ) : (
              <button type="submit" className={styles.btn} disabled={requestLoading}>
                {requestLoading ? t("LoginPage.sending") : t("LoginPage.requestNewResetLink")}
              </button>
            )}
          </form>
        )}
        </>
      )}
    </>
  );
}
