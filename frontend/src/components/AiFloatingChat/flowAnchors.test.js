import { describe, expect, test } from "vitest";
import { FLOW_ANCHORS, flowAnchor } from "./flowAnchors";

/* 跟 pageGuides.test.js 同一套做法：把頁面原始碼整批讀進來，找出實際存在的錨點 */
const sources = import.meta.glob(["../../**/*.jsx", "!../../**/*.test.jsx"], {
  query: "?raw",
  import: "default",
  eager: true,
});

/* 只認頁面上真的寫的屬性：選擇器字串 '[data-guide="..."]' 也長得一樣，
   不能拿它證明自己存在，否則頁面上的錨點被刪掉測試還會過。錨點也有幾種
   非字面量寫法：props 物件、data-guide={... ? "x" : ...}、模板字串前綴、
   以及把值當 guide／openGuide／guideId 傳給共用元件（元件再寫成 data-guide） */
const ANCHOR_PATTERNS = [
  /(?<!\[)data-(page-)?guide="([^"]+)"/g,
  /["']data-(page-)?guide["']\s*:\s*["']([^"']+)["']/g,
  /data-(page-)?guide=\{[^}]*?["']([a-z][a-z0-9-]*)["']/g,
  /data-(page-)?guide=\{`([^${]+)\$\{/g,
  /\s(?:guide|openGuide|guideId)="([^"]+)"/g,
];

function collectDefinedAnchors(text) {
  return ANCHOR_PATTERNS.flatMap((pattern, patternIndex) =>
    [...text.matchAll(pattern)].map((match) => {
      if (patternIndex === 3) return `${match[1] ? "page-guide" : "guide"}:${match[2]}*`;
      if (patternIndex === 4) return `guide:${match[1]}`;
      return `${match[1] ? "page-guide" : "guide"}:${match[2]}`;
    }));
}

const definedAnchors = new Set(Object.values(sources).flatMap(collectDefinedAnchors));

function isDefined(anchor) {
  if (definedAnchors.has(anchor)) return true;
  return [...definedAnchors].some((entry) => entry.endsWith("*") && anchor.startsWith(entry.slice(0, -1)));
}

/* UserGuide.jsx 的 PAGE_GUIDES 不經 pageGuides，選擇器也只寫在那裡；
   拿掉上面那條排除規則的情況下，它們自己就會被當成錨點定義，所以另外從它的原始碼抽出來檢查 */
const userGuideSource = Object.entries(sources).find(([path]) => path.endsWith("/UserGuide.jsx"))?.[1];

describe("流程步驟的錨點對照", () => {
  test("每個 selector 都指向頁面原始碼裡還在的錨點", () => {
    const missing = Object.entries(FLOW_ANCHORS).flatMap(([flowId, steps]) =>
      Object.entries(steps).flatMap(([index, selector]) =>
        [...selector.matchAll(/\[data-(page-)?guide="([^"]+)"\]/g)]
          .map((match) => `${match[1] ? "page-guide" : "guide"}:${match[2]}`)
          .filter((anchor) => !isDefined(anchor))
          .map((anchor) => `${flowId}[${index}] → ${anchor}`)));
    expect(missing).toEqual([]);
  });

  test("UserGuide 的內建導覽選擇器也都指向頁面原始碼裡還在的錨點", () => {
    expect(userGuideSource).toBeTruthy();
    const missing = [...userGuideSource.matchAll(/\[data-(page-)?guide="([^"]+)"/g)]
      .map((match) => `${match[1] ? "page-guide" : "guide"}:${match[2]}`)
      .filter((anchor) => !isDefined(anchor));
    expect([...new Set(missing)]).toEqual([]);
  });

  test("選擇器字串不算錨點定義，屬性與 props 寫法才算", () => {
    expect(collectDefinedAnchors(`const selector = '[data-guide="only-selector"]';`)).toEqual([]);
    expect(collectDefinedAnchors(`<div data-guide="on-page" />`)).toEqual(["guide:on-page"]);
    expect(collectDefinedAnchors(`<div {...{ "data-page-guide": "header" }} />`)).toEqual(["page-guide:header"]);
    expect(collectDefinedAnchors(`const s = '[data-guide="firewall-create"]'; <button data-guide="firewall-create" />`))
      .toEqual(["guide:firewall-create"]);
    expect(collectDefinedAnchors(`<span data-guide={ready ? "course-week-open" : undefined} />`))
      .toEqual(["guide:course-week-open"]);
    expect(collectDefinedAnchors(`<div data-guide={\`resource-detail-\${tab}\`} />`))
      .toEqual(["guide:resource-detail-*"]);
    expect(collectDefinedAnchors(`<CourseTicket guide="course-demo-card" openGuide="course-demo-open" />`))
      .toEqual(["guide:course-demo-card", "guide:course-demo-open"]);
  });

  test("每個 selector 都是 data-guide／data-page-guide 錨點，不靠 class 或標籤", () => {
    for (const steps of Object.values(FLOW_ANCHORS)) {
      for (const selector of Object.values(steps)) {
        expect(selector).toMatch(/^\[data-(page-)?guide="[a-z0-9-]+"\]$/);
      }
    }
  });

  test("沒登錄的流程或步驟回 null，呼叫端就只換頁不打光", () => {
    expect(flowAnchor("publish_service", 1)).toBe('[data-guide="firewall-create"]');
    expect(flowAnchor("request_machine", 1)).toBeNull();
    expect(flowAnchor("unknown_flow", 0)).toBeNull();
  });
});
