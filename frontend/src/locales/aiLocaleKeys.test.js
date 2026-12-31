import { describe, expect, it } from "vitest";

import zhTW from "./zh-TW/ai.json";
import en from "./en/ai.json";
import ja from "./ja/ai.json";

/* 這些 key 已經沒有任何程式引用：舊版 AiMonitoringPage 版面留下的摘要／健康／
   runtime 區塊、聊天室常駐的重新載入按鈕、以及已移除的 PVE 維運助手。
   刪掉它們，避免維護者逐字翻譯三份用不到的字串。 */
const REMOVED_KEYS = [
  "AiApiChat.reloadModels",
  "AiPvePage.pageTitle",
  "AiMonitoringPage.colCallType",
  "AiMonitoringPage.colPreset",
  "AiMonitoringPage.callTypeRecommend",
  "AiMonitoringPage.callTypeChat",
  "AiMonitoringPage.callTypeAiNav",
  "AiMonitoringPage.callTypeTjRubric",
  "AiMonitoringPage.callTypeTjChat",
  "AiMonitoringPage.callTypeTjScriptGen",
  "AiMonitoringPage.callTypeTjScriptReview",
  "AiMonitoringPage.callTypeTjResultAi",
  "AiMonitoringPage.statSuccessRate",
  "AiMonitoringPage.statAvgLatency",
  "AiMonitoringPage.usageGroupTitle",
  "AiMonitoringPage.reliabilityGroupTitle",
  "AiMonitoringPage.statFailedCalls",
  "AiMonitoringPage.summaryNoData",
  "AiMonitoringPage.summaryRuntimeError",
  "AiMonitoringPage.summaryWorsening",
  "AiMonitoringPage.summaryStable",
  "AiMonitoringPage.summaryOfflineModels",
  "AiMonitoringPage.totalTokensShort",
  "AiMonitoringPage.activeUsersShort",
  "AiMonitoringPage.runtimeTitle",
  "AiMonitoringPage.checkedAt",
  "AiMonitoringPage.runtimeAvailable",
  "AiMonitoringPage.runtimeDegraded",
  "AiMonitoringPage.runtimeUnavailable",
  "AiMonitoringPage.runtimeNotConfigured",
  "AiMonitoringPage.runtimeUnknown",
  "AiMonitoringPage.readinessReady",
  "AiMonitoringPage.readinessNotReady",
  "AiMonitoringPage.runtimeLoadError",
  "AiMonitoringPage.noModelDiscovery",
  "AiMonitoringPage.modelBreakdownTitle",
  "AiMonitoringPage.breakdownCallsHeader",
  "AiMonitoringPage.breakdownTokensHeader",
  "AiMonitoringPage.breakdownErrorHeader",
  "AiMonitoringPage.readingTitle",
  "AiMonitoringPage.successfulCalls",
  "AiMonitoringPage.totalTokens",
  "AiMonitoringPage.clearSearch",
  "AiMonitoringPage.systemHealth",
  "AiMonitoringPage.healthChecking",
  "AiMonitoringPage.healthCheckingDesc",
  "AiMonitoringPage.healthHealthy",
  "AiMonitoringPage.healthHealthyDesc",
  "AiMonitoringPage.healthDegraded",
  "AiMonitoringPage.healthUsage",
  "AiMonitoringPage.healthGateway",
  "AiMonitoringPage.healthModels",
  "AiMonitoringPage.healthNormal",
  "AiMonitoringPage.healthUnavailable",
  "AiMonitoringPage.healthWaiting",
  "AiMonitoringPage.healthNeedsAttention",
  "AiMonitoringPage.healthModelCount",
  "AiMonitoringPage.attentionTitle",
  "AiMonitoringPage.attentionClear",
  "AiMonitoringPage.viewDetail",
  "AiMonitoringPage.openGateway",
  "AiMonitoringPage.viewModels",
  "AiMonitoringPage.viewFailedCalls",
  "AiMonitoringPage.viewApiCalls",
  "AiMonitoringPage.detailSummaryTitle",
];

/* 動態組出的 modelStatus_*、帶 count 的 attentionModelsTitle，以及同區間
   仍在使用的 key，不能被誤刪。 */
const KEPT_KEYS = [
  "AiApiChat.loadingModels",
  "AiMonitoringPage.loadingRuntime",
  "AiMonitoringPage.viewModelCalls",
  "AiMonitoringPage.attentionModelsTitle",
  "AiMonitoringPage.modelStatus_online",
  "AiMonitoringPage.modelStatus_degraded",
  "AiMonitoringPage.modelStatus_offline",
  "AiMonitoringPage.modelStatus_unknown",
];

/* 帶 count 的 key 英文只寫 _one／_other 變體，zh-TW／ja 只有裸 key；檢查時兩種都算存在。 */
const PLURAL_SUFFIXES = ["_zero", "_one", "_two", "_few", "_many", "_other"];
function hasKeyOrPlural(catalog, key) {
  return Object.hasOwn(catalog, key) || PLURAL_SUFFIXES.some((suffix) => Object.hasOwn(catalog, `${key}${suffix}`));
}

describe("ai locale keys", () => {
  it.each([["zh-TW", zhTW], ["en", en], ["ja", ja]])("%s no longer defines keys without any reference", (_lang, catalog) => {
    for (const key of REMOVED_KEYS) {
      expect(Object.hasOwn(catalog, key), key).toBe(false);
    }
  });

  it("en no longer defines the plural form of the removed healthModelCount", () => {
    expect(Object.hasOwn(en, "AiMonitoringPage.healthModelCount_one")).toBe(false);
  });

  it.each([["zh-TW", zhTW], ["en", en], ["ja", ja]])("%s still defines the keys the pages use", (_lang, catalog) => {
    for (const key of KEPT_KEYS) {
      expect(hasKeyOrPlural(catalog, key), key).toBe(true);
    }
  });
});
