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
  const tokenRef = useRef(null);
  const pendingTokenRef = useRef(null);
  const inFlightTokenRef = useRef(null);

  const attempt = useCallback(async (tokenValue) => {
    if (!tokenValue) return;
    if (attemptingRef.current) {
      /* 驗證進行中換了新連結時記下最新的 token，等目前的請求結束後再驗證，
         同一個 token 不重複送出 */
      if (tokenValue !== inFlightTokenRef.current) {
        pendingTokenRef.current = tokenValue;
      }
      return;
    }
    inFlightTokenRef.current = tokenValue;
    attemptingRef.current = true;
    setStatus("checking");
    setErrorMessage("");
    setRetryable(false);
    let succeeded = false;
    let failure = null;
    try {
      await AccountService.confirmEmailChange(tokenValue);
      succeeded = true;
    } catch (err) {
      failure = err;
    }
    attemptingRef.current = false;
    inFlightTokenRef.current = null;
    const pendingToken = pendingTokenRef.current;
    pendingTokenRef.current = null;
    if (pendingToken && pendingToken !== tokenValue) {
      /* 有較新的 token 等著驗證時，舊請求的結果不顯示，直接接著驗證新的 */
      void attemptRef.current?.(pendingToken);
      return;
    }
    if (succeeded) {
      setStatus("success");
    } else {
      const described = describeError(failure, t);
      setErrorMessage(described.message);
      setRetryable(described.retryable);
      setStatus("error");
    }
  }, [t]);
  /* 掛載只取一次 token：attempt 的參照隨 t 變化，所以取 token 的動作
     經 attemptRef 呼叫，不把 attempt 放進 effect 的依賴，否則重跑時
     網址上的 token 已經清掉，會把正在驗證的狀態蓋成錯誤 */
  useEffect(() => {
    attemptRef.current = attempt;
  }, [attempt]);

  useEffect(() => {
    /* token 先讀 URL 片段（#token=，新信件；片段不會送到伺服器），
       沒有再讀舊連結的 ?token=。取過的 token 只存進 state，送出前就
       把兩種位置的 token 都從網址清掉；重試用 state 裡的 token，不用
       重新整理或再點一次信中的連結。 */
    const takeTokenFromUrl = () => {
      const url = new URL(window.location.href);
      const tokenValue =
        new URLSearchParams(url.hash.replace(/^#/, "")).get("token") ||
        url.searchParams.get("token") ||
        "";
      url.searchParams.delete("token");
      const hashParams = new URLSearchParams(url.hash.replace(/^#/, ""));
      hashParams.delete("token");
      const remainingHash = hashParams.toString();
      url.hash = remainingHash ? `#${remainingHash}` : "";
      window.history.replaceState(window.history.state, "", url);
      if (!tokenValue) {
        /* 已持有 token 時又收到空 hash（例如清 hash 的動作觸發的事件）
           不要把已取到的 token 洗掉 */
        if (tokenRef.current) return;
        setErrorMessage(t("ProfileTab.emailVerifyFailed"));
        setRetryable(false);
        setStatus("error");
        return;
      }
      if (tokenValue === tokenRef.current) return;
      tokenRef.current = tokenValue;
      setToken(tokenValue);
      void attemptRef.current?.(tokenValue);
    };
    takeTokenFromUrl();
    /* 同一個分頁再貼上新連結時瀏覽器只做錨點跳轉、元件不會重新掛載，
       所以要監聽 hashchange：換到新 token 時重新驗證。replaceState
       清 hash 不會觸發 hashchange，不會自己重入。 */
    window.addEventListener("hashchange", takeTokenFromUrl);
    return () => window.removeEventListener("hashchange", takeTokenFromUrl);
  }, [t]);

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

/** 換信箱驗證信的連結（/verify-email-change#token=…，舊信件為 ?token=…） */
export default function VerifyEmailChangePage() {
  return (
    <PageShell scene="verify">
      <VerifyEmailChangeBody />
    </PageShell>
  );
}
