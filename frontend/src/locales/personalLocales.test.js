import { describe, expect, test } from "vitest";
import en from "./en/personal.json";
import ja from "./ja/personal.json";
import zhTW from "./zh-TW/personal.json";

describe("personal 語系的數量與申請原因提示", () => {
  test("英文的機器數與略過字數都有單數形式", () => {
    /* 只有複數形時，count 為 1 會顯示「1 machines」與「1 characters … were skipped」 */
    expect(en["EnvironmentGroupRows.cardMachineCount_one"]).toBe("{{count}} machine");
    expect(en["EnvironmentGroupRows.cardMachineCount"]).toBe("{{count}} machines");
    expect(en["EnvironmentGroupRows.cardMachineCount_one"]).not.toContain("machines");
    expect(en["VncDialog.pasteSkipped_one"]).toBe(
      "{{count}} character (such as Chinese) can’t be typed into the machine and was skipped.",
    );
    expect(en["VncDialog.pasteSkipped"]).toContain("characters");
    expect(en["VncDialog.pasteSkipped"]).toContain("were skipped");
    expect(en["VncDialog.pasteSkipped_one"]).not.toContain("characters");
    expect(en["VncDialog.pasteSkipped_one"]).toContain("was skipped");
    /* 日文與中文不分單複數，仍應有對應的預設字串 */
    expect(ja["EnvironmentGroupRows.cardMachineCount"]).toBeTruthy();
    expect(ja["VncDialog.pasteSkipped"]).toBeTruthy();
    expect(zhTW["EnvironmentGroupRows.cardMachineCount"]).toBeTruthy();
    expect(zhTW["VncDialog.pasteSkipped"]).toBeTruthy();
  });

  test("日文時段結束的說明引用介面上的頁名", () => {
    /* 頁面標題與側欄都是「マイ申請」；說明若寫成不存在的「申請」，使用者找不到入口 */
    expect(ja["RequestsPage.title"]).toBe("マイ申請");
    expect(ja["HomeOverview.windowEndedHint"]).toContain("「マイ申請」から再申請");
    expect(ja["OverviewTab.windowEndedNote"]).toContain("「マイ申請」から再申請");
    expect(ja["HomeOverview.windowEndedHint"]).not.toContain("「申請」から再申請");
    expect(ja["OverviewTab.windowEndedNote"]).not.toContain("「申請」から再申請");
    expect(zhTW["HomeOverview.windowEndedHint"]).toContain("「我的申請」");
    expect(zhTW["OverviewTab.windowEndedNote"]).toContain("「我的申請」");
    expect(en["HomeOverview.windowEndedHint"]).toContain("My requests");
    expect(en["OverviewTab.windowEndedNote"]).toContain("My requests");
  });

  test("第三方授權提示不把桌面端清單說成在本檔", () => {
    /* 桌面端已移到獨立 repo，THIRD_PARTY_NOTICES.md 只放連結；提示要帶使用者去那裡找 */
    for (const catalog of [zhTW, en, ja]) {
      const hint = catalog["AboutTab.thirdPartyHint"];
      expect(hint).toContain("SkyLab Connect");
    }
    expect(zhTW["AboutTab.thirdPartyHint"]).not.toContain("桌面端與");
    expect(en["AboutTab.thirdPartyHint"]).not.toContain("desktop client and");
    expect(ja["AboutTab.thirdPartyHint"]).not.toContain("デスクトップクライアント、");
  });

  test("配額不足的訊息要使用者到資源回收桶永久刪除", () => {
    /* 刪除只會進回收桶，配額要永久刪除才釋放；只說刪除會讓人刪完還是一樣被擋 */
    for (const key of [
      "RequestFormPage.quotaShortCores",
      "RequestFormPage.quotaShortMemory",
      "RequestFormPage.quotaShortDisk",
      "RequestFormPage.quotaShortInstances",
    ]) {
      expect(zhTW[key]).toContain("資源回收桶");
      expect(zhTW[key]).toContain("永久刪除");
      expect(en[key]).toContain("Recycle Bin");
      expect(en[key]).toContain("permanently delete");
      expect(ja[key]).toContain("ごみ箱");
      expect(ja[key]).toContain("完全に削除");
    }
    expect(zhTW["RequestFormPage.quotaShortInstances"]).toContain("資源回收桶裡的機器也算在內");
    expect(en["RequestFormPage.quotaShortInstances"]).toContain("machines in the Recycle Bin count too");
    expect(ja["RequestFormPage.quotaShortInstances"]).toContain("ごみ箱にあるマシンも含みます");
  });

  test("密碼重設不支援的說明三語都寫明不支援重設，不說是範本內建密碼", () => {
    /* 無 cloud-init 碟的機器同樣重設不了，不只範本內建密碼的機器 */
    expect(zhTW["CredentialsCard.passwordResetUnsupported"]).toBe(
      "這台機器不支援由平台重設登入密碼；請向老師或管理員確認密碼，或登入機器後自行變更。",
    );
    expect(en["CredentialsCard.passwordResetUnsupported"]).toBe(
      "This machine does not support resetting its login password from the platform. Ask your instructor or administrator for the password, or change it from inside the machine.",
    );
    expect(ja["CredentialsCard.passwordResetUnsupported"]).toBe(
      "このマシンのログイン用パスワードはプラットフォームから再設定できません。講師または管理者にパスワードを確認するか、マシンにログインして自分で変更してください。",
    );
    for (const catalog of [zhTW, en, ja]) {
      expect(catalog["CredentialsCard.passwordResetUnsupported"]).not.toContain("範本內建");
      expect(catalog["CredentialsCard.passwordResetUnsupported"]).not.toContain("built into");
      expect(catalog["CredentialsCard.passwordResetUnsupported"]).not.toContain("テンプレートに組み込まれた");
    }
  });

  test("英文核心數量在數量為 1 時不會出現複數", () => {
    /* 呼叫端不傳 count，i18next 不會挑單數形；數字後面接「cores」時，1 會變成「1 cores」 */
    expect(en["RequestsPage.specDisplay"]).toBe("Cores: {{cores}} / {{mem}} / {{disk}}");
    expect(en["RequestFormPage.templateRecommendedSpec"]).toBe(
      "Recommended template specs — Cores: {{cores}} · Memory: {{memory}}",
    );
    expect(en["RequestFormPage.quotaCapCores"]).toBe(
      "Based on your remaining quota, you can request up to {{max}} core(s).",
    );
    expect(en["RequestFormPage.quotaShortCores"]).toBe(
      "Only {{left}} CPU core(s) left in your quota, but at least {{min}} required. Delete machines you no longer need and permanently delete them from the Recycle Bin (machines in the Recycle Bin still count toward your quota), or ask an administrator to adjust your quota.",
    );
    expect(en["SpecificationsTab.currentLabel"]).toBe("Current cores: {{value}}");
    expect(en["SpecificationsTab.quotaCapCores"]).toBe(
      "Based on your remaining quota, you can go up to {{max}} core(s).",
    );
    for (const key of [
      "RequestsPage.specDisplay",
      "RequestFormPage.templateRecommendedSpec",
      "RequestFormPage.quotaCapCores",
      "RequestFormPage.quotaShortCores",
      "SpecificationsTab.currentLabel",
      "SpecificationsTab.quotaCapCores",
    ]) {
      /* 數字插值後面不能直接接「cores」，否則 1 會渲染成「1 cores」；寫成「core(s)」或把標籤寫在數字前面沒問題 */
      expect(en[key]).not.toMatch(/\{\{[^}]+\}\}\s+cores\b/);
    }
  });

  test("申請原因的提示三語都寫明至少 10 個字", () => {
    /* 送出時才會擋下未滿 10 字的原因，提示文字本身就要先說清楚下限 */
    expect(en["RequestFormPage.reasonPlaceholder"]).toContain("at least 10 characters");
    expect(ja["RequestFormPage.reasonPlaceholder"]).toContain("10文字以上");
    expect(zhTW["RequestFormPage.reasonPlaceholder"]).toContain("10 個字符");
  });
});
