import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useLocation } from "react-router-dom";
import { useTranslation } from "react-i18next";
import { useAuth } from "../../contexts/AuthContext";
import { isAdminUser } from "../../utils/roles";
import MIcon from "../MIcon";
import { AccountService } from "../../services/account";
import { ROUTE_DETAILED_GUIDES } from "./pageGuides";
import { getRouteGuide, USER_GUIDE_START_EVENT } from "./routeGuides";
import { clearArrivalCommand, peekArrivalCommand, registerGuideApi } from "./guideCommands";
import styles from "./UserGuide.module.scss";

/* AI 助手一次最多拿到幾個「指得到的步驟」；再多模型也挑不準，只是佔 prompt */
const MAX_LISTED_STEPS = 20;

const STUDENT_HOME_GUIDE = {
  id: "student-home",
  autoStart: true,
  titleKey: "UserGuide.studentHome.title",
  icon: "home",
  steps: [
    {
      selector: '[data-guide="home-schedule"]',
      titleKey: "UserGuide.studentHome.step1.title",
      textKey: "UserGuide.studentHome.step1.text",
    },
    {
      selector: '[data-guide="home-quick-templates"]',
      titleKey: "UserGuide.studentHome.step2.title",
      textKey: "UserGuide.studentHome.step2.text",
    },
    {
      selector: '[data-guide="home-other-needs"]',
      titleKey: "UserGuide.studentHome.step3.title",
      textKey: "UserGuide.studentHome.step3.text",
    },
  ],
};

