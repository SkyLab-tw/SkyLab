import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { beforeAll, describe, expect, test } from "vitest";

import i18n from "../i18n";
import enCommon from "./en/common.json";
import jaCommon from "./ja/common.json";
import zhTWCommon from "./zh-TW/common.json";
import en from "./en/teaching.json";
import ja from "./ja/teaching.json";
import zhTW from "./zh-TW/teaching.json";

beforeAll(() => i18n.loadLanguages(["en"]));

describe("班級狀態的徽章與篩選用同一個名稱", () => {
  test("英文的 active 徽章與篩選都叫 Ready for class", () => {
    expect(en["ClassManagementPage.statusActive"]).toBe("Ready for class");
    expect(en["ClassManagementPage.filterActive"]).toBe("Ready for class");
    expect(en["ClassManagementPage.filterActive"]).toBe(en["ClassManagementPage.statusActive"]);
  });

  test("中文與日文的徽章與篩選也一致", () => {
    expect(zhTW["ClassManagementPage.statusActive"]).toBe(zhTW["ClassManagementPage.filterActive"]);
    expect(ja["ClassManagementPage.statusActive"]).toBe(ja["ClassManagementPage.filterActive"]);
  });
});

describe("課程最後一個課次的標籤", () => {
  test("英文寫 Final week，不會被讀成上週", () => {
    expect(en["ClassWorkspacePage.weekLabelLastWeek"]).toBe("Final week");
    expect(en["ClassWorkspacePage.weekLabelLastWeek"]).not.toBe("Last week");
    expect(zhTW["ClassWorkspacePage.weekLabelLastWeek"]).toBe("最後一週");
    expect(ja["ClassWorkspacePage.weekLabelLastWeek"]).toBe("最終週");
  });
});

describe("發布中的按鈕文字", () => {
  test("英文用刪節號表示進行中，不是問號", () => {
    expect(en["CourseTemplateEditorPage.publishing"]).toBe("Publishing…");
    expect(en["CourseTemplateEditorPage.publishing"]).not.toContain("?");
    expect(zhTW["CourseTemplateEditorPage.publishing"]).toBe("發布中…");
    expect(ja["CourseTemplateEditorPage.publishing"]).toBe("公開中…");
  });
});

describe("執行範圍與提案數量的單複數", () => {
  test("每位學生一台機器時，單數形也要寫 per student", () => {
    expect(en["AiJudgePanel.runScope_one"]).toBe("Runs on ({{count}} machine per student)");
    expect(en["AiJudgePanel.runScope"]).toBe("Runs on ({{count}} machines per student)");
    const t = i18n.getFixedT("en", "teaching");
    expect(t("AiJudgePanel.runScope", { count: 1 })).toBe("Runs on (1 machine per student)");
    expect(t("AiJudgePanel.runScope", { count: 2 })).toBe("Runs on (2 machines per student)");
  });

  test("提案數量為 1 時用單數", () => {
    expect(en["AiJudgePanel.toolProposalCreatedCount_one"]).toBe("{{count}} proposal created");
    expect(en["AiJudgePanel.toolProposalCreatedCount"]).toBe("{{count}} proposals created");
    expect(en["AiJudgePanel.toolProposalUpdatedCount_one"]).toBe("{{count}} change proposal sent");
    expect(en["AiJudgePanel.toolProposalUpdatedCount"]).toBe("{{count}} change proposals sent");
    const t = i18n.getFixedT("en", "teaching");
    expect(t("AiJudgePanel.toolProposalCreatedCount", { count: 1 })).toBe("1 proposal created");
    expect(t("AiJudgePanel.toolProposalCreatedCount", { count: 2 })).toBe("2 proposals created");
    expect(t("AiJudgePanel.toolProposalUpdatedCount", { count: 1 })).toBe("1 change proposal sent");
    expect(t("AiJudgePanel.toolProposalUpdatedCount", { count: 2 })).toBe("2 change proposals sent");
  });
});

