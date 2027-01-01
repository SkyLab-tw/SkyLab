import { useCallback, useEffect, useMemo, useRef } from "react";
import { useTranslation } from "react-i18next";
import MIcon from "../../components/MIcon";
import TotpEnrollment from "../../components/TotpEnrollment/TotpEnrollment";
import { useAuth } from "../../contexts/AuthContext";
import { useToast } from "../../hooks/useToast";
import { AccountService } from "../../services/account";
import PageShell from "./PageShell";
import BackButton from "./views/BackButton";
import styles from "./LoginPage.module.scss";

/* 重讀到的使用者已不需要再綁定，表示綁定已在別處完成 */
function enrollmentFinished(result) {
  return result?.user?.totp_setup_required === false;
}

/**
 * 強制綁定兩步驟驗證（帳號被管理員勾選「強制兩步驟驗證」（user.totp_required）但尚未綁定時，登入後只會到這裡）。
 * 沿用登入頁的外框樣式；完成綁定後 updateUser 清掉旗標，App 就會切回正常路由。
 */
export default function TotpEnrollPage() {
  const { t } = useTranslation("login");
  const { user, updateUser, logout, retrySession } = useAuth();
  const toast = useToast();

  function handleConfirmed() {
    updateUser({ totp_enabled: true, totp_setup_required: false });
    toast.success(t("TotpEnrollPage.enabledToast"));
  }

  /* 讓綁定的服務包裝器隨時呼叫到最新的一次 handleConfirmed（裡面用到當下的 t），
     並讓包裝器本身的參照保持穩定，避免 TotpEnrollment 因為 service 換新而重取金鑰。 */
  const completeRef = useRef(null);
  useEffect(() => {
    completeRef.current = handleConfirmed;
  });

  /* 另一個分頁完成綁定時不會換 token，這裡收不到 storage 事件、也不會重抓使用者。
     取金鑰或確認驗證碼失敗時先重讀 /users/me：若旗標已清掉就當成本分頁也完成，
     否則把原本的錯誤交回 TotpEnrollment 顯示（例如驗證碼錯誤、伺服器暫時無法使用）。 */
  const enrollService = useMemo(() => {
    async function resyncAfterFailure() {
      try {
        const result = await retrySession();
        if (enrollmentFinished(result)) completeRef.current();
      } catch {
        /* 重讀也失敗時仍以原本的錯誤為準，不另外顯示重讀的錯誤 */
      }
    }
    return {
      async setupTotp() {
        try {
          return await AccountService.setupTotp();
        } catch (err) {
          await resyncAfterFailure();
          throw err;
        }
      },
      async confirmTotp(code) {
        try {
          return await AccountService.confirmTotp(code);
        } catch (err) {
          await resyncAfterFailure();
          throw err;
        }
      },
    };
  }, [retrySession]);

  /* 分頁重新可見或重新聚焦時重讀一次，別分頁完成綁定後切回來不用等使用者再按錯一次 */
  useEffect(() => {
    const onVisibilityChange = () => {
      if (document.visibilityState === "visible") void retrySession();
    };
    const onFocus = () => {
      void retrySession();
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("focus", onFocus);
    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("focus", onFocus);
    };
  }, [retrySession]);

  const handleConfirmedStable = useCallback(() => {
    completeRef.current?.();
  }, []);

  return (
    <PageShell scene="enroll" wide>
      <BackButton icon="logout" onClick={logout}>
        {t("TotpEnrollPage.logout")}
      </BackButton>
      <h1 className={styles.title}>{t("TotpEnrollPage.title")}</h1>
      <p className={styles.lead}>{t("TotpEnrollPage.subtitle", { email: user?.email ?? "" })}</p>
      <div className={styles.deviceNotice}>
        <MIcon name="security" size={20} />
        <span>{t("TotpEnrollPage.notice")}</span>
      </div>
      <div className={styles.enrollBody}>
        <TotpEnrollment
          service={enrollService}
          onConfirmed={handleConfirmedStable}
          confirmLabel={t("TotpEnrollPage.confirm")}
        />
      </div>
    </PageShell>
  );
}