const PAGE_GUIDES = {
  "/dashboard": STUDENT_HOME_GUIDE,
  "/courses": {
    id: "courses",
    titleKey: "UserGuide.courses.title",
    icon: "school",
    steps: [
      {
        selector: '[data-page-guide="header"]',
        titleKey: "UserGuide.courses.step1.title",
        textKey: "UserGuide.courses.step1.text",
      },
      {
        selector: '[data-guide="course-demo-card"]',
        deferred: true,
        titleKey: "UserGuide.courses.step2.title",
        textKey: "UserGuide.courses.step2.text",
      },
      {
        selector: '[data-guide="course-demo-open"]',
        performSelector: '[data-guide="course-demo-open"]',
        chainToGuide: "student-course",
        deferred: true,
        titleKey: "UserGuide.courses.step3.title",
        textKey: "UserGuide.courses.step3.text",
      },
    ],
  },
  "/my-requests": {
    id: "my-requests",
    autoStart: true,
    enterSelector: '[data-guide="request-create"]',
    enterTargetSelector: '[data-guide="request-resource-settings"]',
    /* 表單是導覽自己打開的：按「跳過」或關閉導覽時退回申請列表，完成導覽則留在表單讓學生接著填 */
    exitSelector: '[data-guide="request-form-back"]',
    titleKey: "UserGuide.myRequests.title",
    icon: "assignment",
    steps: [
      {
        selector: '[data-page-guide="header"]',
        titleKey: "UserGuide.myRequests.step1.title",
        textKey: "UserGuide.myRequests.step1.text",
      },
      {
        selector: '[data-guide="request-ai-helper-button"], [data-guide="request-ai-helper-panel"]',
        titleKey: "UserGuide.myRequests.step2.title",
        textKey: "UserGuide.myRequests.step2.text",
      },
      {
        selector: '[data-guide="request-resource-settings"]',
        titleKey: "UserGuide.myRequests.step3.title",
        textKey: "UserGuide.myRequests.step3.text",
      },
      {
        selector: '[data-guide="request-hardware"]',
        titleKey: "UserGuide.myRequests.step4.title",
        textKey: "UserGuide.myRequests.step4.text",
      },
      {
        selector: '[data-guide="request-schedule"]',
        titleKey: "UserGuide.myRequests.step5.title",
        textKey: "UserGuide.myRequests.step5.text",
      },
      {
        selector: '[data-guide="request-reason"]',
        titleKey: "UserGuide.myRequests.step6.title",
        textKey: "UserGuide.myRequests.step6.text",
      },
      {
        selector: '[data-guide="request-summary"]',
        titleKey: "UserGuide.myRequests.step7.title",
        textKey: "UserGuide.myRequests.step7.text",
      },
      {
        selector: '[data-guide="request-submit"]',
        titleKey: "UserGuide.myRequests.step8.title",
        textKey: "UserGuide.myRequests.step8.text",
      },
    ],
  },
  "/my-resources": {
    id: "my-resources",
    titleKey: "UserGuide.myResources.title",
    icon: "computer",
    steps: [
      {
        selector: '[data-guide="resource-quota"]',
        titleKey: "UserGuide.myResources.step1.title",
        textKey: "UserGuide.myResources.step1.text",
      },
      {
        selector: '[data-guide="resource-request"]',
        titleKey: "UserGuide.myResources.request.title",
        textKey: "UserGuide.myResources.request.text",
      },
      {
        selector: '[data-guide="resource-card"]',
        deferred: true,
        titleKey: "UserGuide.myResources.row.title",
        textKey: "UserGuide.myResources.row.text",
      },
      {
        selector: '[data-guide="resource-console"]',
        deferred: true,
        titleKey: "UserGuide.myResources.console.title",
        textKey: "UserGuide.myResources.console.text",
      },
      {
        selector: '[data-guide="resource-power-menu"]',
        activateSelector: '[data-guide="resource-more-actions"]',
        deferred: true,
        titleKey: "UserGuide.myResources.power.title",
        textKey: "UserGuide.myResources.power.text",
      },
      {
        selector: '[data-guide="resource-open-detail"]',
        performSelector: '[data-guide="resource-open-detail"]',
        chainToGuide: "resource-detail",
        deferred: true,
        titleKey: "UserGuide.myResources.detail.title",
        textKey: "UserGuide.myResources.detail.text",
      },
    ],
  },
  "/firewall": {
    id: "firewall",
    titleKey: "UserGuide.firewall.title",
    icon: "security",
    cleanupSelector: '[data-guide="connection-dialog-close"]',
    steps: [
      {
        selector: '[data-guide="firewall-drag-start"]',
        titleKey: "UserGuide.firewall.step1.title",
        textKey: "UserGuide.firewall.step1.text",
      },
      {
        selector: '[data-guide="firewall-map"]',
        demo: "drag-connection",
        titleKey: "UserGuide.firewall.dragMove.title",
        textKey: "UserGuide.firewall.dragMove.text",
      },
      {
        selector: '[data-guide="firewall-drag-end"]',
        titleKey: "UserGuide.firewall.dragTarget.title",
        textKey: "UserGuide.firewall.dragTarget.text",
      },
      {
        selector: '[data-guide="firewall-create"]',
        titleKey: "UserGuide.firewall.step2.title",
        textKey: "UserGuide.firewall.step2.text",
      },
      {
        selector: '[data-guide="connection-dialog-endpoints"]',
        activateSelector: '[data-guide="firewall-create"]',
        deferred: true,
        titleKey: "UserGuide.firewall.endpoints.title",
        textKey: "UserGuide.firewall.endpoints.text",
      },
      {
        selector: '[data-guide="connection-dialog-actions"]',
        deferred: true,
        titleKey: "UserGuide.firewall.dialogActions.title",
        textKey: "UserGuide.firewall.dialogActions.text",
      },
      {
        selector: '[data-guide="firewall-map"]',
        activateSelector: '[data-guide="connection-dialog-close"]',
        titleKey: "UserGuide.firewall.map.title",
        textKey: "UserGuide.firewall.map.text",
      },
      {
        selector: '[data-guide="firewall-tools"]',
        titleKey: "UserGuide.firewall.step4.title",
        textKey: "UserGuide.firewall.step4.text",
      },
    ],
  },
  "/domain": {
    id: "domain",
    titleKey: "UserGuide.domain.title",
    icon: "domain",
    cleanupSelector: '[data-guide="domain-modal-close"]',
    steps: [
      {
        selector: '[data-guide="domain-connect"]',
        titleKey: "UserGuide.domain.step1.title",
        textKey: "UserGuide.domain.step1.text",
      },
      {
        selector: '[data-guide="domain-config-form"]',
        activateSelector: '[data-guide="domain-settings-open"]',
        deferred: true,
        titleKey: "UserGuide.domain.configForm.title",
        textKey: "UserGuide.domain.configForm.text",
      },
      {
        selector: '[data-guide="domain-status"]',
        activateSelector: '[data-guide="domain-modal-close"]',
        titleKey: "UserGuide.domain.step2.title",
        textKey: "UserGuide.domain.step2.text",
      },
      {
        selector: '[data-guide="domain-zones"]',
        titleKey: "UserGuide.domain.step3.title",
        textKey: "UserGuide.domain.step3.text",
      },
      {
        selector: '[data-guide="domain-records"]',
        titleKey: "UserGuide.domain.step4.title",
        textKey: "UserGuide.domain.step4.text",
      },
      {
        selector: '[data-guide="domain-record-form"]',
        activateSelector: '[data-guide="domain-record-open"]',
        deferred: true,
        titleKey: "UserGuide.domain.recordForm.title",
        textKey: "UserGuide.domain.recordForm.text",
      },
    ],
  },
  "/ai-api": {
    id: "ai-api",
    titleKey: "UserGuide.aiApi.title",
    icon: "psychology",
    steps: [
      {
        selector: '[data-guide="ai-tabs"]',
        titleKey: "UserGuide.aiApi.step2.title",
        textKey: "UserGuide.aiApi.step2.text",
      },
      {
        selector: '[data-guide="ai-add-key"]',
        activateSelector: '[data-guide-tab="keys"]',
        titleKey: "UserGuide.aiApi.step3.title",
        textKey: "UserGuide.aiApi.step3.text",
      },
      {
        selector: '[data-guide="ai-apply-name"]',
        activateSelector: '[data-guide="ai-add-key"]',
        deactivateSelector: '[data-guide="ai-apply-close"]',
        titleKey: "UserGuide.aiApi.step4.title",
        textKey: "UserGuide.aiApi.step4.text",
      },
      {
        selector: '[data-guide="ai-apply-purpose"]',
        activateSelector: '[data-guide="ai-add-key"]',
        deactivateSelector: '[data-guide="ai-apply-close"]',
        titleKey: "UserGuide.aiApi.step5.title",
        textKey: "UserGuide.aiApi.step5.text",
      },
      {
        selector: '[data-guide="ai-apply-duration"]',
        activateSelector: '[data-guide="ai-add-key"]',
        deactivateSelector: '[data-guide="ai-apply-close"]',
        titleKey: "UserGuide.aiApi.step6.title",
        textKey: "UserGuide.aiApi.step6.text",
      },
      {
        selector: '[data-guide="ai-submit"]',
        activateSelector: '[data-guide="ai-add-key"]',
        deactivateSelector: '[data-guide="ai-apply-close"]',
        titleKey: "UserGuide.aiApi.step7.title",
        textKey: "UserGuide.aiApi.step7.text",
      },
      {
        selector: '[data-guide-tab="keys"]',
        activateSelector: '[data-guide-tab="keys"]',
        titleKey: "UserGuide.aiApi.step8.title",
        textKey: "UserGuide.aiApi.step8.text",
      },
      {
        selector: '[data-guide="ai-keys-content"]',
        activateSelector: '[data-guide-tab="keys"]',
        titleKey: "UserGuide.aiApi.step9.title",
        textKey: "UserGuide.aiApi.step9.text",
      },
      {
        selector: '[data-guide="ai-key-actions"]',
        activateSelector: '[data-guide-tab="keys"]',
        conditionSelector: '[data-guide-tab="keys"][data-guide-has-content="true"]',
        titleKey: "UserGuide.aiApi.step10.title",
        textKey: "UserGuide.aiApi.step10.text",
      },
      {
        selector: '[data-guide-tab="records"]',
        activateSelector: '[data-guide-tab="records"]',
        titleKey: "UserGuide.aiApi.step11.title",
        textKey: "UserGuide.aiApi.step11.text",
      },
      {
        selector: '[data-guide="ai-records-content"]',
        activateSelector: '[data-guide-tab="records"]',
        titleKey: "UserGuide.aiApi.step12.title",
        textKey: "UserGuide.aiApi.step12.text",
      },
      {
        selector: '[data-guide-tab="usage"]',
        activateSelector: '[data-guide-tab="usage"]',
        titleKey: "UserGuide.aiApi.step13.title",
        textKey: "UserGuide.aiApi.step13.text",
      },
      {
        selector: '[data-guide="ai-usage-panel"]',
        activateSelector: '[data-guide-tab="usage"]',
        titleKey: "UserGuide.aiApi.step14.title",
        textKey: "UserGuide.aiApi.step14.text",
      },
      {
        selector: '[data-guide="ai-route-usage"]',
        activateSelector: '[data-guide-tab="usage"]',
        titleKey: "UserGuide.aiApi.step15.title",
        textKey: "UserGuide.aiApi.step15.text",
      },
      {
        selector: '[data-guide="ai-usage-records"]',
        activateSelector: '[data-guide-tab="usage"]',
        titleKey: "UserGuide.aiApi.step16.title",
        textKey: "UserGuide.aiApi.step16.text",
      },
      {
        /* 指分頁本身：內容在載入中或查不到時沒有固定的錨點 */
        selector: '[data-guide-tab="models"]',
        activateSelector: '[data-guide-tab="models"]',
        titleKey: "UserGuide.aiApi.step17.title",
        textKey: "UserGuide.aiApi.step17.text",
      },
    ],
  },
};