describe("呼叫端只傳非 count 變數時的英文數量", () => {
  test("容量與待建機器用標籤句型，不受數量影響", () => {
    const t = i18n.getFixedT("en", "teaching");
    expect(t("ClassWorkspacePage.capacityDetailDesc", { machines: 1, cpu: 1, memory: 1, disk: 1, ips: 1 }))
      .toBe("Machines: 1 · CPU: 1 · RAM: 1 GB · Disk: 1 GB · IPs: 1. Settings will be locked after submission.");
    expect(t("ClassWorkspacePage.noCapacityDesc", { students: 1, nodes: 1 }))
      .toBe("Students: 1 · Machines per student: 1. Settings will be locked and await review after submission.");
    expect(t("ClassWorkspacePage.machineSummaryPlanned", { total: 1 })).toBe("Machines to provision: 1");
    expect(t("ClassSetupPage.capacitySummary", { machines: 1, ips: 1 }))
      .toBe("For the whole class — Machines: 1 · IPs: 1.");
  });

  test("關機與到期警告的英文數量用 count 選單複數形，數量為 1 不會出現 1 hours 或 1 minutes", () => {
    expect(enCommon["SessionWarningDialog.expiryHours_one"]).toBe("{{count}} hour");
    expect(enCommon["SessionWarningDialog.expiryHours"]).toBe("{{count}} hours");
    expect(enCommon["SessionWarningDialog.autoStopMinutes_one"]).toBe("{{count}} minute");
    expect(enCommon["SessionWarningDialog.autoStopMinutes"]).toBe("{{count}} minutes");
    expect(enCommon["SessionWarningDialog.extended_one"]).toBe("Extended by {{count}} hour");
    expect(enCommon["SessionWarningDialog.extended"]).toBe("Extended by {{count}} hours");
    const t = i18n.getFixedT("en", "common");
    expect(t("SessionWarningDialog.expiryHours", { count: 1 })).toBe("1 hour");
    expect(t("SessionWarningDialog.expiryHours", { count: 2 })).toBe("2 hours");
    expect(t("SessionWarningDialog.expiryHours", { count: "?" })).toBe("? hours");
    expect(t("SessionWarningDialog.autoStopMinutes", { count: 1 })).toBe("1 minute");
    expect(t("SessionWarningDialog.autoStopMinutes", { count: 2 })).toBe("2 minutes");
    expect(t("SessionWarningDialog.autoStopMinutes", { count: "?" })).toBe("? minutes");
    expect(t("SessionWarningDialog.extended", { count: 1 })).toBe("Extended by 1 hour");
    expect(t("SessionWarningDialog.extended", { count: 2 })).toBe("Extended by 2 hours");
    expect(t("SessionWarningDialog.extended", { count: 1.5 })).toBe("Extended by 1.5 hours");
  });
});

describe("呼叫端只傳 students、weeks、added 等非 count 變數時的英文數量", () => {
  test("班級只有一位學生、一個課次時，副標用標籤句型，不出現 1 students 或 1 sessions", () => {
    const t = i18n.getFixedT("en", "teaching");
    expect(t("ClassWorkspacePage.subtitleTemplate", { students: 1, weeks: 1, schedule: "Every Tue 13:10–16:00" }))
      .toBe("Students: 1 · Sessions: 1 · Every Tue 13:10–16:00");
    expect(t("ClassWorkspacePage.subtitleTemplate", { students: 2, weeks: 4, schedule: "Every Tue 13:10–16:00" }))
      .toBe("Students: 2 · Sessions: 4 · Every Tue 13:10–16:00");
  });

  test("只加入一位學生時，加入訊息用標籤句型，不出現 1 students", () => {
    const t = i18n.getFixedT("en", "teaching");
    expect(t("ClassSetupPage.addedStudentsMsg", { added: 1, problems: "1 account not found" }))
      .toBe("Students added: 1; 1 account not found. Fix or remove these accounts in the box before continuing");
    expect(t("ClassSetupPage.addedStudentsMsg", { added: 3, problems: "2 accounts not found" }))
      .toBe("Students added: 3; 2 accounts not found. Fix or remove these accounts in the box before continuing");
  });
});

describe("日文的週別分頁名稱與提示一致", () => {
  test("publishWeeksHint 引用的是實際分頁名稱「毎週のコンテンツ」", () => {
    expect(ja["ClassSetupPage.publishWeeksHint"]).toContain("「毎週のコンテンツ」");
    expect(ja["ClassSetupPage.publishWeeksHint"]).not.toContain("週別コンテンツ");
    expect(ja["ClassSetupPage.publishWeeksHint"]).toContain(`「${ja["ClassWorkspacePage.tabWeeklyLabel"]}」`);
  });
});

