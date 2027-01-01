import { Suspense, lazy } from "react";
import {
  Navigate,
  Route,
  Routes,
  useLocation,
  useParams,
  useSearchParams,
} from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useAuth } from "./contexts/AuthContext";
import DashboardLayout from "./layout/DashboardLayout";
import LoginPage from "./pages/login/LoginPage";
import ResetPasswordRedirect, { hasResetToken } from "./pages/login/ResetPasswordRedirect";
import LoginPreflightPage from "./pages/login/LoginPreflightPage";
import { LoadingSpinner } from "./components/LoadingState/LoadingState";
import ConnectionLostState from "./components/ErrorState/ConnectionLostState";
import { AuthSessionStatus } from "./services/authSession";
import { useSetupStatus } from "./pages/setup/useSetupStatus";
import { useModalScrollLock } from "./hooks/useBodyScrollLock";
import { canTeachUser, isAdminUser } from "./utils/roles";
import styles from "./App.module.scss";

// 兩步驟驗證綁定與首次引導只有少數人會看到，而且都帶著 qrcode：不放進入口 chunk
const TotpEnrollPage = lazy(() => import("./pages/login/TotpEnrollPage"));
const OnboardingPage = lazy(() => import("./pages/onboarding/OnboardingPage"));
const VerifyEmailChangePage = lazy(() => import("./pages/login/VerifyEmailChangePage"));
const VerifySignupPage = lazy(() => import("./pages/login/VerifySignupPage"));
// 首次安裝初始化精靈（免登入；後端 system_setup.completed 之前登入頁會導過來）
const SetupPage = lazy(() => import("./pages/setup/SetupPage"));
// 404：登入後開到不存在的路徑
const NotFoundPage = lazy(() => import("./pages/not-found/NotFoundPage"));
// 開發用的樣式對照頁（真元件渲染 style guide）：只在 dev 模式註冊，
// 條件是建置期常數，正式 build 會把整段連同 chunk 一起去掉
const DevStylePage = import.meta.env.DEV ? lazy(() => import("./pages/dev/DevStylePage")) : null;
// 登入頁的預覽（不必開後端就能看各畫面）：同樣只在 dev 模式註冊
const LoginPreview = import.meta.env.DEV ? lazy(() => import("./pages/login/LoginPreview")) : null;

// 個人
const AdminDashboardPage = lazy(() => import("./pages/personal/dashboard/admin/AdminDashboardPage"));
const TeacherDashboardPage = lazy(() => import("./pages/personal/dashboard/teacher/TeacherDashboardPage"));
const StudentHomePage = lazy(() => import("./pages/personal/dashboard/StudentHomePage"));
const StudentCoursesPage = lazy(() => import("./pages/personal/courses/StudentCoursesPage"));
const StudentCoursePage = lazy(() => import("./pages/personal/dashboard/student/StudentCoursePage"));
const StudentWeekPage = lazy(() => import("./pages/personal/courses/StudentWeekPage"));
const QuickTemplateFormPage = lazy(() => import("./pages/personal/quick-practice/QuickTemplateFormPage"));
const QuickCreatePage = lazy(() => import("./pages/personal/quick-practice/QuickCreatePage"));
const ResourcesPage = lazy(() => import("./pages/personal/resources/ResourcesPage"));
const ResourceDetailPage = lazy(() => import("./pages/personal/resources/detail/ResourceDetailPage"));
const RequestsPage = lazy(() => import("./pages/personal/requests/RequestsPage"));
const RecycleBinPage = lazy(() => import("./pages/personal/recycle-bin/RecycleBinPage"));
const AccountSettingsPage = lazy(() => import("./pages/personal/account/AccountSettingsPage"));

// 資源
const ResourceMgmtPage = lazy(() => import("./pages/resource/resource-mgmt/ResourceMgmtPage"));
const RequestReviewPage = lazy(() => import("./pages/resource/request-review/RequestReviewPage"));
const GpuMgmtPage = lazy(() => import("./pages/resource/gpu-mgmt/GpuMgmtPage"));
const BatchReviewPage = lazy(() => import("./pages/resource/batch-review/BatchReviewPage"));
const TemplatesPage = lazy(() => import("./pages/resource/templates/TemplatesPage"));