const RESOURCE_DETAIL_GUIDE = {
  id: "resource-detail",
  titleKey: "UserGuide.resourceDetail.title",
  icon: "dns",
  steps: [
    { selector: '[data-guide="resource-detail-tabs"]', titleKey: "UserGuide.resourceDetail.step1.title", textKey: "UserGuide.resourceDetail.step1.text" },
    { selector: '[data-guide="resource-detail-overview"]', activateSelector: '[data-guide-tab="resource-overview"]', deferred: true, titleKey: "UserGuide.resourceDetail.step2.title", textKey: "UserGuide.resourceDetail.step2.text" },
    { selector: '[data-guide="resource-detail-screen"]', activateSelector: '[data-guide-tab="resource-screen"]', deferred: true, titleKey: "UserGuide.resourceDetail.screen.title", textKey: "UserGuide.resourceDetail.screen.text" },
    { selector: '[data-guide="resource-detail-monitoring"]', activateSelector: '[data-guide-tab="resource-monitoring"]', deferred: true, titleKey: "UserGuide.resourceDetail.step3.title", textKey: "UserGuide.resourceDetail.step3.text" },
    { selector: '[data-guide="resource-detail-specifications"]', activateSelector: '[data-guide-tab="resource-specifications"]', deferred: true, titleKey: "UserGuide.resourceDetail.step4.title", textKey: "UserGuide.resourceDetail.step4.text" },
    { selector: '[data-guide="resource-detail-snapshots"]', activateSelector: '[data-guide-tab="resource-snapshots"]', conditionSelector: '[data-guide-tab="resource-snapshots"]', deferred: true, titleKey: "UserGuide.resourceDetail.step5.title", textKey: "UserGuide.resourceDetail.step5.text" },
    { selector: '[data-guide="resource-detail-auditLogs"]', activateSelector: '[data-guide-tab="resource-auditLogs"]', deferred: true, titleKey: "UserGuide.resourceDetail.step6.title", textKey: "UserGuide.resourceDetail.step6.text" },
    { selector: '[data-guide="resource-detail-advanced"]', activateSelector: '[data-guide-tab="resource-advanced"]', deferred: true, titleKey: "UserGuide.resourceDetail.step7.title", textKey: "UserGuide.resourceDetail.step7.text" },
    { selector: '[data-guide="resource-setting-lifecycle"]', deferred: true, titleKey: "UserGuide.resourceDetail.step8.title", textKey: "UserGuide.resourceDetail.step8.text" },
    { selector: '[data-guide="resource-setting-firewall"]', deferred: true, titleKey: "UserGuide.resourceDetail.step9.title", textKey: "UserGuide.resourceDetail.step9.text" },
    { selector: '[data-guide="resource-setting-boot"]', deferred: true, titleKey: "UserGuide.resourceDetail.step10.title", textKey: "UserGuide.resourceDetail.step10.text" },
    { selector: '[data-guide="resource-setting-credentials"]', deferred: true, titleKey: "UserGuide.resourceDetail.step11.title", textKey: "UserGuide.resourceDetail.step11.text" },
    { selector: '[data-guide="resource-setting-sharing"]', deferred: true, titleKey: "UserGuide.resourceDetail.step13.title", textKey: "UserGuide.resourceDetail.step13.text" },
  ],
};

const STUDENT_COURSE_GUIDE = {
  id: "student-course",
  titleKey: "UserGuide.studentCourse.title",
  icon: "menu_book",
  steps: [
    { selector: '[data-guide="home-current-course"]', titleKey: "UserGuide.studentCourse.step1.title", textKey: "UserGuide.studentCourse.step1.text" },
    { selector: '[data-guide="home-progress"]', titleKey: "UserGuide.studentCourse.step2.title", textKey: "UserGuide.studentCourse.step2.text" },
    { selector: '[data-guide="home-start"]', optional: true, titleKey: "UserGuide.studentCourse.step3.title", textKey: "UserGuide.studentCourse.step3.text" },
    { selector: '[data-guide="home-tasks"]', titleKey: "UserGuide.studentCourse.step4.title", textKey: "UserGuide.studentCourse.step4.text" },
    {
      selector: '[data-guide="course-week-open"]',
      performSelector: '[data-guide="course-week-open"]',
      chainToGuide: "course-week",
      optional: true,
      titleKey: "UserGuide.studentCourse.step5.title",
      textKey: "UserGuide.studentCourse.step5.text",
    },
  ],
};

