import { describe, expect, it } from "vitest";
import en from "./en/common.json";
import ja from "./ja/common.json";
import zhTW from "./zh-TW/common.json";
import enAi from "./en/ai.json";
import jaAi from "./ja/ai.json";
import zhTWAI from "./zh-TW/ai.json";

const catalogs = { en, ja, "zh-TW": zhTW };
const aiCatalogs = { en: enAi, ja: jaAi, "zh-TW": zhTWAI };

/* 這些 key 沒有任何正式程式引用，留下只會讓維護者誤以為畫面仍用它們 */
describe("common 語系不再保留沒有程式引用的 key", () => {
  it("omits keys that no component or guide step references", () => {
    const removed = [
      "Error.backToList",
      "SessionWarningDialog.gotIt",
      "SessionWarningDialog.later",
      "UserGuide.myResources.step2.title",
      "UserGuide.myResources.step2.text",
      "UserGuide.myResources.step3.title",
      "UserGuide.myResources.step3.text",
      "UserGuide.firewall.step3.title",
      "UserGuide.firewall.step3.text",
    ];
    for (const [lang, catalog] of Object.entries(catalogs)) {
      for (const key of removed) {
        expect(catalog[key], `${lang} 仍有 ${key}`).toBeUndefined();
      }
    }
  });
});

/* 英文介面回收桶一律寫 Recycle Bin，刪除後的提示不要寫小寫 */
describe("英文 TrashToast 的回收桶名稱大小寫", () => {
  it("moved 與 movedCount 都寫 Recycle Bin", () => {
    for (const key of ["TrashToast.moved", "TrashToast.movedCount_one", "TrashToast.movedCount"]) {
      expect(en[key]).toContain("Recycle Bin");
      expect(en[key]).not.toContain("recycle bin");
    }
  });
});

/* 到期警告要指出擁有者能自己送出的延期申請入口，不要只叫使用者找管理員 */
describe("到期警告的延長說明", () => {
  it("Traditional Chinese points to the lifecycle tab and warns about deletion", () => {
    const text = zhTW["SessionWarningDialog.expirySuffix"];
    expect(text).toContain("「進階設定 › 生命週期」");
    expect(text).toContain("申請延長");
    expect(text).toContain("寬限期滿後機器會被刪除");
    expect(text).not.toContain("請向管理員申請");
  });

  it("English points to Advanced settings › Lifecycle and warns about deletion", () => {
    const text = en["SessionWarningDialog.expirySuffix"];
    expect(text).toContain("Advanced settings › Lifecycle");
    expect(text).toContain("grace period");
    expect(text).toContain("deleted");
    expect(text).not.toContain("contact your administrator");
  });

  it("Japanese points to the lifecycle tab and warns about deletion", () => {
    const text = ja["SessionWarningDialog.expirySuffix"];
    expect(text).toContain("「詳細設定 › ライフサイクル」");
    expect(text).toContain("猶予期間");
    expect(text).toContain("削除");
    expect(text).not.toContain("管理者に申請");
  });
});

/* 關機警告要以機器名稱辨識是哪一台，標題不分 VM／容器；剩餘時間用 count 才能選單複數形 */
describe("關機警告的機器標籤與數量參數", () => {
  it("three languages identify the machine with {{label}} and use a machine-neutral title", () => {
    for (const catalog of [zhTW, en, ja]) {
      expect(catalog["SessionWarningDialog.expiryPrefix"]).toContain("{{label}}");
      expect(catalog["SessionWarningDialog.autoStopPrefix"]).toContain("{{label}}");
      expect(catalog["SessionWarningDialog.autoStopTitle"]).not.toContain("VM");
    }
    expect(zhTW["SessionWarningDialog.autoStopTitle"]).toBe("機器即將自動關機");
    expect(en["SessionWarningDialog.autoStopTitle"]).toBe("Machine will shut down automatically");
    expect(ja["SessionWarningDialog.autoStopTitle"]).toBe("マシンがまもなく自動シャットダウンします");
  });

  it("three languages use {{count}} for the remaining time and extension length", () => {
    expect(zhTW["SessionWarningDialog.extended"]).toContain("{{count}}");
    expect(zhTW["SessionWarningDialog.expiryHours"]).toContain("{{count}}");
    expect(zhTW["SessionWarningDialog.autoStopMinutes"]).toContain("{{count}}");
    expect(ja["SessionWarningDialog.extended"]).toContain("{{count}}");
    expect(ja["SessionWarningDialog.expiryHours"]).toContain("{{count}}");
    expect(ja["SessionWarningDialog.autoStopMinutes"]).toContain("{{count}}");
    expect(en["SessionWarningDialog.extended_one"]).toContain("{{count}}");
    expect(en["SessionWarningDialog.extended"]).toContain("{{count}}");
    expect(en["SessionWarningDialog.expiryHours_one"]).toContain("{{count}}");
    expect(en["SessionWarningDialog.expiryHours"]).toContain("{{count}}");
    expect(en["SessionWarningDialog.autoStopMinutes_one"]).toContain("{{count}}");
    expect(en["SessionWarningDialog.autoStopMinutes"]).toContain("{{count}}");
  });
});