// AI
const AiApiPage = lazy(() => import("./pages/ai/ai-api/AiApiPage"));
const AiApiReviewPage = lazy(() => import("./pages/ai/ai-api-review/AiApiReviewPage"));
const AiApiKeysPage = lazy(() => import("./pages/ai/ai-api-keys/AiApiKeysPage"));
const AiMonitoringPage = lazy(() => import("./pages/ai/ai-monitoring/AiMonitoringPage"));

// 教學
const CourseTemplateManagementPage = lazy(() => import("./pages/course-operations/course-templates/CourseTemplateManagementPage"));
const CourseTemplateEditorPage = lazy(() => import("./pages/course-operations/course-templates/CourseTemplateEditorPage"));
const ClassManagementPage = lazy(() => import("./pages/course-operations/class-management/ClassManagementPage"));
const ClassWorkspacePage = lazy(() => import("./pages/course-operations/class-workspace/ClassWorkspacePage"));
const AiJudgePage = lazy(() => import("./pages/course-operations/ai-judge/AiJudgePage"));
const ClassSetupPage = lazy(() => import("./pages/course-operations/class-setup/ClassSetupPage"));

// 系統管理
const AdminPage = lazy(() => import("./pages/system/admin/AdminPage"));
const PveConnectionsPage = lazy(() => import("./pages/system/settings/PveConnectionsPage"));
const SchedulerPage = lazy(() => import("./pages/system/settings/SchedulerPage"));
const GovernancePage = lazy(() => import("./pages/system/settings/GovernancePage"));
const LdapPage = lazy(() => import("./pages/system/settings/LdapPage"));
const StoragePage = lazy(() => import("./pages/system/settings/StoragePage"));
const MonitoringPage = lazy(() => import("./pages/system/monitoring/MonitoringPage"));
const IpManagementPage = lazy(() => import("./pages/system/ip-management/IpManagementPage"));
const AuditPage = lazy(() => import("./pages/system/audit/AuditPage"));
const FeedbackPage = lazy(() => import("./pages/system/feedback/FeedbackPage"));
const JobsPage = lazy(() => import("./pages/system/jobs/JobsPage"));

// 網路
const FirewallPage = lazy(() => import("./pages/network/firewall/FirewallPage"));
const DomainPage = lazy(() => import("./pages/system/domain/DomainPage"));
const GatewayPage = lazy(() => import("./pages/system/gateway/GatewayPage"));

function AuthBootstrapState({ unavailable = false, retrying = false, onRetry }) {
  const { t } = useTranslation("common");
  /* 連不上：用設計過的斷線插圖（同 CrashState／404 的插圖語言），不再是一張只有圖示的卡片 */
  if (unavailable) return <ConnectionLostState fullPage retrying={retrying} onRetry={onRetry} />;
  return (
    <main className={styles.authStatePage}>
      <section className={styles.authStateCard} role="status">
        <LoadingSpinner size={42} />
        <h1 className={styles.authStateTitle}>{t("App.verifyingLogin")}</h1>
        <p className={styles.authStateDescription}>{t("App.verifyingLoginDesc")}</p>
      </section>
    </main>
  );
}

/** 登入頁：後端還沒初始化（沒有管理員／PVE）就先導去精靈，狀態取不到時照常顯示登入 */
function LoginRoute() {
  const { status, loading, setupRequired } = useSetupStatus();
  if (loading && !status) return <AuthBootstrapState />;
  if (setupRequired) return <Navigate to="/setup" replace />;
  return <LoginPage />;
}

function LegacyAiJudgeEditorRedirect() {
  const { classId, sessionId } = useParams();
  const query = sessionId ? `?check=${encodeURIComponent(sessionId)}` : "";
  return <Navigate to={`/class-management/${classId}/ai${query}`} replace />;
}

function LegacyStudentCourseRedirect() {
  const { classId } = useParams();
  return <Navigate to={`/courses/${encodeURIComponent(classId)}`} replace />;
}

/** 舊「系統設定」的 ?tab= 值 → 升格後的獨立頁面；沒帶 tab 就是原本的第一個分頁（PVE 連線）。 */
const LEGACY_SETTINGS_TABS = {
  pve: "/pve-connections",
  scheduler: "/scheduler",
  governance: "/governance",
  quotas: "/governance",
  ldap: "/ldap",
  nodes: "/pve-connections",
  storage: "/storage",
};

function LegacySettingsRedirect() {
  const [searchParams] = useSearchParams();
  const target = LEGACY_SETTINGS_TABS[searchParams.get("tab")] ?? LEGACY_SETTINGS_TABS.pve;
  return <Navigate to={target} replace />;
}

