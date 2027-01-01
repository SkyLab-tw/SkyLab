import { describe, expect, it } from "vitest";
import appSource from "../../App.jsx?raw";
import userGuideSource from "./UserGuide.jsx?raw";
import { getRouteGuide, ROUTE_GUIDES } from "./routeGuides";
import { ROUTE_DETAILED_GUIDES } from "./pageGuides";

/* 不在 DashboardLayout 內的頁面（登入前與初始化精靈）與未命名的 404 路由，沒有導覽可開 */
const NON_GUIDE_PATHS = new Set(["/login", "/reset-password", "/setup", "*"]);

/* 只負責轉址的路由不會停在這個路徑上，不需要導覽 */
const REDIRECT_PATHS = new Set([
  "/dashboard/course/:classId",
  "/ai-management",
  "/class-management/new",
  "/class-management/:classId/ai/checks/:sessionId/edit",
  "/quotas",
  "/nodes",
  "/settings",
]);

function samplePath(path) {
  return path.replace(/:[^/]+/g, "sample-1");
}

function routeSnippet(path) {
  const start = appSource.indexOf(`path="${path}"`);
  if (start < 0) return "";
  const next = appSource.indexOf("<Route", start + 1);
  return next < 0 ? appSource.slice(start) : appSource.slice(start, next);
}

/* 函式型專屬導覽依網址挑步驟，逐一餵進這些網址檢查（與 pageGuides.test.js 同一批範例） */
const FUNCTION_GUIDE_SAMPLES = {
  "class-workspace": [
    "/class-management/class-1",
    ...["students", "machines", "weekly", "progress", "classroom"].map((section) => `/class-management/class-1/${section}`),
  ],
};

function resolveDetailedGuides(id, entry) {
  if (typeof entry !== "function") return [entry];
  const samples = FUNCTION_GUIDE_SAMPLES[id];
  expect(samples?.length, `function guide ${id} needs sample paths`).toBeGreaterThan(0);
  return samples.map((path) => entry(path));
}

describe("route guide catalog", () => {
  it("covers every application route in App.jsx except the documented non-guide and redirect routes", () => {
    const paths = [...new Set([...appSource.matchAll(/path="([^"]+)"/g)].map((match) => match[1]))];
    expect(paths.length).toBeGreaterThan(0);
    /* 排除清單不能留舊項目：App.jsx 刪掉或改名後，這裡會先紅 */
    expect([...NON_GUIDE_PATHS, ...REDIRECT_PATHS].filter((path) => !paths.includes(path))).toEqual([]);
    const missing = paths.filter((path) => !NON_GUIDE_PATHS.has(path)
      && !REDIRECT_PATHS.has(path)
      && !getRouteGuide(samplePath(path)));
    expect(missing).toEqual([]);
    /* 轉址清單也不能變成假的：列入的路由必須還在轉址 */
    for (const path of REDIRECT_PATHS) {
      expect(routeSnippet(path), path).toMatch(/Navigate|Redirect/);
    }
  });

  it("gives the recycle bin and feedback pages a generic guide", () => {
    expect(getRouteGuide("/recycle-bin")).toMatchObject({ id: "recycle-bin", generic: true });
    expect(getRouteGuide("/feedback")).toMatchObject({ id: "feedback", generic: true });
  });

  it("does not set autoStart on any route catalog entry", () => {
    for (const route of ROUTE_GUIDES) {
      expect(route.autoStart).not.toBe(true);
    }
  });

  it("does not set autoStart on any detailed guide", () => {
    const autoStarting = Object.entries(ROUTE_DETAILED_GUIDES).flatMap(([id, entry]) =>
      resolveDetailedGuides(id, entry)
        .filter((guide) => guide?.autoStart === true)
        .map(() => id));
    expect(autoStarting).toEqual([]);
  });

  it("only the student home and my-requests built-in guides auto-start", () => {
    /* PAGE_GUIDES 沒有匯出，autoStart 只寫在 UserGuide.jsx 的內建導覽上，所以直接檢查它的原始碼。
       學生首頁（/dashboard）實際上會自動開啟，來源是 STUDENT_HOME_GUIDE，
       不是 getRouteGuide("/dashboard") 回傳的通用導覽。 */
    const definitions = [...userGuideSource.matchAll(/autoStart\s*:\s*([^,\n]+)/g)];
    expect(definitions.map((match) => match[1].trim())).toEqual(["true", "true"]);

    const studentHome = userGuideSource.slice(
      userGuideSource.indexOf("const STUDENT_HOME_GUIDE"),
      userGuideSource.indexOf("const PAGE_GUIDES"),
    );
    expect(studentHome).toContain('id: "student-home"');
    expect(studentHome).toContain("autoStart: true");

    const myRequestsStart = userGuideSource.indexOf('"/my-requests":');
    const myRequests = userGuideSource.slice(
      myRequestsStart,
      userGuideSource.indexOf('"/my-resources":', myRequestsStart),
    );
    expect(myRequests).toContain('id: "my-requests"');
    expect(myRequests).toContain("autoStart: true");

    expect(getRouteGuide("/dashboard").autoStart).toBeFalsy();
    expect(getRouteGuide("/class-management/class-1").autoStart).toBeFalsy();
    expect(getRouteGuide("/monitoring").autoStart).toBeFalsy();
  });

  it("provides an empty-state simulation profile for every generic route", () => {
    const supportedProfiles = new Set([
      "resource", "review", "configure", "monitor", "teaching",
      "learning", "workflow", "request", "explore",
    ]);
    for (const route of ROUTE_GUIDES) {
      const samplePath = route.id === "resource-detail" ? "/my-resources/101" : null;
      expect(supportedProfiles.has(route.profile)).toBe(true);
      if (samplePath) expect(getRouteGuide(samplePath).generic).toBe(true);
    }
  });
});
