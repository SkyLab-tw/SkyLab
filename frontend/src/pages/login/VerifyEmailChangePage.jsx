import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useAuth } from "../../contexts/AuthContext";
import { AccountService } from "../../services/account";
import { useOctoMood } from "./octoMood";
import PageShell from "./PageShell";
import styles from "./LoginPage.module.scss";

/* 驗證狀態 → 章魚心情 */
const STATUS_MOOD = { checking: "thinking", success: "done", error: "error" };

/* 把後端的錯誤轉成畫面訊息與是否可以再送一次。
   只有 400（連結無效或已過期）與 409 的具體原因（如新信箱已被使用）重送不會改變結果；
   逾時、網路中斷與 5xx、429 屬於暫時性的失敗，保留 token 讓使用者可以再送一次。
   sessionChanged／unknownOutcome 表示請求途中本機 session 被清掉，結果無法確認，
   只能請使用者重新登入後再看信箱是否已更新。 */
function describeError(err, t) {
  if (err?.unknownOutcome || err?.sessionChanged) {
    return { message: t("ProfileTab.emailVerifySessionChanged"), retryable: false };
  }
  if (err?.status === 400) {
    return { message: t("ProfileTab.emailVerifyFailed"), retryable: false };
  }
  if (err?.status === 429) {
    return { message: t("ProfileTab.emailVerifyRateLimited"), retryable: true };
  }
  if (err?.timeout || err?.status === 408 || !err?.status || err.status >= 500) {
    return { message: t("ProfileTab.emailVerifyRetryable"), retryable: true };
  }
  if (err?.message) {
    return { message: err.message, retryable: false };
  }
  return { message: t("ProfileTab.emailVerifyFailed"), retryable: false };
}

function VerifyEmailChangeBody() {
  const { t } = useTranslation("personal");
  const { user } = useAuth();
  const { setMood } = useOctoMood();
  const [status, setStatus] = useState("checking");
  const [errorMessage, setErrorMessage] = useState("");
  const [retryable, setRetryable] = useState(false);
  const [token, setToken] = useState(null);
  const attemptingRef = useRef(false);
  const attemptRef = useRef(null);

  const attempt = useCallback(async (tokenValue) => {
    if (!tokenValue || attemptingRef.current) return;
    attemptingRef.current = true;
    setStatus("checking");
    setErrorMessage("");
    setRetryable(false);
    try {
      await AccountService.confirmEmailChange(tokenValue);
      setStatus("success");
    } catch (err) {
      const described = describeError(err, t);
      setErrorMessage(described.message);
      setRetryable(described.retryable);
      setStatus("error");
    } finally {
      attemptingRef.current = false;
    }
  }, [t]);
  /* 掛載只取一次 token：attempt 的參照隨 t 變化，不能放進掛載 effect 的依賴，
     否則重跑時網址上的 token 已經清掉，會把正在驗證的狀態蓋成錯誤 */
  attemptRef.current = attempt;

  useEffect(() => {
    const url = new URL(window.location.href);
    const tokenValue = url.searchParams.get("token");
    /* token 只從網址取一次並存進 state，送出前就清掉網址上的參數；
       重試用 state 裡的 token，不用重新整理或再點一次信中的連結 */
    url.searchParams.delete("token");
    window.history.replaceState(window.history.state, "", url);
    if (!tokenValue) {
      setErrorMessage(t("ProfileTab.emailVerifyFailed"));
      setRetryable(false);
      setStatus("error");
      return;
    }
    setToken(tokenValue);
    void attemptRef.current?.(tokenValue);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    setMood(STATUS_MOOD[status]);
  }, [status, setMood]);

  return (
    <>
      <h1 className={styles.title}>{t("ProfileTab.emailVerifyTitle")}</h1>
      <p className={styles.lead} role="status">
        {status === "checking"
          ? t("ProfileTab.emailVerifying")
          : status === "success"
            ? t("ProfileTab.emailVerified")
            : errorMessage}
      </p>
      {status === "error" && retryable && token && (
        <button className={styles.btn} type="button" onClick={() => void attempt(token)}>
          {t("ProfileTab.emailVerifyRetry")}
        </button>
      )}
      <p className={styles.footerText}>
        <a className={styles.link} href={user ? "/account" : "/login"}>{t("ProfileTab.emailVerifyContinue")}</a>
      </p>
    </>
  );
}

/** 換信箱驗證信的連結（/verify-email-change?token=…） */
export default function VerifyEmailChangePage() {
  return (
    <PageShell scene="verify">
      <VerifyEmailChangeBody />
    </PageShell>
  );
}