describe("日文的受講環境用語", () => {
  test("編輯器步驟列與建班提示都用「受講環境」，不殘留中文用語或「授業環境」", () => {
    expect(ja["CourseTemplateEditorPage.stepperAriaLabel"]).toBe("受講環境の設定手順");
    expect(ja["CourseTemplateEditorPage.stepperAriaLabel"]).not.toContain("教学環境");
    expect(ja["ClassSetupPage.draftEstimatePending"]).toContain("受講環境");
    expect(ja["ClassSetupPage.draftEstimatePending"]).not.toContain("授業環境");
    expect(ja["ClassWorkspacePage.appliedEnvTitle"]).toBe("受講環境");
  });
});

describe("日文的擋下原因不假設助理欄在右側", () => {
  test("blockerDetails 與 blockerNoItems 只說 AI チェック，不提位置", () => {
    expect(ja["AiJudgePanel.blockerDetails"]).toContain("AI チェックで補足してから");
    expect(ja["AiJudgePanel.blockerDetails"]).not.toContain("右側");
    expect(ja["AiJudgePanel.blockerNoItems"]).toContain("先に AI チェックで");
    expect(ja["AiJudgePanel.blockerNoItems"]).not.toContain("右側");
  });
});

describe("日文的詢問 AI 檢查按鈕用助理欄的名稱", () => {
  test("askAssistantBtn 叫「AI チェックに相談」，與助理欄標題一致", () => {
    expect(ja["AiJudgePanel.askAssistantBtn"]).toBe("AI チェックに相談");
    expect(ja["AiJudgePanel.askAssistantBtn"]).toContain(ja["AiJudgePanel.assistantTitle"]);
    expect(ja["AiJudgePanel.askAssistantBtn"]).not.toContain("チェックリストアシスタント");
  });
});

describe("學生名單可以先加入尚未註冊的學生", () => {
  test("needAtLeastOneStudent 不要求已存在的帳號", () => {
    expect(zhTW["ClassSetupPage.needAtLeastOneStudent"]).not.toContain("已存在");
    expect(en["ClassSetupPage.needAtLeastOneStudent"]).not.toContain("existing");
    expect(ja["ClassSetupPage.needAtLeastOneStudent"]).not.toContain("既存");
  });
});

describe("已發布環境的儲存按鈕在說明下方", () => {
  test("basicsEditableHint 指向下方的儲存按鈕並寫出按鈕名稱", () => {
    expect(zhTW["CourseTemplateEditorPage.basicsEditableHint"]).toContain("下方");
    expect(zhTW["CourseTemplateEditorPage.basicsEditableHint"]).toContain(zhTW["CourseTemplateEditorPage.saveBasicsBtn"]);
    expect(zhTW["CourseTemplateEditorPage.basicsEditableHint"]).not.toContain("上方");
    expect(en["CourseTemplateEditorPage.basicsEditableHint"]).toContain("below");
    expect(en["CourseTemplateEditorPage.basicsEditableHint"]).toContain(en["CourseTemplateEditorPage.saveBasicsBtn"]);
    expect(en["CourseTemplateEditorPage.basicsEditableHint"]).not.toContain("above");
    expect(ja["CourseTemplateEditorPage.basicsEditableHint"]).toContain("下");
    expect(ja["CourseTemplateEditorPage.basicsEditableHint"]).toContain(ja["CourseTemplateEditorPage.saveBasicsBtn"]);
    expect(ja["CourseTemplateEditorPage.basicsEditableHint"]).not.toContain("上");
  });
});

describe("沒有已發布環境時指向實際的頁面名稱", () => {
  test("noPublishedEnvNote 引用側欄與頁面標題的名稱", () => {
    expect(zhTW["ClassWorkspacePage.noPublishedEnvNote"]).toContain(`「${zhTW["CourseTemplateManagementPage.pageTitle"]}」`);
    expect(zhTW["ClassWorkspacePage.noPublishedEnvNote"]).not.toContain("「課程環境」");
    expect(en["ClassWorkspacePage.noPublishedEnvNote"]).toContain(`"${en["CourseTemplateManagementPage.pageTitle"]}"`);
    expect(en["ClassWorkspacePage.noPublishedEnvNote"]).not.toContain('"Course Environments"');
    expect(ja["ClassWorkspacePage.noPublishedEnvNote"]).toContain(`「${ja["CourseTemplateManagementPage.pageTitle"]}」`);
    expect(ja["ClassWorkspacePage.noPublishedEnvNote"]).not.toContain("「コース環境」");
  });
});

