import { describe, expect, it } from "vitest";
import en from "../../../locales/en/common.json";
import ja from "../../../locales/ja/common.json";
import zhTW from "../../../locales/zh-TW/common.json";
import { ROUTE_GUIDES } from "../routeGuides";
import { ROUTE_DETAILED_GUIDES } from "./index";
import { PERSONAL_GUIDES } from "./personal";
import { RESOURCE_REVIEW_GUIDES } from "./resourceReview";
import { SYSTEM_OPS_GUIDES } from "./systemOps";
import { TEMPLATES_AND_AI_GUIDES } from "./templatesAndAi";

/* 這些路由的專屬導覽寫在 UserGuide.jsx（PAGE_GUIDES 等），不經 pageGuides */
const BUILT_IN = new Set([
  "dashboard", "courses", "course", "course-week", "my-resources", "resource-detail",
  "my-requests", "managed-resource-detail", "ai-api", "firewall", "domain",
]);

/* 只有通用導覽的路由：回收桶頁沒有 data-guide 錨點，專屬步驟需要先在頁面上加錨點；
   使用者回饋頁也先用通用導覽。新增頁面時不要直接加進這裡，要先寫專屬導覽 */
const GENERIC_ONLY = new Set(["recycle-bin", "feedback"]);

/* 值是函式的導覽依網址挑步驟，逐一餵進這些網址檢查 */
const SAMPLE_PATHS = {
  "class-workspace": [
    "/class-management/class-1",
    ...["students", "machines", "weekly", "progress", "classroom"].map((section) => `/class-management/class-1/${section}`),
  ],
};

const sources = import.meta.glob(["../../../**/*.jsx", "!../../../**/*.test.jsx"], {
  query: "?raw",
  import: "default",
  eager: true,
});

