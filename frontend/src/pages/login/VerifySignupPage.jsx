import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import PasswordRules from "../../components/PasswordRules/PasswordRules";
import { AccountService } from "../../services/account";
import { isPasswordStrong } from "../../utils/passwordPolicy";
import { useOctoSubmit } from "./octoMood";
import PageShell from "./PageShell";
import PasswordField from "./views/PasswordField";
import styles from "./LoginPage.module.scss";

function VerifySignupBody() {
  const { t } = useTranslation("login");
  const { loading, error, fail, run, setError } = useOctoSubmit();
  const [token, setToken] = useState(null);
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [outcome, setOutcome] = useState(""); // "" | "success" | "pending_review"
  const [submitted, setSubmitted] = useState(false);
  const tokenRef = useRef(null);

  /* token 在 hash 裡，同一個分頁再貼上新連結時瀏覽器只做錨點跳轉、元件不會重新掛載，
     所以要監聽 hashchange：換到新 token 時換掉 state，並清掉上一個 token 留下的
     結果、錯誤與已輸入的密碼。replaceState 清 hash 不會觸發 hashchange，不會自己重入。 */
  useEffect(() => {
    const applyHashToken = () => {
      const url = new URL(window.location.href);
      const nextToken = new URLSearchParams(url.hash.slice(1)).get("token") || "";
      /* 已持有 token 時又收到空 hash（例如清 hash 的動作觸發的事件）不要把 token 洗掉 */
      if (!nextToken && tokenRef.current) return;
      url.hash = "";
      window.history.replaceState(window.history.state, "", url);
      if (nextToken === tokenRef.current) return;
      tokenRef.current = nextToken;
      setToken(nextToken);
      setOutcome("");
      setSubmitted(false);
      setPassword("");
      setConfirm("");
      setError("");
    };
    applyHashToken();
    window.addEventListener("hashchange", applyHashToken);
    return () => window.removeEventListener("hashchange", applyHashToken);
  }, [setError]);

  const submit = async (event) => {
    event.preventDefault();
    setSubmitted(true);
    if (!isPasswordStrong(password)) {
      fail(t("PasswordRules.notMet", { ns: "common" }));
      return;
    }
    if (password !== confirm) {
      fail(t("LoginPage.verifySignupMismatch"));
      return;
    }
    const { ok, result } = await run(
      () => AccountService.confirmSignup(token, password),
      t("LoginPage.verifySignupFailed"),
    );
    if (ok) setOutcome(result.message === "pending_review" ? "pending_review" : "success");
  };

  return (
    <>
      <h1 className={styles.title}>{t("LoginPage.verifySignupTitle")}</h1>
      {outcome ? (
        <p className={styles.successBox} role="status">
          {t(outcome === "pending_review" ? "LoginPage.verifySignupPendingReview" : "LoginPage.verifySignupSuccess")}
        </p>
      ) : token ? (
        <>
          <p className={styles.lead}>{t("LoginPage.verifySignupSetPassword")}</p>
          <form className={styles.form} onSubmit={submit}>
            <PasswordField
              id="signup-password"
              label={t("LoginPage.passwordLabel")}
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              disabled={loading}
            >
              <PasswordRules password={password} invalid={submitted} />
            </PasswordField>
            <PasswordField
              id="signup-confirm"
              label={t("LoginPage.confirmPasswordLabel")}
              value={confirm}
              onChange={(event) => setConfirm(event.target.value)}
              disabled={loading}
            />
            {error && <p className={styles.error} role="alert">{error}</p>}
            <button className={styles.btn} type="submit" disabled={loading}>
              {loading ? t("LoginPage.verifySignupChecking") : t("LoginPage.verifySignupActivate")}
            </button>
          </form>
        </>
      ) : token === null ? (
        <p className={styles.lead} role="status">{t("LoginPage.verifySignupChecking")}</p>
      ) : (
        <p className={styles.error} role="alert">{t("LoginPage.verifySignupFailed")}</p>
      )}
      <p className={styles.footerText}>
        <a className={styles.link} href="/login">{t("LoginPage.backToLogin")}</a>
      </p>
    </>
  );
}

/** 註冊驗證信的連結（/verify-signup#token=…）：驗證信箱並設定密碼 */
export default function VerifySignupPage() {
  return (
    <PageShell scene="verify">
      <VerifySignupBody />
    </PageShell>
  );
}