const COURSE_WEEK_GUIDE = {
  id: "course-week",
  titleKey: "UserGuide.courseWeek.title",
  icon: "event_note",
  steps: [
    { selector: '[data-guide="course-week-header"]', titleKey: "UserGuide.courseWeek.step1.title", textKey: "UserGuide.courseWeek.step1.text" },
    { selector: '[data-guide="course-week-feedback"]', titleKey: "UserGuide.courseWeek.step2.title", textKey: "UserGuide.courseWeek.step2.text" },
    { selector: '[data-guide="course-week-machine"]', titleKey: "UserGuide.courseWeek.step3.title", textKey: "UserGuide.courseWeek.step3.text" },
    { selector: '[data-guide="course-week-materials"]', optional: true, titleKey: "UserGuide.courseWeek.step4.title", textKey: "UserGuide.courseWeek.step4.text" },
  ],
};

/* home 跟 App.jsx 的 /dashboard 分流一致：admin → 管理首頁、teacher → 教師首頁、其他 → 學生首頁 */
function getDetailedGuide(pathname, routeId, home) {
  if (pathname === "/dashboard" && home !== "student") {
    return ROUTE_DETAILED_GUIDES[home === "admin" ? "dashboard-admin" : "dashboard-teacher"] ?? null;
  }
  if (/^\/courses\/[^/]+\/weeks\/[^/]+$/.test(pathname)) return COURSE_WEEK_GUIDE;
  if (/^\/courses\/[^/]+$/.test(pathname)) return STUDENT_COURSE_GUIDE;
  if (/^\/(?:my-resources|resource-mgmt)\/[^/]+$/.test(pathname)) return RESOURCE_DETAIL_GUIDE;
  const entry = PAGE_GUIDES[pathname] ?? ROUTE_DETAILED_GUIDES[routeId];
  return (typeof entry === "function" ? entry(pathname) : entry) ?? null;
}

const SPOTLIGHT_GAP = 8;

function getFirewallDragGeometry() {
  const preferredSources = [...document.querySelectorAll('[data-guide="firewall-drag-start"]')];
  const preferredTargets = [...document.querySelectorAll('[data-guide="firewall-drag-end"]')];
  const sourceHandles = preferredSources.length
    ? preferredSources
    : [...document.querySelectorAll('[data-firewall-handle="source"]')];
  const targetHandles = preferredTargets.length
    ? preferredTargets
    : [...document.querySelectorAll('[data-firewall-handle="target"]')];

  let best = null;
  sourceHandles.forEach((source) => {
    const sourceNode = source.closest(".react-flow__node");
    const sourceRect = source.getBoundingClientRect();
    const x1 = sourceRect.left + sourceRect.width / 2;
    const y1 = sourceRect.top + sourceRect.height / 2;

    targetHandles.forEach((target) => {
      if (sourceNode && target.closest(".react-flow__node") === sourceNode) return;
      const targetRect = target.getBoundingClientRect();
      const x2 = targetRect.left + targetRect.width / 2;
      const y2 = targetRect.top + targetRect.height / 2;
      const distance = Math.hypot(x2 - x1, y2 - y1);
      if (!best || distance < best.distance) best = { x1, y1, x2, y2, distance };
    });
  });

  return best;
}
const PANEL_WIDTH = 420;
const VIEWPORT_GAP = 16;
const EMPTY_SIMULATION_STEP = {
  selector: "[data-user-guide-empty-preview]",
  deferred: true,
  titleKey: "UserGuide.emptySimulation.title",
  textKey: "UserGuide.emptySimulation.text",
};

const SIMULATION_META = {
  resource: { icon: "dns", item: "demo-resource-01", status: "Running", detail: "CPU 2 · RAM 4 GB · Disk 40 GB" },
  review: { icon: "fact_check", item: "REQ-2026-001", status: "Pending review", detail: "Applicant · Requested resource · Reason" },
  configure: { icon: "tune", item: "Example setting", status: "Configured", detail: "Connection · Permissions · Default values" },
  monitor: { icon: "monitor_heart", item: "System metric", status: "Healthy", detail: "Current value · Trend · Alert threshold" },
  teaching: { icon: "school", item: "Example course", status: "Draft", detail: "Students · Weeks · Learning environment" },
  learning: { icon: "menu_book", item: "Example lesson", status: "In progress", detail: "Instructions · Machine · Assignment" },
  workflow: { icon: "account_tree", item: "Example workflow", status: "Ready", detail: "Source · Target · Rules" },
  request: { icon: "assignment", item: "Example request", status: "Draft", detail: "Requirements · Schedule · Review" },
  explore: { icon: "dashboard", item: "Example item", status: "Available", detail: "Overview · Details · Next action" },
};