describe("製作腳本的擋下說明引用實際徽章文字", () => {
  test("blockerDetails 引用 detectableAuto 的標籤", () => {
    expect(zhTW["AiJudgePanel.blockerDetails"]).toContain(zhTW["AiJudgePanel.detectableAuto"]);
    expect(zhTW["AiJudgePanel.blockerDetails"]).not.toContain("「可以」");
    expect(en["AiJudgePanel.blockerDetails"]).toContain(en["AiJudgePanel.detectableAuto"]);
    expect(en["AiJudgePanel.blockerDetails"]).not.toContain("Supported");
    expect(ja["AiJudgePanel.blockerDetails"]).toContain(ja["AiJudgePanel.detectableAuto"]);
    expect(ja["AiJudgePanel.blockerDetails"]).not.toContain("「対応」");
  });
});

describe("沒有程式引用的 teaching key 已刪除", () => {
  const removedKeys = [
    "AiJudgePanel.aboutToUseLabel",
    "AiJudgePanel.addCheckTitle",
    "AiJudgePanel.addItemBtn",
    "AiJudgePanel.addSourceAria",
    "AiJudgePanel.addSourceBtn",
    "AiJudgePanel.addSourceDesc",
    "AiJudgePanel.addSourceTitle",
    "AiJudgePanel.aiAnalysisFailedLabel",
    "AiJudgePanel.aiAnalyzingLabel",
    "AiJudgePanel.aiChatRoomHeader",
    "AiJudgePanel.aiCheckPageTitle",
    "AiJudgePanel.aiDetectJudgeHeader",
    "AiJudgePanel.aiNotDoneText",
    "AiJudgePanel.aiProposalTitle",
    "AiJudgePanel.aiReviewLabel",
    "AiJudgePanel.aiSuggestDefaultDesc",
    "AiJudgePanel.aiSummaryLabel",
    "AiJudgePanel.alreadyExistsLabel",
    "AiJudgePanel.analysisCompleteToast",
    "AiJudgePanel.analysisDoneCreateFailed",
    "AiJudgePanel.analyzedLabel",
    "AiJudgePanel.analyzingLabel",
    "AiJudgePanel.applySelectedBtn",
    "AiJudgePanel.applySourceFailed",
    "AiJudgePanel.attachFileBtn",
    "AiJudgePanel.buildAllPassed",
    "AiJudgePanel.buildSaving",
    "AiJudgePanel.judgeSystem",
    "AiJudgePanel.saveReviewBtn",
    "AiJudgePanel.replySaveBtn",
    "AiJudgePanel.replySaved",
    "AiJudgePanel.replySaveFailed",
    "AiJudgePanel.refineIncomplete",
    "AiJudgePanel.refineNoChanges",
    "ClassSetupPage.templatePauseDesc",
    "ClassSetupPage.capacityNeedsStudents",
    "ClassSetupPage.capacityNeedsEnvironment",
    "CourseTemplateManagementPage.notInStudentList",
    "CourseTemplateEditorPage.sourceCustomShort",
    "CourseTemplateEditorPage.sourceTemplateShort",
    "CourseTemplateEditorPage.closeAriaLabel",
    "CourseTemplateEditorPage.cancelBtn",
    "CourseTemplateEditorPage.confirmBtn",
    "CourseTemplateEditorPage.draftSavedMsg",
    "CourseTemplateEditorPage.savingEllipsis",
    "CourseTemplateEditorPage.saveDraftBtn",
    "CourseTemplateEditorPage.saveFailed",
    "ClassWorkspacePage.envFactNoPublic",
    "ClassWorkspacePage.envFactPublic",
    "ClassWorkspacePage.envFactPublicCount",
    "ClassWorkspacePage.classroomHint",
    "ClassWorkspacePage.onlineCountLabel",
    "ClassWorkspacePage.runningCountLabel",
    "ClassWorkspacePage.noStudentMachinesTitle",
    "ClassWorkspacePage.filesUploadFailed",
    "ClassWorkspacePage.filesUploadPartialFail",
    "ClassWorkspacePage.sourceCustomSpecLabel",
    "ClassWorkspacePage.typeContainerLxc",
    "ClassWorkspacePage.typeVm",
    "ClassWorkspacePage.loadMonitorFailed",
    "ClassWorkspacePage.loadingStudentsText",
    "ClassWorkspacePage.onlineLabel",
    "ClassWorkspacePage.offlineLabel",
    "ClassWorkspacePage.runningStatusLabel",
    "ClassWorkspacePage.notBootedLabel",
    "ClassWorkspacePage.noClassMachinesLabel",
    "ClassWorkspacePage.selectLabel",
  ];

  test("三個語系都不再有這些 key", () => {
    for (const key of removedKeys) {
      expect(zhTW[key]).toBeUndefined();
      expect(en[key]).toBeUndefined();
      expect(ja[key]).toBeUndefined();
    }
  });

  test("英文的單數變體也一併刪除", () => {
    expect(en["AiJudgePanel.analysisCompleteToast_one"]).toBeUndefined();
    expect(en["ClassWorkspacePage.envFactPublicCount_one"]).toBeUndefined();
  });
});

