/**
 * AuthContext.jsx
 * 提供全域認證狀態，並區分「登入確實失效」與「暫時無法連線」。
 */

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";
import { useTranslation } from "react-i18next";
import { AuthStorage, loginLdap, loginTotp, turnstileHeaders } from "../services/auth";
import { apiPost, apiPostForm, refreshTokens } from "../services/api";
import {
  AuthSessionStatus,
  restoreStoredSession,
} from "../services/authSession";
import { unsubscribePush } from "../services/webPush";
import { AiAssistantService } from "../services/aiAssistant";
import { clearAssistantChats } from "../utils/assistantChatStorage";
import { queryClient } from "../queries/queryClient";

const AuthContext = createContext(null);

/** access token 到期前多久觸發續期 */
const REFRESH_MARGIN_MS = 60 * 1000;
/** 依 exp 排程的下一次續期至少隔這麼久，避免本機時鐘快過 token 效期時連續續期。 */
const REFRESH_MIN_DELAY_MS = 30 * 1000;
/** setTimeout 的延遲上限（2^31-1 毫秒），超過會被瀏覽器當成立即觸發。 */
const MAX_TIMER_DELAY_MS = 2_147_483_647;
/**
 * 暫時無法 refresh 時保留 session，稍後再試。第一次重試要快：refresh 請求
 * 逾時（15 秒）後若還要等 30 秒，距離後端第一次兌換已超過重用寬限期（30 秒），
 * 會被當成已撤銷而登出。之後再逐漸退避到上限。
 */
const REFRESH_RETRY_INITIAL_MS = 5 * 1000;
const REFRESH_RETRY_MAX_MS = 30 * 1000;
const REFRESH_WARNING_ID = "auth-refresh-unavailable";

function nextRefreshRetryDelay(attempt) {
  return Math.min(REFRESH_RETRY_INITIAL_MS * 2 ** attempt, REFRESH_RETRY_MAX_MS);
}

function clampExpiryDelay(rawDelayMs) {
  return Math.min(Math.max(rawDelayMs, REFRESH_MIN_DELAY_MS), MAX_TIMER_DELAY_MS);
}

/**
 * 登入後的服務檢查畫面：每次「登入」才跑一次（重新整理、其他分頁同步不算）。
 * 旗標放 sessionStorage，學生卡在「請通知管理員」時重新整理也不會直接略過。
 */
const LOGIN_PREFLIGHT_KEY = "skylab:login-preflight";

function readLoginPreflightFlag() {
  try {
    return sessionStorage.getItem(LOGIN_PREFLIGHT_KEY) === "1";
  } catch {
    return false;
  }
}

function writeLoginPreflightFlag(pending) {
  try {
    if (pending) sessionStorage.setItem(LOGIN_PREFLIGHT_KEY, "1");
    else sessionStorage.removeItem(LOGIN_PREFLIGHT_KEY);
  } catch {
    // 無法存取 sessionStorage（隱私模式等）：只靠記憶體狀態
  }
}

const INITIAL_SESSION = {
  status: AuthSessionStatus.CHECKING,
  sessionId: null,
  user: null,
  error: null,
  /* 主動登出（logout）才設 true：未登入的萬用路由看到時不把目前路徑記成登入後
     要回的 from。登入過期不設，同一人重新登入仍要回到原頁。 */
  signedOut: false,
  /* 登入過期時記下過期前的使用者 id：未登入的萬用路由帶進 /login 的 state，
     登入後若換了帳號就不要回到前一個人的頁面。登入成功時清掉。 */
  expiredUserId: null,
};