function EmptyGuideSimulation({ profile, title, t }) {
  const meta = SIMULATION_META[profile] ?? SIMULATION_META.explore;
  return createPortal(
    <div className={styles.emptySimulation} data-user-guide-empty-preview="">
      <div className={styles.emptySimulationNotice}>
        <MIcon name="visibility" size={16} />
        <span>{t("UserGuide.emptySimulation.badge")}</span>
      </div>
      <div className={styles.emptySimulationWindow}>
        <div className={styles.emptySimulationBar}><i /><i /><i /><strong>{title}</strong></div>
        <div className={styles.emptySimulationBody}>
          <div className={styles.emptySimulationList}>
            <button type="button" className={styles.emptySimulationRow}>
              <MIcon name={meta.icon} size={21} />
              <span><strong>{meta.item}</strong><small>{meta.status}</small></span>
              <MIcon name="chevron_right" size={20} />
            </button>
            <span /><span />
          </div>
          <div className={styles.emptySimulationDetail}>
            <div className={styles.emptySimulationTabs}><b>{t("UserGuide.emptySimulation.overview")}</b><span>{t("UserGuide.emptySimulation.settings")}</span><span>{t("UserGuide.emptySimulation.history")}</span></div>
            <h3>{meta.item}</h3>
            <p>{meta.detail}</p>
            <div className={styles.emptySimulationFields}><i /><i /><i /></div>
            <button type="button">{t("UserGuide.emptySimulation.primaryAction")}</button>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}

function getPanelPosition() {
  const width = Math.min(PANEL_WIDTH, window.innerWidth - VIEWPORT_GAP * 2);

  return {
    left: Math.max(VIEWPORT_GAP, window.innerWidth - width - VIEWPORT_GAP),
    top: VIEWPORT_GAP,
    width,
    side: "pinned",
  };
}

export default function UserGuide() {
  const { t } = useTranslation("common");
  const location = useLocation();
  const { user, updateUser } = useAuth();
  const isStudent = user?.role === "student" && !user?.is_superuser;
  const home = isAdminUser(user) ? "admin" : user?.role === "teacher" ? "teacher" : "student";
  const guide = useMemo(() => {
    const routeGuide = getRouteGuide(location.pathname);
    if (!routeGuide) return null;
    const detailed = getDetailedGuide(location.pathname, routeGuide.id, home);
    if (!detailed) return routeGuide;
    // Viewing history does not reset with guide revisions.
    return {
      ...routeGuide,
      ...detailed,
      generic: false,
    };
  }, [home, location.pathname]);
  const [open, setOpen] = useState(false);
  const [step, setStep] = useState(0);
  const [pageTitle, setPageTitle] = useState("");
  const [targetRect, setTargetRect] = useState(null);
  const [gestureLine, setGestureLine] = useState(null);
  const [slot, setSlot] = useState(null);
  const [hasEmptyState, setHasEmptyState] = useState(false);
  /* 單步打光（AI 助手的「指給我看」）：{ step }。跟完整導覽分開的狀態——
     不算看過導覽（不寫 localStorage、不回報帳號），也不通知頁面進入示範模式 */
  const [spot, setSpot] = useState(null);
  const originalAiTab = useRef(null);
  // 這次導覽有沒有替使用者點 enterSelector（例如打開申請表單）；有才在跳過時用 exitSelector 退回去
  const enteredByGuide = useRef(false);
  const prevStepRef = useRef(null);

  useEffect(() => {
    if (!guide) {
      setSlot(null);
      return undefined;
    }
    const sync = () => {
      setSlot((prev) => (prev?.isConnected ? prev : document.querySelector("[data-user-guide-slot]")));
    };
    sync();
    // 頁面經 lazy 載入，slot 可能晚於本元件掛載才進 DOM，需持續觀察
    const observer = new MutationObserver(sync);
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [guide?.id]);

  const availableSteps = useMemo(() => {
    if (!guide || typeof document === "undefined") return [];
    const steps = guide.generic && hasEmptyState
      ? [...guide.steps, EMPTY_SIMULATION_STEP]
      : guide.steps;
    return steps.filter((item) => {
      /* conditionSelector 先於 deferred：條件不成立的步驟（例如這台機器沒有快照分頁）
         直接不列入，不要等目標逾時才跳過 */
      if (item.conditionSelector && !document.querySelector(item.conditionSelector)) return false;
      if (item.deferred) return true;
      const targetExists = document.querySelector(item.selector);
      if (item.optional) return targetExists;
      return targetExists
        || (item.activateSelector && document.querySelector(item.activateSelector));
    });
  }, [guide, hasEmptyState, open]);

  const current = availableSteps[step] ?? availableSteps[0];
  const showEmptySimulation = open && guide?.generic && current?.selector === EMPTY_SIMULATION_STEP.selector;
  const storageKey = guide
    ? `skylab:user-guide:seen:${user?.id ?? user?.email ?? "user"}:${guide.id}`
    : null;
  const seenOnAccount = user?.seen_user_guides?.includes(guide?.id) ?? false;
  const isLast = step >= availableSteps.length - 1;

  // Viewing is enough: leaving mid-tour must not cause another automatic prompt.
  useEffect(() => {
    if (!guide || !user?.id) return;
    let locallySeen = false;
    try {
      locallySeen = localStorage.getItem(storageKey) === "completed";
      if (open) localStorage.setItem(storageKey, "completed");
    } catch { /* Account persistence also works when browser storage is unavailable. */ }
    if (seenOnAccount || (!open && !locallySeen)) return;
    let active = true;
    AccountService.markUserGuideSeen(guide.id).then((me) => {
      if (active) updateUser({ seen_user_guides: me.seen_user_guides });
    }).catch(() => { /* Keep the local marker and retry on a later visit. */ });
    return () => { active = false; };
  }, [open, guide?.id, user?.id, storageKey, seenOnAccount, updateUser]);

  const displayTitle = guide?.titleKey ? t(guide.titleKey) : pageTitle || t("UserGuide.defaultPageTitle");

  useEffect(() => {
    setOpen(false);
    setStep(0);
    setTargetRect(null);
    setGestureLine(null);
  }, [guide?.id]);

  /* 換了頁，原本指著的東西就不在了。要寫在「換頁後打光」那個 effect 之前：
     同一次換頁先清掉舊的、再設新的 */
  useEffect(() => {
    setSpot(null);
  }, [location.pathname]);

  /* AI 助手下的「換頁後打光」命令：到了目標頁就取走。目標可能還沒 render 出來，
     定位那段會等它（最多 4 秒），等不到就自己收掉 */
  useEffect(() => {
    const command = peekArrivalCommand(location.pathname);
    if (command?.type !== "spot") return;
    clearArrivalCommand(command);
    const item = command.selector
      ? { selector: command.selector, title: command.title, text: command.text }
      : guide?.steps?.[Number(command.stepId)];
    if (item) setSpot({ step: item });
  }, [location.pathname, guide]);

  useEffect(() => {
    if (!open || !guide?.generic) {
      setHasEmptyState(false);
      return undefined;
    }
    const sync = () => setHasEmptyState(Boolean(document.querySelector("[data-empty-state]")));
    sync();
    const observer = new MutationObserver(sync);
    observer.observe(document.body, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [guide?.generic, open]);

  useEffect(() => {
    window.dispatchEvent(new CustomEvent("skylab:user-guide-state", {
      detail: { id: guide?.id ?? null, open: Boolean(open) },
    }));
    return () => {
      window.dispatchEvent(new CustomEvent("skylab:user-guide-state", {
        detail: { id: guide?.id ?? null, open: false },
      }));
    };
  }, [guide?.id, open]);

  useEffect(() => {
    if (!guide || !storageKey) return undefined;

    let chained = false;
    try {
      chained = sessionStorage.getItem("skylab:user-guide-chain") === guide.id;
      if (chained) sessionStorage.removeItem("skylab:user-guide-chain");
    } catch {
      // The guide remains available manually if session storage is unavailable.
    }
    if ((!guide.autoStart || !isStudent) && !chained) return undefined;

    if (!chained && seenOnAccount) return undefined;

    try {
      if (!chained && localStorage.getItem(storageKey) === "completed") return undefined;
    } catch {
      // 儲存空間不可用時，仍保留學生首次進入頁面的主動導覽。
    }

    // 頁面資料可能還在載入，等到至少一個導覽目標進 DOM 再開啟，
    // 否則 availableSteps 會以空陣列被 memo 住，之後手動點擊也打不開
    let timer = null;
    let attempts = 0;
    let entered = !guide.enterSelector;
    const tryOpen = () => {
      if (!entered && guide.enterTargetSelector && document.querySelector(guide.enterTargetSelector)) {
        entered = true;
      }
      if (!entered) {
        const trigger = document.querySelector(guide.enterSelector);
        if (trigger) {
          trigger.click();
          entered = true;
          enteredByGuide.current = true;
        }
      }
      if (entered && guide.steps.some((item) => document.querySelector(item.selector))) {
        setPageTitle(document.querySelector("h1")?.textContent?.trim() ?? "");
        setStep(0);
        setOpen(true);
        return;
      }
      if (attempts < 40) {
        attempts += 1;
        timer = window.setTimeout(tryOpen, 100);
      }
    };
    timer = window.setTimeout(tryOpen, 500);

    return () => window.clearTimeout(timer);
  }, [guide?.autoStart, guide?.enterSelector, guide?.enterTargetSelector, guide?.id, guide?.steps, isStudent, storageKey, seenOnAccount, location.pathname]);

  /* 現在要打光的那一步：單步打光優先，其次才是進行中的完整導覽 */
  const spotStep = spot?.step ?? null;
  const activeStep = spotStep ?? (open ? current : null) ?? null;

  useLayoutEffect(() => {
    if (!activeStep) {
      setTargetRect(null);
      setGestureLine(null);
      return undefined;
    }
    const current = activeStep;

    if (!spotStep) {
      // 離開上一步時，若該步有 deactivateSelector（例如關閉導覽開啟的彈窗），先點擊關閉
      const prevStep = prevStepRef.current;
      if (prevStep && prevStep !== current && prevStep.deactivateSelector) {
        document.querySelector(prevStep.deactivateSelector)?.click();
      }
      prevStepRef.current = current;
    }

    setTargetRect(null);
    setGestureLine(null);
    let target = null;
    let observer = null;
    let frame = null;
    let targetTimer = null;
    let settleTimer = null;
    let targetAttempts = 0;

    const update = () => {
      if (!target) return;
      const rect = target.getBoundingClientRect();
      setTargetRect({
        top: Math.max(0, rect.top - SPOTLIGHT_GAP),
        left: Math.max(0, rect.left - SPOTLIGHT_GAP),
        right: Math.min(window.innerWidth, rect.right + SPOTLIGHT_GAP),
        bottom: Math.min(window.innerHeight, rect.bottom + SPOTLIGHT_GAP),
        width: Math.min(window.innerWidth, rect.right + SPOTLIGHT_GAP) - Math.max(0, rect.left - SPOTLIGHT_GAP),
        height: Math.min(window.innerHeight, rect.bottom + SPOTLIGHT_GAP) - Math.max(0, rect.top - SPOTLIGHT_GAP),
      });
      setGestureLine(current.demo === "drag-connection" ? getFirewallDragGeometry() : null);
    };

    const activate = current.activateSelector
      ? document.querySelector(current.activateSelector)
      : null;
    /* 分頁是共用 Tabs（aria-selected），也可能是共用 SegmentedControl（aria-pressed），已選中就不再點 */
    const alreadyActive = activate?.getAttribute("aria-selected") === "true" || activate?.getAttribute("aria-pressed") === "true";
    if (activate && !alreadyActive) {
      /* 觸發鈕可能被橫向捲動的表格切在外面（AI 助手並排時版面變窄更常見）：先捲到看得見，
         它彈出的選單才不會定位到畫面外、被旁邊的面板蓋住 */
      activate.scrollIntoView?.({ block: "nearest", inline: "nearest" });
      activate.click();
    }

    const attachTarget = () => {
      target = document.querySelector(current.selector);
      if (!target && targetAttempts < 40) {
        targetAttempts += 1;
        targetTimer = window.setTimeout(attachTarget, 100);
        return;
      }
      target ??= activate;
      if (!target) {
        /* 單步打光指的東西不在畫面上（資料變了、頁面還沒載完）：安靜地收掉，不留一層看不見的遮罩 */
        if (spotStep) {
          setSpot(null);
          return;
        }
        /* 目標始終沒出現（例如容器沒有「開機選項」卡片）：沒有 targetRect 面板就不會顯示，
           導覽會卡在看不見的一步，直接跳到下一步 */
        if (step + 1 < availableSteps.length) setStep(step + 1);
        else complete();
        return;
      }
      target.scrollIntoView({ behavior: "smooth", block: "center", inline: "nearest" });
      frame = window.requestAnimationFrame(update);
      settleTimer = window.setTimeout(update, 360);
      observer = new ResizeObserver(update);
      observer.observe(target);
    };

    targetTimer = window.setTimeout(attachTarget, current.activateSelector ? 80 : 0);
    window.addEventListener("resize", update);
    window.addEventListener("scroll", update, true);

    return () => {
      if (frame) window.cancelAnimationFrame(frame);
      window.clearTimeout(targetTimer);
      window.clearTimeout(settleTimer);
      window.removeEventListener("resize", update);
      window.removeEventListener("scroll", update, true);
      observer?.disconnect();
      setGestureLine(null);
    };
  }, [activeStep]);

  const start = () => {
    if (!guide) return;
    setSpot(null);
    if (guide.id === "ai-api") {
      /* 分頁是共用 Tabs（role="tab"＋aria-selected） */
      originalAiTab.current = document.querySelector('[role="tab"][data-guide-tab][aria-selected="true"]')?.dataset.guideTab ?? null;
    }
    // 先關再開：availableSteps 以 open 為 memo 依賴，重開才會用當下 DOM 重算，
    // 也讓 auto-start 搶跑失敗後（open 已為 true）的點擊仍能生效
    setOpen(false);
    setStep(0);
    const trigger = guide.enterSelector ? document.querySelector(guide.enterSelector) : null;
    if (trigger) {
      trigger.click();
      enteredByGuide.current = true;
    }
    window.setTimeout(() => {
      setPageTitle(document.querySelector("h1")?.textContent?.trim() ?? "");
      setOpen(true);
    }, trigger ? 260 : 80);
  };

  /* 對外命令（guideCommands.js）。註冊一次，每次 render 後換成拿得到最新狀態的實作 */
  const commandRef = useRef(null);
  useEffect(() => {
    commandRef.current = guide ? {
      /* 現在指得到的步驟：目標（或切到它的分頁鈕）在 DOM 裡才列。會換頁的步驟與手勢示範不列——
         那是完整導覽才有意義的東西；通用導覽的步驟（頁首、主要區塊）太籠統，也不列 */
      listSteps: () => (guide.generic ? [] : guide.steps
        .map((item, index) => ({ item, index }))
        .filter(({ item }) => !item.performSelector && !item.demo
          && (!item.conditionSelector || document.querySelector(item.conditionSelector))
          && (document.querySelector(item.selector)
            || (item.activateSelector && document.querySelector(item.activateSelector))))
        .slice(0, MAX_LISTED_STEPS)
        .map(({ item, index }) => ({ id: String(index), title: t(item.titleKey) }))),
      spotStep: (stepId) => {
        const item = guide.generic ? null : guide.steps[Number(stepId)];
        if (!item) return false;
        setOpen(false);
        setSpot({ step: item });
        return true;
      },
      spotSelector: ({ selector, title, text }) => {
        if (!selector) return false;
        setOpen(false);
        setSpot({ step: { selector, title, text } });
        return true;
      },
    } : null;
  });
  useEffect(() => registerGuideApi({
    listSteps: () => commandRef.current?.listSteps() ?? [],
    spotStep: (stepId) => commandRef.current?.spotStep(stepId) ?? false,
    spotSelector: (payload) => commandRef.current?.spotSelector(payload) ?? false,
  }), []);

  // 頁首 ? 以外的入口用事件啟動，和頁首 ? 按鈕走同一個 start（start 在沒有導覽的頁面會直接返回）
  const startRef = useRef(null);
  startRef.current = start;
  useEffect(() => {
    const handleStart = () => startRef.current?.();
    window.addEventListener(USER_GUIDE_START_EVENT, handleStart);
    return () => window.removeEventListener(USER_GUIDE_START_EVENT, handleStart);
  }, []);

  if (!guide) return null;

  /* dismissed：使用者按「跳過」或右上角關閉，不是走完最後一步 */
  const complete = ({ dismissed = false } = {}) => {
    try {
      localStorage.setItem(storageKey, "completed");
    } catch {
      // 儲存空間不可用時，只關閉本次導覽。
    }
    const activeStep = availableSteps[step] ?? availableSteps[0];
    setOpen(false);
    setStep(0);
    document.querySelector(guide.cleanupSelector)?.click();
    if (dismissed && enteredByGuide.current && guide.exitSelector) {
      document.querySelector(guide.exitSelector)?.click();
    }
    enteredByGuide.current = false;
    prevStepRef.current = null;
    if (activeStep?.deactivateSelector) {
      document.querySelector(activeStep.deactivateSelector)?.click();
    }
    if (guide.id === "ai-api" && originalAiTab.current) {
      document.querySelector(`[data-guide-tab="${originalAiTab.current}"]`)?.click();
      originalAiTab.current = null;
    }
  };

  const closeSpot = () => setSpot(null);

  const next = () => {
    if (current.performSelector) {
      try {
        if (current.chainToGuide) sessionStorage.setItem("skylab:user-guide-chain", current.chainToGuide);
      } catch {
        // Cross-page continuation is best-effort when session storage is unavailable.
      }
      const trigger = document.querySelector(current.performSelector);
      if (trigger) {
        trigger.click();
        return;
      }
    }
    if (isLast) complete();
    else setStep((value) => value + 1);
  };

  const panelPosition = targetRect ? getPanelPosition() : null;

  return (
    <>
      {showEmptySimulation && <EmptyGuideSimulation profile={guide.profile} title={displayTitle} t={t} />}
      {/* 只掛在頁首標題旁的 slot；找不到（頁面還在載入、沒有頁首）就不顯示，
          不再退回浮在右下角，免得載入中閃現、疊在 AI 助手鈕上 */}
      {slot && createPortal(
        <button
          type="button"
          data-user-guide-trigger=""
          className={styles.helpButton}
          onClick={start}
          aria-label={t("UserGuide.openGuideAriaLabel", { title: displayTitle })}
          title={t("UserGuide.guideTitleAttr", { title: displayTitle })}
        >
          <MIcon name="help_outline" size={16} />
        </button>,
        slot
      )}

      {/* 單步打光：同一套遮罩與聚光框，面板只有標題、說明與一顆「知道了」。
          點被指著的東西也是收掉——讓出畫面，使用者接著自己操作 */}
      {spotStep && targetRect && panelPosition && (
        <div className={styles.layer}>
          <div className={styles.guideBackdrop} aria-hidden="true" />
          <div
            className={styles.spotlight}
            style={{
              top: targetRect.top,
              left: targetRect.left,
              width: targetRect.width,
              height: targetRect.height,
            }}
          />
          <button
            type="button"
            className={styles.targetShield}
            style={{
              top: targetRect.top,
              left: targetRect.left,
              width: targetRect.width,
              height: targetRect.height,
            }}
            onClick={closeSpot}
            aria-label={t("UserGuide.spotDismissButton")}
          />
          <section
            className={styles.panel}
            data-side={panelPosition.side}
            style={{ left: panelPosition.left, top: panelPosition.top, width: panelPosition.width }}
            role="dialog"
            aria-modal="true"
            aria-labelledby="global-guide-spot-title"
          >
            <div className={styles.header}>
              <span className={styles.icon}><MIcon name="ads_click" size={22} /></span>
              <div>
                <small>{t("UserGuide.spotSubtitle")}</small>
              </div>
              <button type="button" onClick={closeSpot} aria-label={t("UserGuide.closeGuideAriaLabel")}>
                <MIcon name="close" size={19} />
              </button>
            </div>

            <div className={styles.content}>
              <h2 id="global-guide-spot-title">{spotStep.title ?? t(spotStep.titleKey)}</h2>
              {(spotStep.text || spotStep.textKey) && <p>{spotStep.text ?? t(spotStep.textKey)}</p>}
            </div>

            <div className={styles.actions}>
              <span />
              <div>
                <button type="button" className={styles.next} onClick={closeSpot}>
                  {t("UserGuide.spotDismissButton")}
                  <MIcon name="check" size={17} />
                </button>
              </div>
            </div>
          </section>
        </div>
      )}

      {!spotStep && open && current && targetRect && panelPosition && (
        <div className={styles.layer}>
          <div className={styles.guideBackdrop} aria-hidden="true" />
          <div
            className={styles.spotlight}
            style={{
              top: targetRect.top,
              left: targetRect.left,
              width: targetRect.width,
              height: targetRect.height,
            }}
          />
          <button
            type="button"
            className={styles.targetShield}
            style={{
              top: targetRect.top,
              left: targetRect.left,
              width: targetRect.width,
              height: targetRect.height,
            }}
            onClick={next}
            aria-label={t("UserGuide.nextStepAriaLabel")}
          />

          {current.demo === "drag-connection" && gestureLine && (
            <div className={styles.gestureDemo} aria-hidden="true">
              <svg className={styles.gestureSvg}>
                <line
                  className={styles.gestureLineBase}
                  x1={gestureLine.x1}
                  y1={gestureLine.y1}
                  x2={gestureLine.x2}
                  y2={gestureLine.y2}
                />
                <line
                  className={styles.gestureLine}
                  pathLength="1"
                  x1={gestureLine.x1}
                  y1={gestureLine.y1}
                  x2={gestureLine.x2}
                  y2={gestureLine.y2}
                />
              </svg>
              <span
                className={`${styles.gesturePoint} ${styles.gesturePointStart}`}
                style={{ left: gestureLine.x1, top: gestureLine.y1 }}
              />
              <span
                className={`${styles.gesturePoint} ${styles.gesturePointEnd}`}
                style={{ left: gestureLine.x2, top: gestureLine.y2 }}
              />
              <span
                className={styles.gestureCursor}
                style={{
                  left: gestureLine.x1,
                  top: gestureLine.y1,
                  "--guide-drag-x": `${gestureLine.x2 - gestureLine.x1}px`,
                  "--guide-drag-y": `${gestureLine.y2 - gestureLine.y1}px`,
                }}
              >
                <MIcon name="near_me" size={28} />
              </span>
            </div>
          )}

          <section
            className={styles.panel}
            data-side={panelPosition.side}
            style={{ left: panelPosition.left, top: panelPosition.top, width: panelPosition.width }}
            role="dialog"
            aria-modal="true"
            aria-labelledby="global-guide-title"
          >
            <div className={styles.header}>
              <span className={styles.icon}><MIcon name={guide.icon} size={22} /></span>
              <div>
                <small>{t("UserGuide.tourSubtitle", { title: displayTitle })}</small>
                <strong>{step + 1} / {availableSteps.length}</strong>
              </div>
              <button type="button" onClick={() => complete({ dismissed: true })} aria-label={t("UserGuide.closeGuideAriaLabel")}>
                <MIcon name="close" size={19} />
              </button>
            </div>

            <div className={styles.content}>
              <h2 id="global-guide-title">{t(current.titleKey)}</h2>
              <p>{t(current.textKey)}</p>
            </div>

            <div className={styles.progress} aria-label={t("UserGuide.progressAriaLabel", { current: step + 1, total: availableSteps.length })}>
              {/* 進度點順序固定，用索引當 key；selector 會重複（如防火牆導覽兩步都指 firewall-map） */}
              {availableSteps.map((item, index) => (
                <span key={index} className={index <= step ? styles.progressActive : ""} />
              ))}
            </div>

            <div className={styles.actions}>
              <button type="button" className={styles.skip} onClick={() => complete({ dismissed: true })}>{t("UserGuide.skipButton")}</button>
              <div>
                {step > 0 && (
                  <button type="button" className={styles.back} onClick={() => setStep((value) => value - 1)}>
                    {t("UserGuide.backButton")}
                  </button>
                )}
                <button type="button" className={styles.next} onClick={next}>
                  {isLast ? t("UserGuide.finishButton") : t("UserGuide.nextButton")}
                  <MIcon name={isLast ? "check" : "arrow_forward"} size={17} />
                </button>
              </div>
            </div>
          </section>
        </div>
      )}
    </>
  );
}