describe("跨機器連線檢查的步驟方向", () => {
  test("peer_ping 是從執行機器測到另一台，不是從其他機器測進來", () => {
    expect(zhTW["AiJudgePanel.stepPeerPing"]).toBe("測試到另一台機器的連線");
    expect(zhTW["AiJudgePanel.stepPeerPing"]).not.toContain("從其他機器");
    expect(en["AiJudgePanel.stepPeerPing"]).toBe("Test the connection to another machine");
    expect(en["AiJudgePanel.stepPeerPing"]).not.toContain("from another");
    expect(ja["AiJudgePanel.stepPeerPing"]).toBe("別のマシンへの接続をテスト");
    expect(ja["AiJudgePanel.stepPeerPing"]).not.toContain("別のマシンから");
  });

  test("targetPeer 指的是被觀察的一方", () => {
    expect(zhTW["AiJudgePanel.targetPeer"]).toBe("被觀察節點");
    expect(en["AiJudgePanel.targetPeer"]).toBe("Observed node");
    expect(en["AiJudgePanel.targetPeer"]).not.toBe("Observer node");
    expect(ja["AiJudgePanel.targetPeer"]).toBe("観測対象ノード");
    expect(ja["AiJudgePanel.targetPeer"]).not.toBe("観測ノード");
  });
});

describe("放棄未儲存核查的訊息包含學生回覆", () => {
  test("count 是核查與回覆的合計，訊息不能只說機器台數", () => {
    expect(zhTW["AiJudgePanel.discardReviewsMessage"]).toContain("回覆");
    expect(zhTW["AiJudgePanel.discardReviewsMessage"]).not.toContain("台機器的核查");
    expect(en["AiJudgePanel.discardReviewsMessage"]).toContain("replies");
    expect(en["AiJudgePanel.discardReviewsMessage_one"]).toContain("reply");
    expect(ja["AiJudgePanel.discardReviewsMessage"]).toContain("返信");
    expect(ja["AiJudgePanel.discardReviewsMessage"]).not.toContain("台分");
  });

  test("英文的單複數都寫出核查與回覆會消失", () => {
    const t = i18n.getFixedT("en", "teaching");
    expect(t("AiJudgePanel.discardReviewsMessage", { count: 1 })).toBe(
      "There is 1 unsaved review or reply. Loading the new results discards it.",
    );
    expect(t("AiJudgePanel.discardReviewsMessage", { count: 3 })).toBe(
      "There are 3 unsaved reviews or replies. Loading the new results discards them.",
    );
  });
});

describe("放棄視窗與等待提示也提及未存的回覆", () => {
  test("標題、按鈕與等待提示都同時寫核查與回覆", () => {
    for (const key of [
      "AiJudgePanel.discardReviewsTitle",
      "AiJudgePanel.discardReviewsBtn",
      "AiJudgePanel.newResultsWaiting",
    ]) {
      expect(zhTW[key]).toContain("核查");
      expect(zhTW[key]).toContain("回覆");
      expect(en[key]).toContain("review");
      expect(en[key]).toContain("repl");
      expect(ja[key]).toContain("確認");
      expect(ja[key]).toContain("返信");
    }
  });

  test("等待提示說明儲存核查或回覆後自動載入", () => {
    expect(zhTW["AiJudgePanel.newResultsWaiting"]).toContain("儲存");
    expect(zhTW["AiJudgePanel.newResultsWaiting"]).toContain("自動載入");
    expect(en["AiJudgePanel.newResultsWaiting"]).toContain("save");
    expect(en["AiJudgePanel.newResultsWaiting"]).toContain("automatically");
    expect(ja["AiJudgePanel.newResultsWaiting"]).toContain("保存");
    expect(ja["AiJudgePanel.newResultsWaiting"]).toContain("自動");
  });
});

