import { describe, expect, it } from "vitest";
import en from "./en/system.json";
import ja from "./ja/system.json";
import zhTW from "./zh-TW/system.json";
import enCommon from "./en/common.json";
import jaCommon from "./ja/common.json";
import zhTWCommon from "./zh-TW/common.json";

const catalogs = { en, ja, "zh-TW": zhTW };
const commonCatalogs = { en: enCommon, ja: jaCommon, "zh-TW": zhTWCommon };

/* 這些 key 沒有任何程式引用：動態組出的 SettingsPage 與 QuotasTab 實際
   用到的都是 enabled／disabled、欄名與 aiModelLimitMin 等其他 key */
describe("system 語系不再保留沒有程式引用的 key", () => {
  it("omits the unused close and deleting keys in all three languages", () => {
    const removed = [
      "AdminPage.close",
      "DomainPage.close",
      "DomainPage.deleting",
      "QuotasTab.close",
      "SettingsPage.close",
    ];
    for (const [lang, catalog] of Object.entries(catalogs)) {
      for (const key of removed) {
        expect(Object.hasOwn(catalog, key), `${lang} 仍有 ${key}`).toBe(false);
      }
    }
  });

  it("keeps the keys the dynamic lookups actually use", () => {
    const kept = [
      "SettingsPage.enabled",
      "SettingsPage.disabled",
      "QuotasTab.colActions",
      "QuotasTab.aiModelLimitMin",
    ];
    for (const [lang, catalog] of Object.entries(catalogs)) {
      for (const key of kept) {
        expect(Object.hasOwn(catalog, key), `${lang} 缺了 ${key}`).toBe(true);
      }
    }
  });
});

/* 英文介面回收桶一律寫 Recycle Bin，停權提示不要寫小寫 */
describe("英文挖礦停權提示的回收桶名稱大小寫", () => {
  it("toastBanSuccessStillRunning 寫 Recycle Bin", () => {
    const text = en["MiningIncidentsPanel.toastBanSuccessStillRunning"];
    expect(text).toContain("Recycle Bin");
    expect(text).not.toContain("recycle bin");
  });
});

/* 只填學號時是否補網域取決於註冊設定有沒有填學號信箱網域；
   沒設時整份名單會被退回，說明不能保證一定會補 */
describe("群組 CSV 的學號說明寫明補網域的條件", () => {
  it("Traditional Chinese requires a full email when no domain is set", () => {
    const text = zhTW["UserGroups.csvHint"];
    expect(text).toContain("「註冊設定」裡的學號信箱網域");
    expect(text).toContain("未設定學號信箱網域就必須填完整 Email");
    expect(text).not.toContain("只填學號會自動補上學校網域");
  });

  it("English requires a full email when no student email domain is set", () => {
    const text = en["UserGroups.csvHint"];
    expect(text).toContain("student email domain from Registration settings");
    expect(text).toContain("if no student email domain is set, use a full email address");
    expect(text).not.toContain("school domain appended");
  });

  it("Japanese requires a full email when the domain is not set", () => {
    const text = ja["UserGroups.csvHint"];
    expect(text).toContain("「登録設定」の学籍番号のメールドメイン");
    expect(text).toContain("ドメインが未設定の場合は完全なメールアドレスが必要です");
    expect(text).not.toContain("学校のドメインが自動で付きます");
  });
});

/* 班級工作頁的 CSV 說明和群組 CSV 共用同一套名單解析：
   只填學號是否補網域一樣取決於有沒有設定學號信箱網域 */
describe("班級工作頁 CSV 的學號說明寫明補網域的條件", () => {
  it("Traditional Chinese requires a full email when no domain is set", () => {
    const text = zhTWCommon["UserGuide.classWorkspace.students.actions.text"];
    expect(text).toContain("只填學號時會補上管理員設定的學號信箱網域");
    expect(text).toContain("沒設定就必須填完整 Email");
    expect(text).not.toContain("只填學號會自動補上學校網域");
  });

  it("English requires a full email when no student email domain is set", () => {
    const text = enCommon["UserGuide.classWorkspace.students.actions.text"];
    expect(text).toContain("the student email domain set by an administrator");
    expect(text).toContain("if none is set, use full email addresses");
    expect(text).not.toContain("school domain appended");
  });

  it("Japanese requires a full email when the domain is not set", () => {
    const text = jaCommon["UserGuide.classWorkspace.students.actions.text"];
    expect(text).toContain("管理者が設定した学籍番号のメールドメインが付きます");
    expect(text).toContain("未設定の場合は完全なメールアドレスが必要です");
    expect(text).not.toContain("学校のドメインが自動で付きます");
  });
});

/* 編輯自己時 Email 欄停用：提示要說明 Email 不能在這裡改、要去帳號設定改，
   不能只說不能改角色或停用帳號 */