/* 課程頁的檢查進度只是一行通過數字的文字，沒有進度條 */
describe("學生課程導覽的檢查進度說明", () => {
  it("Traditional Chinese describes a passed-check count, not a bar", () => {
    expect(zhTW["UserGuide.studentCourse.step2.title"]).toContain("檢查通過幾項");
    expect(zhTW["UserGuide.studentCourse.step2.text"]).toContain("檢查通過 2 / 5 項");
    expect(zhTW["UserGuide.studentCourse.step2.title"]).not.toContain("進度條");
    expect(zhTW["UserGuide.studentCourse.step2.text"]).not.toContain("進度條");
  });

  it("English describes a passed-check count, not a bar", () => {
    expect(en["UserGuide.studentCourse.step2.title"]).toContain("checks have passed");
    expect(en["UserGuide.studentCourse.step2.text"]).toContain("2 / 5 checks passed");
    expect(en["UserGuide.studentCourse.step2.title"]).not.toContain("bar");
    expect(en["UserGuide.studentCourse.step2.text"]).not.toContain("bar");
  });

  it("Japanese describes a passed-check count, not a bar", () => {
    expect(ja["UserGuide.studentCourse.step2.title"]).toContain("チェック合格数");
    expect(ja["UserGuide.studentCourse.step2.text"]).toContain("チェック合格 2 / 5 項目");
    expect(ja["UserGuide.studentCourse.step2.title"]).not.toContain("バー");
    expect(ja["UserGuide.studentCourse.step2.text"]).not.toContain("バー");
  });
});

/* 每週頁面列出整門課的所有機器，沒有單台「本週指定」 */
describe("每週機器導覽的說明", () => {
  it("Traditional Chinese lists every machine in the course", () => {
    expect(zhTW["UserGuide.studentCourse.step5.title"]).not.toContain("指定機器");
    expect(zhTW["UserGuide.studentCourse.step5.text"]).not.toContain("本週指定機器");
    expect(zhTW["UserGuide.studentCourse.step5.text"]).toContain("這門課的所有機器");
    expect(zhTW["UserGuide.courseWeek.step3.title"]).toContain("所有機器");
    expect(zhTW["UserGuide.courseWeek.step3.title"]).not.toContain("本週指定");
  });

  it("English lists every machine in the course", () => {
    expect(en["UserGuide.studentCourse.step5.text"]).not.toContain("machine selected for that week");
    expect(en["UserGuide.studentCourse.step5.text"]).toContain("all the machines for this course");
    expect(en["UserGuide.courseWeek.step3.title"]).toContain("all the machines");
    expect(en["UserGuide.courseWeek.step3.title"]).not.toContain("selected for the week");
  });

  it("Japanese lists every machine in the course", () => {
    expect(ja["UserGuide.studentCourse.step5.title"]).not.toContain("指定マシン");
    expect(ja["UserGuide.studentCourse.step5.text"]).not.toContain("指定マシン");
    expect(ja["UserGuide.studentCourse.step5.text"]).toContain("すべてのマシン");
    expect(ja["UserGuide.courseWeek.step3.title"]).toContain("すべてのマシン");
    expect(ja["UserGuide.courseWeek.step3.title"]).not.toContain("指定されたマシン");
  });
});

/* 快速練習的啟動頁只有確認與啟動，沒有名稱或密碼欄位 */
describe("首頁快速練習導覽的說明", () => {
  it("Traditional Chinese describes confirming and launching an environment", () => {
    const text = zhTW["UserGuide.studentHome.step2.text"];
    expect(text).toContain("選一個練習環境並確認內容後啟動");
    expect(text).toContain("建立整組機器");
    expect(text).not.toContain("容器名稱");
    expect(text).not.toContain("密碼");
  });

  it("English describes confirming and launching an environment", () => {
    const text = en["UserGuide.studentHome.step2.text"];
    expect(text).toContain("choose a practice environment");
    expect(text).toContain("confirm its contents");
    expect(text).toContain("whole set of machines");
    expect(text).not.toContain("container name");
    expect(text).not.toContain("password");
  });

  it("Japanese describes confirming and launching an environment", () => {
    const text = ja["UserGuide.studentHome.step2.text"];
    expect(text).toContain("練習環境を1つ選び");
    expect(text).toContain("内容を確認してから起動");
    expect(text).toContain("マシン一式");
    expect(text).not.toContain("コンテナ名");
    expect(text).not.toContain("パスワード");
  });
});

/* AI API 頁面有五個分頁，導覽要把 API 聊天與可用模型都說到 */
describe("AI API 導覽的分頁說明", () => {
  it("Traditional Chinese names five tabs using the page labels", () => {
    const ai = zhTWAI;
    expect(zhTW["UserGuide.aiApi.step2.title"]).toContain("五個分頁");
    const text = zhTW["UserGuide.aiApi.step2.text"];
    for (const key of ["AiApiPage.tabKeys", "AiApiPage.tabChat", "AiApiPage.tabRecords", "AiApiPage.tabUsage", "AiApiPage.tabModels"]) {
      expect(text).toContain(ai[key]);
    }
    expect(text).not.toContain("三個分頁");
  });

  it("English names five tabs using the page labels", () => {
    expect(en["UserGuide.aiApi.step2.title"]).toContain("Five tabs");
    const text = en["UserGuide.aiApi.step2.text"];
    for (const key of ["AiApiPage.tabKeys", "AiApiPage.tabChat", "AiApiPage.tabRecords", "AiApiPage.tabUsage", "AiApiPage.tabModels"]) {
      expect(text).toContain(enAi[key]);
    }
    expect(text).not.toContain("Three tabs");
  });

  it("Japanese names five tabs using the page labels", () => {
    expect(ja["UserGuide.aiApi.step2.title"]).toContain("5つのタブ");
    const text = ja["UserGuide.aiApi.step2.text"];
    for (const key of ["AiApiPage.tabKeys", "AiApiPage.tabChat", "AiApiPage.tabRecords", "AiApiPage.tabUsage", "AiApiPage.tabModels"]) {
      expect(text).toContain(jaAi[key]);
    }
    expect(text).not.toContain("3つのタブ");
  });
});