const ANCHOR_PATTERNS = [
  /* 選擇器字串 '[data-guide="..."]' 也符合這個樣式，不能拿它證明錨點存在，
     否則頁面上的錨點被刪掉測試還會過 */
  /(?<!\[)data-guide(-tab)?="([^"]+)"/g,
  /["']data-guide(-tab)?["']\s*:\s*["']([^"']+)["']/g,
];

function collectAnchors(text) {
  const found = [];
  for (const pattern of ANCHOR_PATTERNS) {
    for (const match of text.matchAll(pattern)) found.push(`${match[1] ? "tab" : "guide"}:${match[2]}`);
  }
  return found;
}

const definedAnchors = new Set(Object.values(sources).flatMap(collectAnchors));

function resolveGuides(id, entry) {
  if (typeof entry !== "function") return [entry];
  return (SAMPLE_PATHS[id] ?? []).map((path) => entry(path));
}

const guides = Object.entries(ROUTE_DETAILED_GUIDES).flatMap(([id, entry]) =>
  resolveGuides(id, entry).map((guide) => ({ id, guide })));

describe("page-specific guides", () => {
  it("does not count a selector string as an anchor definition", () => {
    expect(collectAnchors(`const selector = '[data-guide="ai-judge-sessions"]';`)).toEqual([]);
    expect(collectAnchors(`<div data-guide="ai-judge-sessions" />`)).toEqual(["guide:ai-judge-sessions"]);
    expect(collectAnchors(`<div data-guide-tab="keys" />`)).toEqual(["tab:keys"]);
  });

  it("gives every routed page a dedicated guide except the documented generic-only pages", () => {
    const missing = ROUTE_GUIDES
      .map((route) => route.id)
      .filter((id) => !BUILT_IN.has(id) && !GENERIC_ONLY.has(id) && !ROUTE_DETAILED_GUIDES[id]);
    expect(missing).toEqual([]);
    expect([...GENERIC_ONLY].filter((id) => !ROUTE_GUIDES.some((route) => route.id === id))).toEqual([]);
    expect([...GENERIC_ONLY].filter((id) => BUILT_IN.has(id) || ROUTE_DETAILED_GUIDES[id])).toEqual([]);
    expect(ROUTE_DETAILED_GUIDES["dashboard-admin"]).toBeTruthy();
    expect(ROUTE_DETAILED_GUIDES["dashboard-teacher"]).toBeTruthy();
  });

  it("resolves function guides for every sample path", () => {
    for (const [id, entry] of Object.entries(ROUTE_DETAILED_GUIDES)) {
      if (typeof entry === "function") expect(SAMPLE_PATHS[id]?.length).toBeGreaterThan(0);
    }
    for (const { guide } of guides) {
      expect(guide?.steps?.length).toBeGreaterThan(0);
    }
  });

  it("has every title and step text in all three languages", () => {
    const keys = guides.flatMap(({ guide }) => [
      guide.titleKey,
      ...guide.steps.flatMap((step) => [step.titleKey, step.textKey]),
    ]);
    for (const [lang, catalog] of [["zh-TW", zhTW], ["en", en], ["ja", ja]]) {
      expect(keys.filter((key) => !catalog[key]), lang).toEqual([]);
    }
  });

  it("points every selector at an anchor that exists in the page source", () => {
    const missing = guides.flatMap(({ id, guide }) => {
      const selectors = [
        guide.cleanupSelector,
        ...guide.steps.flatMap((step) => [
          step.selector, step.activateSelector, step.deactivateSelector,
          step.conditionSelector, step.performSelector,
        ]),
      ].filter(Boolean);
      return selectors
        .flatMap((selector) => [...selector.matchAll(/\[data-guide(-tab)?="([^"]+)"/g)])
        .map((match) => `${match[1] ? "tab" : "guide"}:${match[2]}`)
        .filter((anchor) => !definedAnchors.has(anchor))
        .map((anchor) => `${id} → ${anchor}`);
    });
    expect(missing).toEqual([]);
  });
});

function stepBySelector(guide, selector) {
  return guide.steps.find((step) => step.selector === selector);
}

describe("review guides never click a row or tab", () => {
  /* 點清單列會改動批量勾選或換選取並清空備註，點分頁也會清空備註；
     導覽只能指著目標，不能替使用者按 */
  it.each([
    ["request-review", RESOURCE_REVIEW_GUIDES["request-review"]],
    ["batch-review", RESOURCE_REVIEW_GUIDES["batch-review"]],
  ])("%s has no activateSelector on any step", (_id, guide) => {
    expect(guide.steps.every((step) => !step.activateSelector)).toBe(true);
  });

  it("gates the decision step on the decision bar itself", () => {
    for (const [guide, decision] of [
      [RESOURCE_REVIEW_GUIDES["request-review"], '[data-guide="request-review-decision"]'],
      [RESOURCE_REVIEW_GUIDES["batch-review"], '[data-guide="batch-review-decision"]'],
    ]) {
      const step = stepBySelector(guide, decision);
      expect(step.conditionSelector).toBe(decision);
    }
  });
});

describe("gateway guide never switches tabs", () => {
  /* 切分頁在有未儲存內容時會跳「捨棄變更」確認框，導覽不能替使用者點分頁，
     結束時也不能再點一次還原 */
  it("has no activateSelector and no cleanupSelector", () => {
    const guide = SYSTEM_OPS_GUIDES.gateway;
    expect(guide.cleanupSelector).toBeUndefined();
    expect(guide.steps.every((step) => !step.activateSelector)).toBe(true);
  });

  it("points the tab steps at the tab buttons themselves", () => {
    const guide = SYSTEM_OPS_GUIDES.gateway;
    for (const key of ["install", "certificate", "platform", "nginx", "wireguard"]) {
      expect(stepBySelector(guide, `[data-guide-tab="gateway-${key}"]`)).toBeTruthy();
    }
  });

  it("only lists the SSH steps while on the connection tab", () => {
    const guide = SYSTEM_OPS_GUIDES.gateway;
    for (const selector of ['[data-guide="gateway-ssh-form"]', '[data-guide="gateway-ssh-key"]']) {
      expect(stepBySelector(guide, selector).conditionSelector).toBe(selector);
    }
  });
});

describe("account guide never switches tabs", () => {
  /* 切分頁會卸載目前分頁，編輯中的個人資料或密碼會直接消失，
     導覽不能替使用者點分頁，結束時也不能再點一次還原 */
  it("has no activateSelector and no cleanupSelector", () => {
    const guide = PERSONAL_GUIDES.account;
    expect(guide.cleanupSelector).toBeUndefined();
    expect(guide.steps.every((step) => !step.activateSelector)).toBe(true);
  });

  it("only lists a step while on the tab that contains its target", () => {
    const guide = PERSONAL_GUIDES.account;
    for (const selector of [
      '[data-guide="account-profile-card"]',
      '[data-guide="account-password"]',
      '[data-guide="account-two-factor"]',
      '[data-guide="account-delete"]',
      '[data-guide="account-appearance-form"]',
      '[data-guide="account-theme-presets"]',
      '[data-guide="account-about"]',
      '[data-guide="account-feedback"]',
    ]) {
      expect(stepBySelector(guide, selector).conditionSelector).toBe(selector);
    }
  });
});

describe("AI guides gate row-only steps on the row element itself", () => {
  /* 表格有列不代表待審列或啟用中的金鑰存在；條件用整張表代判時，
     這兩步會被列入卻等不到目標，白等逾時後無聲結束 */
  it("gates ai-review-actions on itself", () => {
    const step = stepBySelector(TEMPLATES_AND_AI_GUIDES["ai-api-review"], '[data-guide="ai-review-actions"]');
    expect(step.conditionSelector).toBe('[data-guide="ai-review-actions"]');
  });

  it("gates ai-keys-admin-revoke on itself", () => {
    const step = stepBySelector(TEMPLATES_AND_AI_GUIDES["ai-api-keys"], '[data-guide="ai-keys-admin-revoke"]');
    expect(step.conditionSelector).toBe('[data-guide="ai-keys-admin-revoke"]');
  });
});