describe("編輯自己時 Email 欄的提示指向帳號設定", () => {
  it("all three languages have a hint pointing to Account Settings", () => {
    expect(zhTW["AdminPage.selfEmailLockedHint"]).toContain("帳號設定");
    expect(en["AdminPage.selfEmailLockedHint"]).toContain("Account Settings");
    expect(ja["AdminPage.selfEmailLockedHint"]).toContain("アカウント設定");
    for (const catalog of Object.values(catalogs)) {
      expect(Object.hasOwn(catalog, "AdminPage.selfEmailLockedHint")).toBe(true);
    }
  });
});

/* 寬限期從到期時的關機起算：還沒寄過關機通知的機器會先通知並關機，
   通知之後才開始算寬限期，不會因為到期日加寬限期已過就直接刪除 */
describe("刪除寬限期從到期關機起算", () => {
  it("Traditional Chinese hint and guide count from the expiry shutdown", () => {
    expect(zhTW["GovernanceTab.expiryGraceDeleteDaysHint"]).toContain("從到期關機起算");
    const text = zhTWCommon["UserGuide.governance.ttl.text"];
    expect(text).toContain("到期時自動關機");
    expect(text).toContain("寬限期從到期關機時起算");
    expect(text).not.toContain("從到期日起算");
  });

  it("English hint and guide count from the expiry shutdown", () => {
    expect(en["GovernanceTab.expiryGraceDeleteDaysHint"]).toContain("expiry shutdown");
    const text = enCommon["UserGuide.governance.ttl.text"];
    expect(text).toContain("shuts down automatically when it expires");
    expect(text).toContain("counts from the expiry shutdown");
  });

  it("Japanese hint and guide count from the expiry shutdown", () => {
    expect(ja["GovernanceTab.expiryGraceDeleteDaysHint"]).toContain("期限切れの停止から起算");
    const text = jaCommon["UserGuide.governance.ttl.text"];
    expect(text).toContain("自動でシャットダウン");
    expect(text).toContain("シャットダウンの時点から数えます");
  });
});

/* 面板說明不保證每筆事件都已存證與暫停：關閉自動暫停時事件停在已偵測，
   受保護的機器也只存證不暫停，是否處理過要看各筆的狀態 */
describe("挖礦事件面板的說明不保證已存證與暫停", () => {
  it("Traditional Chinese only says the incidents await review", () => {
    const text = zhTW["MiningIncidentsPanel.desc"];
    expect(text).toContain("待管理員審核");
    expect(text).not.toContain("已自動存證");
    expect(text).not.toContain("已暫停");
  });

  it("English does not claim automatic documentation or suspension", () => {
    const text = en["MiningIncidentsPanel.desc"].toLowerCase();
    expect(text).toContain("pending administrator review");
    expect(text).not.toContain("auto");
    expect(text).not.toContain("suspended");
  });

  it("Japanese does not claim automatic evidence or suspension", () => {
    const text = ja["MiningIncidentsPanel.desc"];
    expect(text).toContain("管理者の審査待ち");
    expect(text).not.toContain("自動");
    expect(text).not.toContain("一時停止済み");
  });
});

/* 導覽說明也不保證每筆挖礦事件都已存證與暫停：關閉自動暫停時只建立事件，
   課程機、掛顯卡或讀不到顯卡狀態的機器也只存證不暫停 */
describe("挖礦事件導覽說明不保證已存證與暫停", () => {
  it("Traditional Chinese points to each incident's status", () => {
    const text = zhTWCommon["UserGuide.monitoring.mining.text"];
    expect(text).toContain(
      "CPU 長時間滿載的機器會列在這裡等管理員處理；是否已存證與暫停，請看每一筆的狀態與存證快照。",
    );
    expect(text).toContain("已暫停的機器維持暫停");
    expect(text).not.toContain("會被自動拍存證快照並暫停");
    expect(text).not.toContain("、機器維持暫停");
  });

  it("English points to each incident's status and evidence", () => {
    const text = enCommon["UserGuide.monitoring.mining.text"];
    expect(text).toContain(
      "are listed here for an administrator to handle; check each incident's status and evidence snapshot to see whether it has been captured and suspended.",
    );
    expect(text).toContain("keeps an already-suspended machine suspended");
    expect(text).not.toContain("get an evidence snapshot and are suspended automatically");
    expect(text).not.toContain("keeps the machine suspended");
  });

  it("Japanese points to each event's status and evidence", () => {
    const text = jaCommon["UserGuide.monitoring.mining.text"];
    expect(text).toContain(
      "CPU が長時間フル稼働しているマシンはここに表示され、管理者の対応を待ちます。証拠の保存と一時停止が済んでいるかは、各イベントの状態と証拠スナップショットで確認してください。",
    );
    expect(text).toContain("一時停止済みのマシンはそのままです");
    expect(text).not.toContain("自動的に証拠スナップショットが取られて一時停止され");
    expect(text).not.toContain("マシンは一時停止のままです");
  });
});