export function AuthProvider({ children }) {
  const { t } = useTranslation("common");
  /* t 的參照在換語言時會換新；存進 ref 讓依賴 t 的 callback 保持穩定，
     換語言不該重新驗證 session。 */
  const tRef = useRef(t);
  useEffect(() => {
    tRef.current = t;
  }, [t]);
  const [session, setSession] = useState(INITIAL_SESSION);
  const [loginPreflightPending, setLoginPreflightPending] = useState(readLoginPreflightFlag);
  const expiryTimerRef = useRef(null);
  const refreshGenerationRef = useRef(0);
  const sessionAbortRef = useRef(null);
  /** 依身分快取的資料（AI 畫面清單等）目前屬於哪個 session。 */
  const cachedSessionRef = useRef(null);
  /** 尚未被一次成功驗證確認過的 updateUser patch（依序記錄），驗證結果回來時
      用來避免較舊的 /users/me 快照蓋掉驗證期間寫入的較新資料。 */
  const pendingUserPatchesRef = useRef([]);

  /** 登出或換 session 時清掉依身分快取的資料，免得下一個帳號沿用上一個的內容。 */
  const syncIdentityCaches = useCallback((sessionId) => {
    const previous = cachedSessionRef.current;
    /* AI 助手的對話存在 sessionStorage，重新整理後要還在：重新整理後第一次還原 session
       （previous 還是 null）不清，確定沒有登入身分（登出、token 失效）或同一個分頁換了帳號才清 */
    if (sessionId === null || (previous !== null && previous !== sessionId)) clearAssistantChats();
    if (previous === sessionId) return;
    cachedSessionRef.current = sessionId;
    AiAssistantService.resetSurfaces();
    /* TanStack Query 的伺服器資料快取（機器清單、申請單…）同樣綁身分 */
    queryClient.clear();
  }, []);

  const clearExpiryTimer = useCallback(() => {
    refreshGenerationRef.current += 1;
    if (expiryTimerRef.current !== null) {
      clearTimeout(expiryTimerRef.current);
      expiryTimerRef.current = null;
    }
  }, []);

  const cancelSessionCheck = useCallback(() => {
    sessionAbortRef.current?.abort();
    sessionAbortRef.current = null;
  }, []);

  const setLoginPreflight = useCallback((pending) => {
    writeLoginPreflightFlag(pending);
    setLoginPreflightPending(pending);
  }, []);

  /** 服務檢查通過（或管理員略過）：進入系統。 */
  const finishLoginPreflight = useCallback(
    () => setLoginPreflight(false),
    [setLoginPreflight],
  );

  /** 使用者主動登出。 */
  const logout = useCallback(() => {
    cancelSessionCheck();
    clearExpiryTimer();
    pendingUserPatchesRef.current = [];
    toast.dismiss(REFRESH_WARNING_ID);

    // 先請伺服器把 access/refresh token 的 JTI 加入黑名單，否則登出後
    // token 在到期前仍然有效。必須在 clearTokens() 之前呼叫：apiPost 是同步
    // wrapper，request() 會在第一個 await 之前就取好 token snapshot。
    // 撤銷失敗（離線、後端不可用）不應阻擋本機登出，因此僅記錄不中斷。
    const { refreshToken } = AuthStorage.getSnapshot();
    apiPost(
      "/api/v1/login/logout",
      refreshToken ? { refresh_token: refreshToken } : {},
    ).catch(() => {});

    // 登出後這台瀏覽器不該再收到這個帳號的推播：解除本機訂閱（fire-and-forget）。
    // 後端那筆訂閱即使來不及刪，endpoint 失效後推播服務會回 410，後端自行清掉。
    unsubscribePush().catch(() => {});

    AuthStorage.clearTokens();
    syncIdentityCaches(null);
    setLoginPreflight(false);
    setSession({
      status: AuthSessionStatus.ANONYMOUS,
      sessionId: null,
      user: null,
      error: null,
      signedOut: true,
      expiredUserId: null,
    });
  }, [cancelSessionCheck, clearExpiryTimer, setLoginPreflight, syncIdentityCaches]);

  /** API 已確認 token 失效；token 已由發出事件的請求條件式清除。 */
  const finishExpiredSession = useCallback(() => {
    cancelSessionCheck();
    clearExpiryTimer();
    pendingUserPatchesRef.current = [];
    toast.dismiss(REFRESH_WARNING_ID);
    /* 登入已失效時這台瀏覽器也不該再收到這個帳號的推播（同主動登出）；
       退訂不需要 token，後端刪不掉時仍會解除本機訂閱。 */
    unsubscribePush().catch(() => {});
    syncIdentityCaches(null);
    setLoginPreflight(false);
    /* 不設 signedOut：同一人重新登入仍要回到原頁。記下過期前的使用者 id，
       換帳號登入時 App 依此不沿用原路徑；重複觸發時保留第一次記下的 id。 */
    setSession((current) => ({
      status: AuthSessionStatus.ANONYMOUS,
      sessionId: null,
      user: null,
      error: null,
      signedOut: false,
      expiredUserId: current.user?.id ?? current.expiredUserId ?? null,
    }));
    toast.error(tRef.current("AuthContext.sessionExpired"));
  }, [cancelSessionCheck, clearExpiryTimer, setLoginPreflight, syncIdentityCaches]);

  /**
   * 依 access token 的 exp 排程 refresh。
   * 只有 refresh 端點明確回 401 才登出；暫時斷線或 5xx 會保留 session 重試。
   */
  const scheduleTokenRefresh = useCallback((retryDelayMs = null, retryAttempt = 0) => {
    clearExpiryTimer();

    const expiry = AuthStorage.getTokenExpiry();
    if (retryDelayMs === null && !expiry) return;
    const delay = retryDelayMs ?? clampExpiryDelay(expiry - Date.now() - REFRESH_MARGIN_MS);
    const generation = refreshGenerationRef.current;

    expiryTimerRef.current = setTimeout(async () => {
      expiryTimerRef.current = null;
      let outcome;
      try {
        outcome = await refreshTokens();
      } catch (error) {
        outcome = { kind: "unavailable", status: 0, error };
      }

      // timer 啟動後若已登出、重新排程或卸載，不再更新狀態或建立新 timer。
      if (refreshGenerationRef.current !== generation) return;

      if (outcome.kind === "refreshed" || outcome.kind === "superseded") {
        toast.dismiss(REFRESH_WARNING_ID);
        if (AuthStorage.isLoggedIn()) scheduleTokenRefresh();
        return;
      }

      if (outcome.kind === "invalid") {
        if (AuthStorage.clearTokensIfCurrent(outcome.snapshot)) {
          finishExpiredSession();
        } else if (AuthStorage.isLoggedIn()) {
          scheduleTokenRefresh();
        }
        return;
      }

      if (!AuthStorage.isLoggedIn()) return;
      toast.warning(tRef.current("AuthContext.connectionInterrupted"), {
        id: REFRESH_WARNING_ID,
      });
      scheduleTokenRefresh(nextRefreshRetryDelay(retryAttempt), retryAttempt + 1);
    }, delay);
  }, [clearExpiryTimer, finishExpiredSession]);

  /** 驗證 localStorage 中的 session；暫時性錯誤會進 unavailable，不會刪 token。 */
  const verifyStoredSession = useCallback(async ({ showChecking = true } = {}) => {
    cancelSessionCheck();
    const controller = new AbortController();
    sessionAbortRef.current = controller;
    const checkSessionId = AuthStorage.getSnapshot().sessionId;
    /* 記錄開始驗證時的 patch 數；回來時若期間有 updateUser 寫入較新的本機
       資料，較舊的回應快照不能蓋掉它。 */
    const pendingPatchCountAtStart = pendingUserPatchesRef.current.length;

    if (showChecking) {
      setSession((current) => {
        const sameSession = current.sessionId === checkSessionId
          && AuthStorage.isSameSession({ sessionId: checkSessionId })
          && AuthStorage.isLoggedIn();
        return {
          status: AuthSessionStatus.CHECKING,
          sessionId: checkSessionId,
          user: sameSession ? current.user : null,
          error: sameSession ? current.error : null,
          signedOut: current.signedOut ?? false,
          expiredUserId: current.expiredUserId ?? null,
        };
      });
    }

    let result;
    try {
      result = await restoreStoredSession({ signal: controller.signal });
    } catch (error) {
      if (controller.signal.aborted || error?.cancelled) return null;
      result = { status: AuthSessionStatus.UNAVAILABLE, user: null, error };
    }

    if (controller.signal.aborted || sessionAbortRef.current !== controller) return null;
    sessionAbortRef.current = null;

    if (result.status === AuthSessionStatus.AUTHENTICATED) {
      // 每次登入都會產生新的 sessionId；跟快取所屬的不同就代表換了身分。
      syncIdentityCaches(checkSessionId);
      let user = result.user;
      if (pendingUserPatchesRef.current.length > pendingPatchCountAtStart) {
        for (const patch of pendingUserPatchesRef.current.slice(pendingPatchCountAtStart)) {
          user = { ...user, ...patch };
        }
      }
      /* 這次回應已套用（in-flight 的 patch 也已併入），之後的驗證以伺服器
         快照為準，不再重放舊 patch。 */
      pendingUserPatchesRef.current = [];
      /* 登入成功：清掉主動登出旗標與過期前的使用者 id，不沿用舊的判斷。 */
      setSession({
        status: result.status,
        sessionId: checkSessionId,
        user,
        error: null,
        signedOut: false,
        expiredUserId: null,
      });
      scheduleTokenRefresh();
    } else if (result.status === AuthSessionStatus.ANONYMOUS) {
      clearExpiryTimer();
      pendingUserPatchesRef.current = [];
      /* 確認沒有登入身分時，同樣解除本機推播訂閱，避免這台瀏覽器
         繼續收到上一位使用者的通知。 */
      unsubscribePush().catch(() => {});
      syncIdentityCaches(null);
      /* 保留主動登出旗標（登出後若又驗證到匿名，不把路徑重新記成 from）；
         若驗證前還留著使用者，記下其 id，換帳號登入時不回到他的頁面。 */
      setSession((current) => ({
        status: result.status,
        sessionId: null,
        user: null,
        error: null,
        signedOut: current.signedOut ?? false,
        expiredUserId: current.user?.id ?? current.expiredUserId ?? null,
      }));
    } else {
      setSession((current) => {
        const sameSession = current.sessionId === checkSessionId
          && AuthStorage.isSameSession({ sessionId: checkSessionId })
          && AuthStorage.isLoggedIn();
        return {
          status: AuthSessionStatus.UNAVAILABLE,
          sessionId: checkSessionId,
          user: sameSession ? current.user : null,
          error: result.error,
          signedOut: current.signedOut ?? false,
          expiredUserId: current.expiredUserId ?? null,
        };
      });
    }

    return result;
  }, [cancelSessionCheck, clearExpiryTimer, scheduleTokenRefresh, syncIdentityCaches]);

  useEffect(() => {
    void verifyStoredSession();
    return cancelSessionCheck;
  }, [cancelSessionCheck, verifyStoredSession]);

  useEffect(() => {
    window.addEventListener("auth:unauthorized", finishExpiredSession);
    return () => window.removeEventListener("auth:unauthorized", finishExpiredSession);
  }, [finishExpiredSession]);

  /** 網路恢復時自動重新驗證，不要求使用者再次輸入帳密。 */
  useEffect(() => {
    const handleOnline = () => {
      if (AuthStorage.isLoggedIn()) {
        void verifyStoredSession();
      }
    };
    window.addEventListener("online", handleOnline);
    return () => window.removeEventListener("online", handleOnline);
  }, [verifyStoredSession]);

  /** 其他分頁登入、登出或 refresh 後，同步畫面身份與實際使用的 token。 */
  useEffect(() => {
    let syncTimer = null;
    const handleStorage = (event) => {
      if (!AuthStorage.isRelevantStorageKey(event.key)) return;
      if (syncTimer !== null) clearTimeout(syncTimer);
      syncTimer = setTimeout(() => {
        syncTimer = null;
        void verifyStoredSession();
      }, 0);
    };

    window.addEventListener("storage", handleStorage);
    return () => {
      window.removeEventListener("storage", handleStorage);
      if (syncTimer !== null) clearTimeout(syncTimer);
    };
  }, [verifyStoredSession]);

  useEffect(() => () => {
    cancelSessionCheck();
    clearExpiryTimer();
  }, [cancelSessionCheck, clearExpiryTimer]);

  const completeLogin = useCallback(async () => {
    // 先立旗標再載入使用者：畫面從登入頁直接切到服務檢查，不會閃過首頁。
    // 裝置授權（device_code）是替桌面端核准登入，不跑檢查。
    const isDeviceApproval = new URLSearchParams(window.location.search).has("device_code");
    if (!isDeviceApproval) setLoginPreflight(true);
    const result = await verifyStoredSession({ showChecking: false });
    if (result?.status === AuthSessionStatus.ANONYMOUS) {
      setLoginPreflight(false);
      throw { status: 401, message: tRef.current("AuthContext.loginVerificationFailed") };
    }
    return result;
  }, [verifyStoredSession, setLoginPreflight]);

  /**
   * 帳號已綁定兩步驟驗證時，第一階段只會拿到挑戰 token（沒有 access_token）：
   * 回傳 { totpRequired, totpToken } 讓登入頁切到驗證碼步驟，再呼叫 totpLogin。
   */
  const toTotpChallenge = (tokens) =>
    tokens?.totp_required ? { totpRequired: true, totpToken: tokens.totp_token } : null;

  /* turnstileToken：登入頁 Cloudflare 機器人驗證框的 token（後端未啟用時為空） */
  const login = useCallback(async (username, password, { turnstileToken } = {}) => {
    const tokens = await apiPostForm(
      "/api/v1/login/access-token",
      { username, password },
      { headers: turnstileHeaders(turnstileToken) },
    );
    const challenge = toTotpChallenge(tokens);
    if (challenge) return challenge;
    AuthStorage.setTokens(tokens);
    await completeLogin();
    return null;
  }, [completeLogin]);

  const googleLogin = useCallback(async (idToken) => {
    const tokens = await apiPost("/api/v1/login/google", { id_token: idToken });
    const challenge = toTotpChallenge(tokens);
    if (challenge) return challenge;
    AuthStorage.setTokens(tokens);
    await completeLogin();
    return null;
  }, [completeLogin]);

  const ldapLogin = useCallback(async (username, password, options) => {
    const tokens = await loginLdap(username, password, options);
    const challenge = toTotpChallenge(tokens);
    if (challenge) return challenge;
    await completeLogin();
    return null;
  }, [completeLogin]);

  /** 兩步驟驗證第二階段：驗證碼通過後才真正登入 */
  const totpLogin = useCallback(async (totpToken, code) => {
    await loginTotp(totpToken, code);
    await completeLogin();
  }, [completeLogin]);

  const updateUser = useCallback((patch) => {
    pendingUserPatchesRef.current = [...pendingUserPatchesRef.current, patch];
    setSession((current) => ({
      ...current,
      user: current.user ? { ...current.user, ...patch } : current.user,
    }));
  }, []);

  const retrySession = useCallback(
    () => verifyStoredSession(),
    [verifyStoredSession],
  );

  // 35 個以上的元件用 useAuth：value 每次重建會讓它們跟著 AuthProvider 一起重繪
  const value = useMemo(() => ({
    user: session.user,
    loading: session.status === AuthSessionStatus.CHECKING,
    authStatus: session.status,
    signedOut: session.signedOut ?? false,
    expiredUserId: session.expiredUserId ?? null,
    /* 上一次驗證連不上的錯誤；按「重新連線」重新驗證（checking）期間仍留著，畫面才知道這是在重試 */
    authError: session.error,
    login,
    googleLogin,
    ldapLogin,
    totpLogin,
    logout,
    retrySession,
    updateUser,
    loginPreflightPending,
    finishLoginPreflight,
  }), [
    session.user,
    session.status,
    session.signedOut,
    session.expiredUserId,
    session.error,
    login,
    googleLogin,
    ldapLogin,
    totpLogin,
    logout,
    retrySession,
    updateUser,
    loginPreflightPending,
    finishLoginPreflight,
  ]);

  return (
    <AuthContext.Provider value={value}>
      {children}
    </AuthContext.Provider>
  );
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within AuthProvider");
  return ctx;
}