/** 登入後要回到的站內路徑：只接受以單一斜線開頭、不是 /login 本身的路徑，其餘回首頁。
    state 可能來自歷史紀錄裡被改過的內容，外部網址與協議相對網址（//host）一律不接受。
    state 帶 userId（登入過期時記下的原使用者）且和現在登入的使用者不同時回首頁，
    不要把換帳號的人帶到前一個人的頁面；一開始就未登入沒有 userId，照常回原頁。 */
function loginReturnTarget(state, currentUserId) {
  if (
    state?.userId != null
    && currentUserId != null
    && String(state.userId) !== String(currentUserId)
  ) {
    return "/dashboard";
  }
  const from = state?.from;
  if (typeof from !== "string" || !from.startsWith("/") || from.startsWith("//")) {
    return "/dashboard";
  }
  if (from.split("?")[0] === "/login") return "/dashboard";
  return from;
}

function App() {
  const { user, loading, authStatus, authError, retrySession, loginPreflightPending, signedOut, expiredUserId } = useAuth();
  /* 路徑判斷要用訂閱 router 的 useLocation：讀 window.location 時 App 不會跟著導航
     重繪，提早回傳的開發頁與驗證頁就停在舊畫面（網址已經變了，畫面還在）。 */
  const location = useLocation();
  useModalScrollLock();
  /* 連不上後按「重新連線」：重新驗證期間 authStatus 回到 checking，但上一輪的錯誤還留著。
     這段期間畫面留在斷線頁播「接上」的動畫，不要閃回「正在驗證登入狀態」卡再閃回來 */
  const reconnecting = loading && Boolean(authError);
  const isAdmin = isAdminUser(user);
  const canTeach = canTeachUser(user);
  const isDeviceApproval = Boolean(
    new URLSearchParams(location.search).get("device_code"),
  );
  const isResetLink =
    (location.pathname === "/login" || location.pathname === "/reset-password") &&
    hasResetToken(location.search, location.hash);

  /* 開發用樣式對照頁：不需登入、不打後端，放在所有登入閘門之前 */
  if (DevStylePage && location.pathname === "/dev/style") {
    return <Suspense fallback={<AuthBootstrapState />}><DevStylePage /></Suspense>;
  }
  if (LoginPreview && location.pathname === "/dev/login") {
    return <Suspense fallback={<AuthBootstrapState />}><LoginPreview /></Suspense>;
  }

  if (location.pathname === "/verify-email-change") {
    return <Suspense fallback={<AuthBootstrapState />}><VerifyEmailChangePage /></Suspense>;
  }
  if (location.pathname === "/verify-signup") {
    return <Suspense fallback={<AuthBootstrapState />}><VerifySignupPage /></Suspense>;
  }

  if (!user && (authStatus === AuthSessionStatus.UNAVAILABLE || reconnecting)) {
    return <AuthBootstrapState unavailable retrying={reconnecting} onRetry={retrySession} />;
  }
  if (loading && !user) {
    return <AuthBootstrapState />;
  }

  /* 每次登入後先跑服務檢查（DB／Redis／worker／PVE／Gateway／AI）：學生與老師檢查沒過就停在
     「請通知管理員」，管理員可以略過。放在其他閘門之前，端點在 /users/me 底下，
     強制綁定 2FA 的帳號也叫得到。裝置授權流程不跑（completeLogin 也不會立旗標）。
     重設密碼信的連結（/login、/reset-password 帶 token）也先放行，登入中照樣能重設；
     旗標不清，回到一般頁面時仍會補跑檢查。 */
  if (user && loginPreflightPending && !isDeviceApproval && !isResetLink) {
    return <LoginPreflightPage />;
  }

  /* 帳號被設定強制兩步驟驗證（user.totp_required）且本人尚未綁定：後端除帳號／登入端點外一律 403，
     所以這裡不進 DashboardLayout（避免側欄／通知等請求一路噴 403），
     只顯示綁定畫面；完成後 updateUser 清掉旗標即自動進入系統。 */
  if (user?.totp_setup_required) {
    return (
      <Suspense fallback={<AuthBootstrapState />}>
        <TotpEnrollPage />
      </Suspense>
    );
  }

  /* 首次登入引導（語言／外觀／兩步驟驗證）：走完或略過前只顯示精靈，同樣不進
     DashboardLayout；裝置授權流程（device_code）例外，不打斷授權。
     只認後端明確回 false：舊版後端沒有這個欄位時（undefined）不能對所有人跳精靈。 */
  if (user?.onboarding_completed === false && !isDeviceApproval) {
    return (
      <Suspense fallback={<AuthBootstrapState />}>
        <OnboardingPage />
      </Suspense>
    );
  }

  return (
    <Routes>
      <Route
        path="/login"
        element={
          user && !isDeviceApproval && !hasResetToken(location.search, location.hash) ? (
            /* 登入前被導去登入頁的站內路徑（例如推播通知的深層連結）優先回到原頁，沒有才去首頁 */
            <Navigate to={loginReturnTarget(location.state, user?.id)} replace />
          ) : (
            <LoginRoute />
          )
        }
      />
      {/* 重設密碼信的連結 /reset-password#token=...（舊信件為 ?token=...）：保留 token 轉到 /login，登入前後都要能用 */}
      <Route path="/reset-password" element={<ResetPasswordRedirect />} />
      {/* 初始化精靈：登入前後都可開，完成後頁面自己會提示已初始化 */}
      <Route
        path="/setup"
        element={
          <Suspense fallback={<AuthBootstrapState />}>
            <SetupPage />
          </Suspense>
        }
      />

      {user ? (
        <Route element={<DashboardLayout />}>
          <Route index element={<Navigate to="/dashboard" replace />} />

          {/* 個人 */}
          {/* 首頁依角色顯示：admin → 管理首頁、teacher → 教師首頁、其他 → 學生首頁 */}
          <Route
            path="/dashboard"
            element={
              isAdmin
                ? <AdminDashboardPage />
                : user?.role === "teacher"
                  ? <TeacherDashboardPage />
                  : <StudentHomePage />
            }
          />
          {/* 單一課程總覽：課堂環境、課堂機器與截至今天的 AI 任務。
              課程頁看的是有沒有修課，不是帳號角色（老師可以當別的老師班上的學生），所以路由不依角色
              擋人：沒修課的人後端一律回 404。側欄要不要有入口見 canViewStudentCourses */}
          <Route path="/courses" element={<StudentCoursesPage />} />
          <Route path="/courses/:classId" element={<StudentCoursePage />} />
          <Route path="/courses/:classId/weeks/:weekId" element={<StudentWeekPage />} />
          <Route path="/dashboard/course/:classId" element={<LegacyStudentCourseRedirect />} />
          {/* 快速練習：學生、老師、管理者共用，側欄「教學」群組的入口 */}
          <Route path="/quick-create"         element={<QuickCreatePage />} />
          <Route path="/quick-template/:id"   element={<QuickTemplateFormPage />} />
          <Route path="/my-resources"         element={<ResourcesPage />} />
          <Route path="/my-resources/:vmid"   element={<ResourceDetailPage backTo="/my-resources" />} />
          <Route path="/my-requests"          element={<RequestsPage />} />
          {/* 資源回收桶：所有角色都能進，一般使用者只看到自己刪的，管理員看到全部（由後端決定） */}
          <Route path="/recycle-bin"          element={<RecycleBinPage />} />
          <Route path="/account"              element={<AccountSettingsPage />} />

          {/* 資源 */}
          {isAdmin && (
            <>
              <Route path="/resource-mgmt"  element={<ResourceMgmtPage />} />
              <Route path="/resource-mgmt/:vmid" element={<ResourceDetailPage backTo="/resource-mgmt" />} />
              <Route path="/request-review" element={<RequestReviewPage />} />
              <Route path="/gpu-mgmt"       element={<GpuMgmtPage />} />
              <Route path="/batch-review"   element={<BatchReviewPage />} />
            </>
          )}
          {/* 機器範本頁只給老師／管理員；學生在申請表單的「資源設定」選用範本 */}
          <Route path="/templates"      element={canTeach ? <TemplatesPage /> : <Navigate to="/my-requests" state={{ create: true }} replace />} />

          {/* AI */}
          <Route path="/ai-api"         element={<AiApiPage />} />
          {isAdmin && (
            <>
              <Route path="/ai-api-review" element={<AiApiReviewPage />} />
              <Route path="/ai-api-keys" element={<AiApiKeysPage />} />
              <Route path="/ai-monitoring" element={<AiMonitoringPage />} />
            </>
          )}
          <Route
            path="/ai-management"
            element={<Navigate to={isAdmin ? "/ai-monitoring" : "/ai-api"} replace />}
          />

          {/* 課務管理 */}
          <Route path="/course-template-management" element={canTeach ? <CourseTemplateManagementPage /> : <Navigate to="/dashboard" replace />} />
          <Route path="/course-template-management/new" element={canTeach ? <CourseTemplateEditorPage /> : <Navigate to="/dashboard" replace />} />
          <Route path="/course-template-management/:templateId" element={canTeach ? <CourseTemplateEditorPage /> : <Navigate to="/dashboard" replace />} />
          <Route path="/class-management" element={canTeach ? <ClassManagementPage /> : <Navigate to="/dashboard" replace />} />
          <Route path="/class-management/new" element={<Navigate to={canTeach ? "/class-setup" : "/dashboard"} replace />} />
          <Route path="/class-setup" element={canTeach ? <ClassSetupPage /> : <Navigate to="/dashboard" replace />} />
          <Route path="/class-management/:classId/ai" element={canTeach ? <AiJudgePage /> : <Navigate to="/dashboard" replace />} />
          {/* 舊檢查表連結保留導回主工作頁，避免書籤落到不存在的獨立 editor。 */}
          <Route
            path="/class-management/:classId/ai/checks/:sessionId/edit"
            element={canTeach ? <LegacyAiJudgeEditorRedirect /> : <Navigate to="/dashboard" replace />}
          />
          <Route path="/class-management/:classId" element={canTeach ? <ClassWorkspacePage /> : <Navigate to="/dashboard" replace />} />
          <Route path="/class-management/:classId/:section" element={canTeach ? <ClassWorkspacePage /> : <Navigate to="/dashboard" replace />} />

          {/* 系統管理 */}
          {isAdmin && (
            <>
              <Route path="/admin"     element={<AdminPage />} />
              {/* 原「系統設定」的七個分頁，2026-09 各自升格為獨立頁面 */}
              <Route path="/pve-connections" element={<PveConnectionsPage />} />
              <Route path="/scheduler" element={<SchedulerPage />} />
              <Route path="/governance" element={<GovernancePage />} />
              {/* 配額 2026-10 併入資源政策（原治理頁） */}
              <Route path="/quotas"    element={<Navigate to="/governance" replace />} />
              <Route path="/ldap"      element={<LdapPage />} />
              {/* 節點管理 2026-10 併入 PVE 管理 */}
              <Route path="/nodes"     element={<Navigate to="/pve-connections" replace />} />
              <Route path="/storage"   element={<StoragePage />} />
              {/* 舊的 /settings?tab=… 書籤依分頁導到對應的新頁面 */}
              <Route path="/settings"  element={<LegacySettingsRedirect />} />
              <Route path="/ip-management" element={<IpManagementPage />} />
              <Route path="/monitoring" element={<MonitoringPage />} />
              <Route path="/audit"     element={<AuditPage />} />
              <Route path="/feedback"  element={<FeedbackPage />} />
            </>
          )}
          <Route path="/jobs"      element={<JobsPage />} />

          {/* 網路 */}
          <Route path="/firewall"       element={<FirewallPage />} />
          {isAdmin && (
            <>
              <Route path="/domain"         element={<DomainPage />} />
              <Route path="/gateway"        element={<GatewayPage />} />
            </>
          )}

          {/* 404：不明路徑顯示找不到頁面，不再靜默導回儀表板 */}
          <Route path="*" element={<NotFoundPage />} />
        </Route>
      ) : (
        /* 未登入時所有路徑（含 /）都導向登入；對外的介紹頁是獨立的官網（site/）。
           帶上原本的站內路徑，登入後回到原頁，不要一律丟去首頁。
           主動登出時不帶 from：換帳號登入後不要回到前一個人的頁面。
           登入過期時帶上過期前的使用者 id，登入後換帳號時 loginReturnTarget 會擋下。 */
        <Route
          path="*"
          element={
            signedOut ? (
              <Navigate to="/login" replace />
            ) : expiredUserId != null ? (
              <Navigate
                to="/login"
                replace
                state={{
                  from: `${location.pathname}${location.search}`,
                  userId: expiredUserId,
                }}
              />
            ) : (
              <Navigate
                to="/login"
                replace
                state={{ from: `${location.pathname}${location.search}` }}
              />
            )
          }
        />
      )}
    </Routes>
  );
}

export default App;