describe("沒有週次時指向排課的實際入口", () => {
  test("noWeeksDesc 指向「編輯班級與課表」，不是不能排課的每週內容", () => {
    expect(zhTW["AiJudgePanel.noWeeksDesc"]).toContain(zhTW["ClassWorkspacePage.editScheduleBtn"]);
    expect(zhTW["AiJudgePanel.noWeeksDesc"]).not.toContain("每週內容");
    expect(en["AiJudgePanel.noWeeksDesc"]).toContain(en["ClassWorkspacePage.editScheduleBtn"]);
    expect(en["AiJudgePanel.noWeeksDesc"]).not.toContain("Weekly content");
    expect(ja["AiJudgePanel.noWeeksDesc"]).toContain(ja["ClassWorkspacePage.editScheduleBtn"]);
    expect(ja["AiJudgePanel.noWeeksDesc"]).not.toContain("毎週のコンテンツ");
  });
});

describe("一次執行的說明與關機狀態一致", () => {
  test("runAllDesc 寫沒開機會標成關機錯誤，而不是未執行", () => {
    expect(zhTW["AiJudgePanel.runAllDesc"]).toContain(zhTW["AiJudgePanel.statusPoweredOff"]);
    expect(zhTW["AiJudgePanel.runAllDesc"]).not.toContain("未執行");
    expect(en["AiJudgePanel.runAllDesc"]).toContain(en["AiJudgePanel.statusPoweredOff"]);
    expect(en["AiJudgePanel.runAllDesc"]).not.toContain("not run");
    expect(ja["AiJudgePanel.runAllDesc"]).toContain(ja["AiJudgePanel.statusPoweredOff"]);
    expect(ja["AiJudgePanel.runAllDesc"]).not.toContain("未実行");
  });

  test("UserGuide.aiJudge.review.text 也寫沒開機會標成關機錯誤，而不是未執行", () => {
    expect(zhTWCommon["UserGuide.aiJudge.review.text"]).toContain(zhTW["AiJudgePanel.statusPoweredOff"]);
    expect(zhTWCommon["UserGuide.aiJudge.review.text"]).not.toContain("未執行");
    expect(enCommon["UserGuide.aiJudge.review.text"]).toContain(en["AiJudgePanel.statusPoweredOff"]);
    expect(enCommon["UserGuide.aiJudge.review.text"]).not.toContain("not run");
    expect(jaCommon["UserGuide.aiJudge.review.text"]).toContain(ja["AiJudgePanel.statusPoweredOff"]);
    expect(jaCommon["UserGuide.aiJudge.review.text"]).not.toContain("未実行");
  });

  test("助手的 run-all 視窗與手冊也寫沒開機會標成關機錯誤，而不是未執行", () => {
    const root = fileURLToPath(new URL("../../..", import.meta.url));
    const screen = readFileSync(
      path.join(root, "backend", "config", "assistant", "screens", "ai-judge.yaml"),
      "utf8",
    );
    expect(screen).toContain("沒開機的機器會跳過，並標成「錯誤：關機」，開機後可以再檢查一次。");
    expect(screen).not.toContain("沒開機的學生會列為未執行");

    const zhManual = readFileSync(path.join(root, "website", "zh-TW", "manual", "ai-judge.md"), "utf8");
    expect(zhManual).toContain("沒開機的機器會跳過並標成**錯誤：關機**。");
    expect(zhManual).not.toContain("沒開機的學生會列為未執行");

    const enManual = readFileSync(path.join(root, "website", "manual", "ai-judge.md"), "utf8");
    expect(enManual).toContain("a powered-off machine is skipped and marked **Error: powered off**.");
    expect(enManual).not.toContain("students whose machines are off are marked as not run");
  });
});
