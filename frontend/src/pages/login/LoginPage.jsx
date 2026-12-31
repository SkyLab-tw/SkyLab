import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { useLocation, useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useAuth } from "../../contexts/AuthContext";
import { useLoadError } from "../../hooks/useQueryLoadState";
import { AccountService } from "../../services/account";
import { getLoginMethods } from "../../services/auth";
import PageShell from "./PageShell";
import styles from "./LoginPage.module.scss";
import DeviceApprovalView from "./views/DeviceApprovalView";
import ForgotView from "./views/ForgotView";
import LoginView from "./views/LoginView";
import RegisterView from "./views/RegisterView";
import ResetView from "./views/ResetView";
import TotpStepView from "./views/TotpStepView";

function readParam(name) {
  // 查詢字串（舊的重設信連結）與 URL 片段（新信件的 #token=）都認；
  // 片段不會送到伺服器，所以 token 不會寫進 access log 或 Referer。
  const fromSearch = new URLSearchParams(window.location.search).get(name);
  if (fromSearch) return fromSearch;
  return new URLSearchParams(window.location.hash.replace(/^#/, "")).get(name) ?? "";
}

function clearParam(name) {
  const url = new URL(window.location.href);
  url.searchParams.delete(name);
  const hashParams = new URLSearchParams(url.hash.replace(/^#/, ""));
  if (hashParams.has(name)) {
    hashParams.delete(name);
    const remaining = hashParams.toString();
    url.hash = remaining ? `#${remaining}` : "";
  }
  window.history.replaceState(null, "", url.toString());
}

/**
 * 登入頁：登入、兩步驟驗證、忘記密碼、註冊、重設密碼（?token= 或 #token=）與桌面 App 的裝置授權（?device_code=）。
 * 這裡只管「現在是哪個畫面」和裝置授權流程；各畫面在 views/，外框與章魚在 PageShell。
 *
 * @param {{ view?: string, methods?: object, user?: object }} [preview] 開發預覽頁（/dev/login）用：
 *   直接開某個畫面、假裝後端開了哪些登入方式、假裝已登入的帳號；正式路由不傳
 */
export default function LoginPage({ preview } = {}) {
  const { t } = useTranslation("login");
  const location = useLocation();
  const navigate = useNavigate();
  const { user } = useAuth();
  const [resetToken, setResetToken] = useState(() => readParam("token"));
  const [deviceCode, setDeviceCode] = useState(() => readParam("device_code"));
  const [deviceApproval, setDeviceApproval] = useState({ status: "idle", error: "" });
  const approvalKeyRef = useRef("");
  const [chosenView, setView] = useState(() => preview?.view ?? (readParam("token") ? "reset" : "login"));
  // 帶著 device_code 且已登入：一律是裝置授權同意頁（還沒登入就先照常登入）
  const view = deviceCode && user ? "device" : chosenView; // "login" | "totp" | "forgot" | "register" | "reset" | "device"
  const [totpToken, setTotpToken] = useState("");
  // 後端啟用的登入方式（決定是否顯示「校園帳號」分頁）與機器人驗證 site key。
  // 公開端點：取不到時先只顯示 Email、不顯示驗證框（後端若已啟用會回錯誤訊息），
  // 但要告訴使用者並給重試——否則只有校園帳號的使用者會看不到自己的登入入口。
  // 登入方式不會常變：失敗自動重試幾次、切回分頁時重抓，60 秒內不重覆打
  const methodsQuery = useQuery({
    queryKey: ["login", "methods"],
    queryFn: getLoginMethods,
    enabled: !preview,
    retry: 2,
    refetchOnWindowFocus: true,
    staleTime: 60_000,
  });
  const { error: methodsError, retry: retryMethods } = useLoadError(methodsQuery);
  const loginMethods = preview?.methods ?? methodsQuery.data;
  const turnstileSiteKey = loginMethods?.turnstile_site_key ?? "";

  // token 讀進狀態後立刻從網址清掉（查詢字串與片段都要清），只留在
  // 元件狀態裡，之後同一頁送出的 API 請求才不會以 Referer 帶著 token。
  useEffect(() => {
    if (readParam("token")) clearParam("token");
  }, []);

  useEffect(() => {
    const onPop = () => {
      const token = readParam("token");
      setDeviceCode(readParam("device_code"));
      setResetToken(token);
      setView(token ? "reset" : "login");
      if (token) clearParam("token");
    };
    // 同一個分頁再貼上新的 #token= 連結時只做錨點跳轉、元件不會重掛，
    // 要靠 hashchange 換 token；replaceState 清 hash 不會觸發它，空
    // hash 也不要把已持有的 token 洗掉。
    const onHashChange = () => {
      const token = readParam("token");
      if (!token) return;
      setResetToken(token);
      setView("reset");
      clearParam("token");
    };
    window.addEventListener("popstate", onPop);
    window.addEventListener("hashchange", onHashChange);
    return () => {
      window.removeEventListener("popstate", onPop);
      window.removeEventListener("hashchange", onHashChange);
    };
  }, []);

  // 裝置授權必須由使用者明確按下「授權此裝置」，不可在頁面載入時自動核准：
  // 否則任何人把 /login?device_code=... 丟給已登入的使用者，就能拿到對方
  // 帳號的桌面 App token（釣魚）。
  const approveDevice = async () => {
    if (!deviceCode || !user) return;

    const approvalKey = `${deviceCode}:${user.id ?? user.email ?? "current"}`;
    if (approvalKeyRef.current) return;
    approvalKeyRef.current = approvalKey;

    setDeviceApproval({ status: "approving", error: "" });
    try {
      await AccountService.approveDesktopDevice(deviceCode);
      setDeviceApproval({ status: "approved", error: "" });
    } catch (err) {
      approvalKeyRef.current = "";
      setDeviceApproval({
        status: "error",
        error: err?.message ?? t("LoginPage.deviceApprovalError"),
      });
    }
  };

  const declineDevice = async () => {
    if (!deviceCode || approvalKeyRef.current) return;
    approvalKeyRef.current = `decline:${deviceCode}`;
    setDeviceApproval({ status: "declining", error: "" });
    try {
      await AccountService.declineDesktopDevice(deviceCode);
    } catch (err) {
      approvalKeyRef.current = "";
      setDeviceApproval({
        status: "error",
        error: err?.message ?? t("LoginPage.deviceApprovalError"),
      });
      return;
    }
    clearParam("device_code");
    setDeviceCode("");
    setDeviceApproval({ status: "idle", error: "" });
    // 已登入使用者回到首頁（整頁重載讓 App 重新判斷路由）
    window.location.replace("/");
  };

  const goLogin = () => setView("login");

  const startTotp = useCallback((challenge) => {
    setTotpToken(challenge.totpToken);
    setView("totp");
  }, []);

  const finishReset = () => {
    // 經 router 清掉 token：載入時的 replaceState 只改 window.location，
    // router 的 location 還留著 token，App 會一直把 /login 當成重設連結，
    // 登入成功後也不會導去首頁。search 與 hash 都移除 token，
    // 其他參數（如 device_code）保留。
    const searchParams = new URLSearchParams(location.search);
    searchParams.delete("token");
    const hashParams = new URLSearchParams(location.hash.replace(/^#/, ""));
    hashParams.delete("token");
    const search = searchParams.toString() ? `?${searchParams.toString()}` : "";
    const hashString = hashParams.toString();
    navigate(
      {
        pathname: location.pathname,
        search,
        hash: hashString ? `#${hashString}` : "",
      },
      { replace: true, state: location.state },
    );
    setResetToken("");
    goLogin();
  };

  return (
    <PageShell>
      {view === "login" && (
        <>
          {methodsError && (
            <p className={styles.error} role="alert">
              {t("LoginPage.methodsLoadError")}{" "}
              <button type="button" className={styles.link} onClick={() => retryMethods()}>
                {t("LoginPage.methodsRetry")}
              </button>
            </p>
          )}
          <LoginView
            deviceApproval={Boolean(deviceCode)}
            ldapEnabled={Boolean(loginMethods?.ldap)}
            signupEnabled={Boolean(loginMethods?.signup_enabled)}
            turnstileSiteKey={turnstileSiteKey}
            onTotp={startTotp}
            onForgot={() => setView("forgot")}
            onRegister={() => setView("register")}
          />
        </>
      )}
      {view === "totp" && <TotpStepView totpToken={totpToken} onBack={goLogin} />}
      {view === "forgot" && <ForgotView onBack={goLogin} />}
      {view === "register" && loginMethods?.signup_enabled && (
        <RegisterView turnstileSiteKey={turnstileSiteKey} onBack={goLogin} />
      )}
      {view === "reset" && <ResetView token={resetToken} onDone={finishReset} />}
      {view === "device" && (
        <DeviceApprovalView
          status={deviceApproval.status}
          error={deviceApproval.error}
          user={user ?? preview?.user}
          onApprove={approveDevice}
          onDecline={declineDevice}
        />
      )}
    </PageShell>
  );
}
