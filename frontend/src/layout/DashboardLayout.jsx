import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Outlet, useLocation } from "react-router-dom";
import { useTranslation } from "react-i18next";
import MIcon from "../components/MIcon";
import LoadingState from "../components/LoadingState/LoadingState";
import Sidebar from "../components/Sidebar/Sidebar";
import AiFloatingChat from "../components/AiFloatingChat/AiFloatingChat";
import ClassroomStudentLayer from "../components/Classroom/ClassroomStudentLayer";
import JobsProvider from "../components/Jobs/JobsProvider";
import SubnetBanner from "../components/SubnetBanner/SubnetBanner";
import SessionWarningDialog from "../components/SessionWarning/SessionWarningDialog";
import useSessionWarning from "../hooks/useSessionWarning";
import useDialogPresence from "../hooks/useDialogPresence";
import useBodyScrollLock from "../hooks/useBodyScrollLock";
import ErrorBoundary from "../components/ErrorBoundary/ErrorBoundary";
import UserGuide from "../components/UserGuide/UserGuide";
import { LayoutContext } from "./layoutContext";
import { useAuth } from "../contexts/AuthContext";
import styles from "./DashboardLayout.module.scss";

const COLLAPSE_MIN_WIDTH = 1024;

export default function DashboardLayout() {
  const location = useLocation();
  const { user } = useAuth();
  const { t } = useTranslation("common");
  const [collapsed, setCollapsed] = useState(false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const menuButtonRef = useRef(null);
  const wasMobileOpenRef = useRef(false);
  /* 手機側欄抽屜開啟時鎖住底下頁面捲動 */
  useBodyScrollLock(mobileOpen);
  const [compactFooter, setCompactFooter] = useState(false);
  const [assistantOpen, setAssistantOpen] = useState(false);
  const [assistantOverlay, setAssistantOverlay] = useState(false);
  const [requestForm, setRequestForm] = useState(null);
  const [requestSubmission, reportRequestSubmission] = useState(null);
  const registerRequestForm = useCallback((api) => setRequestForm(api ?? null), []);
  /* 一次只有一個畫面被問：使用者問的一定是眼前這個。取消註冊時比對 id，
     免得後掛載的頁面先卸載時把還在畫面上的那個清掉。 */
  const [surface, setSurface] = useState(null);
  const registerSurface = useCallback((surfaceId, api) => {
    setSurface((current) => {
      if (!api) return current?.id === surfaceId ? null : current;
      return { id: surfaceId, ...api };
    });
  }, []);
  const layoutValue = useMemo(
    () => ({
      setCompactFooter,
      setAssistantOverlay,
      registerRequestForm,
      requestForm,
      requestSubmission,
      reportRequestSubmission,
      registerSurface,
      surface,
    }),
    [registerRequestForm, requestForm, registerSurface, surface, requestSubmission],
  );
  const { active: sessionWarning, dismiss } = useSessionWarning(user?.id);
  const mobileOverlay = useDialogPresence(mobileOpen);
  useEffect(() => {
    /* 只看寬度：手機網址列伸縮、鍵盤彈出只改高度也會觸發 resize，原本一律關抽屜，
       剛打開的抽屜（鎖捲動時網址列跑出來）會被馬上關掉，看起來像要點兩下 */
    let lastWidth = null;
    function handleResize() {
      const width = window.innerWidth;
      if (width === lastWidth) return;
      lastWidth = width;
      /* 寬度一變就關抽屜：拉寬到桌機寬度時側欄變回並排、遮罩消失，
         抽屜狀態不清掉，捲動鎖會一直卡著 */
      setMobileOpen(false);
      if (width < COLLAPSE_MIN_WIDTH) {
        setCollapsed(false);
      }
    }
    window.addEventListener("resize", handleResize);
    handleResize();
    return () => window.removeEventListener("resize", handleResize);
  }, []);

  /* 抽屜關閉時把焦點還給選單鈕：焦點還在側欄裡（或已掉到文件開頭）時才還，
     免得搶走回報對話框等剛開起來的元件的焦點；桌機寬度選單鈕已隱藏，不還 */
  useEffect(() => {
    const wasOpen = wasMobileOpenRef.current;
    wasMobileOpenRef.current = mobileOpen;
    if (!wasOpen || mobileOpen) return;
    if (window.innerWidth >= COLLAPSE_MIN_WIDTH) return;
    const active = document.activeElement;
    const sidebar = document.querySelector("aside");
    if (active === document.body || (sidebar && sidebar.contains(active))) {
      menuButtonRef.current?.focus();
    }
  }, [mobileOpen]);

  return (
    <LayoutContext.Provider value={layoutValue}>
    {/* 任務狀態全站常駐（WS + toast + 詳情 dialog）；顯示按鈕在 Sidebar 底部 */}
    <JobsProvider>
    <div className={styles.layout}>
      {mobileOverlay.open && (
        <div
          className={`${styles.overlay} ${mobileOverlay.closing ? styles.overlayOut : ""}`}
          onClick={() => setMobileOpen(false)}
        />
      )}

      <Sidebar
        collapsed={collapsed}
        mobileOpen={mobileOpen}
        onToggle={() => setCollapsed((c) => !c)}
        onClose={() => setMobileOpen(false)}
      />

      <main className={styles.main}>
        {/* 教室學生層：直播橫幅 / 觀看視窗 / 接管狀態（模組 E） */}
        <ClassroomStudentLayer>
          <div className={styles.workspace}>
            <div className={styles.pageColumn}>
              <div className={styles.mobileTopBar}>
                <button
                  ref={menuButtonRef}
                  className={styles.mobileMenuBtn}
                  onClick={() => setMobileOpen(true)}
                  aria-label={t("DashboardLayout.openMenuAriaLabel")}
                  aria-expanded={mobileOpen}
                  type="button"
                >
                  <MIcon name="segment" size={22} />
                </button>
              </div>
              <SubnetBanner />
              {/* key 綁路徑：切換頁面時重建 ErrorBoundary，前一頁的錯誤不會卡住新頁面 */}
              <ErrorBoundary key={location.pathname}>
                <Suspense
                  fallback={
                    <div className={styles.routeLoading}>
                      <LoadingState text={t("DashboardLayout.pageLoading")} />
                    </div>
                  }
                >
                  <Outlet />
                </Suspense>
              </ErrorBoundary>
              <UserGuide />
              <div className={`${styles.footer} ${compactFooter ? styles.footerCompact : ""}`}>SkyLab · 2026</div>
            </div>
            <AiFloatingChat
              open={assistantOpen}
              onOpenChange={setAssistantOpen}
              forceOverlay={assistantOverlay}
            />
          </div>
          <SessionWarningDialog
            status={sessionWarning}
            onClose={dismiss}
          />
        </ClassroomStudentLayer>
      </main>
    </div>
    </JobsProvider>
    </LayoutContext.Provider>
  );
}
