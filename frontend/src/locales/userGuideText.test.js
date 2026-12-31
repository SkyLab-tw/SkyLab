import { describe, expect, it } from "vitest";
import en from "./en/common.json";
import ja from "./ja/common.json";
import zhTW from "./zh-TW/common.json";
import enNetwork from "./en/network.json";
import jaNetwork from "./ja/network.json";
import zhTWNetwork from "./zh-TW/network.json";
import enPersonal from "./en/personal.json";
import jaPersonal from "./ja/personal.json";
import zhTWPersonal from "./zh-TW/personal.json";
import enAi from "./en/ai.json";
import jaAi from "./ja/ai.json";
import enTeaching from "./en/teaching.json";
import jaTeaching from "./ja/teaching.json";
import zhTWTeaching from "./zh-TW/teaching.json";

/* 導覽文字引用的按鈕名稱要和畫面上實際的標籤一致，否則使用者照著找會找不到 */
describe("firewall guide toolbar names match the buttons", () => {
  it("English names the arrange, mini map and reset layout buttons as shown", () => {
    const text = en["UserGuide.firewall.step4.text"];
    expect(text).toContain(enNetwork["FirewallPage.autoArrange"]);
    expect(text).toContain(enNetwork["FirewallPage.miniMap"]);
    expect(text).toContain(enNetwork["FirewallPage.resetLayout"]);
    expect(text).not.toContain("Auto-arrange");
    expect(text).not.toContain('"Map"');
  });

  it("Japanese names the mini map and reset layout buttons as shown", () => {
    const text = ja["UserGuide.firewall.step4.text"];
    expect(text).toContain(jaNetwork["FirewallPage.miniMap"]);
    expect(text).toContain(jaNetwork["FirewallPage.resetLayout"]);
    expect(text).not.toContain("「マップ」");
  });

  it("Traditional Chinese names the reset layout button for grouped view", () => {
    const text = zhTW["UserGuide.firewall.step4.text"];
    expect(text).toContain(zhTWNetwork["FirewallPage.autoArrange"]);
    expect(text).toContain(zhTWNetwork["FirewallPage.miniMap"]);
    expect(text).toContain(zhTWNetwork["FirewallPage.resetLayout"]);
  });
});

describe("AI API guide key menu describes delete, not disable", () => {
  it("English says the menu holds Delete and explains the key disappears", () => {
    expect(en["UserGuide.aiApi.step10.title"]).toContain("delete");
    const text = en["UserGuide.aiApi.step10.text"];
    expect(text).toContain(enAi["AiApiPage.actionDelete"]);
    expect(text).not.toContain("Disable");
    expect(text).not.toContain("Disabling");
    expect(text).toContain("cannot be restored");
    expect(text).toContain("usage records remain");
  });

  it("Japanese says the menu holds 削除 and explains the key disappears", () => {
    expect(ja["UserGuide.aiApi.step10.title"]).toContain("削除");
    const text = ja["UserGuide.aiApi.step10.text"];
    expect(text).toContain(jaAi["AiApiPage.actionDelete"]);
    expect(text).not.toContain("無効化");
    expect(text).toContain("復元もできません");
    expect(text).toContain("使用記録は保持され");
  });
});

describe("my resources guide names the request button as shown", () => {
  it("English quotes the actual button label", () => {
    const text = en["UserGuide.myResources.request.text"];
    expect(text).toContain(`"${enPersonal["ResourcesPage.requestResource"]}"`);
    expect(text).not.toContain("Resource Request");
  });

  it("Japanese quotes the actual button label", () => {
    const text = ja["UserGuide.myResources.request.text"];
    expect(text).toContain(`「${jaPersonal["ResourcesPage.requestResource"]}」`);
    expect(text).not.toContain("「リソース申請」");
  });

  it("Traditional Chinese quotes the actual button label", () => {
    expect(zhTW["UserGuide.myResources.request.text"])
      .toContain(`「${zhTWPersonal["ResourcesPage.requestResource"]}」`);
  });
});

describe("AI API guide tab and status names match the page", () => {
  it("Japanese names the request history tab, pending and rejected statuses, and usage tab as shown", () => {
    expect(ja["UserGuide.aiApi.step11.title"]).toContain(jaAi["AiApiPage.tabRecords"]);
    expect(ja["UserGuide.aiApi.step11.title"]).not.toContain("申請記録");
    const text = ja["UserGuide.aiApi.step12.text"];
    expect(text).toContain(`「${jaAi["AiApiPage.statusPending"]}」`);
    expect(text).toContain(`「${jaAi["AiApiPage.statusRejected"]}」`);
    expect(text).not.toContain("「審査待ち」");
    expect(text).not.toContain("「却下」");
    expect(ja["UserGuide.aiApi.step13.title"]).toContain(jaAi["AiApiPage.tabUsage"]);
    expect(ja["UserGuide.aiApi.step13.title"]).not.toContain("マイ使用状況");
  });

  it("English names the request history tab as shown", () => {
    expect(en["UserGuide.aiApi.step11.title"]).toContain(enAi["AiApiPage.tabRecords"]);
    expect(en["UserGuide.aiApi.step11.title"]).not.toContain("Request Records");
  });
});

describe("account delete guide counts machines in the recycle bin", () => {
  it("Japanese says machines in the trash bin still block deletion", () => {
    expect(ja["UserGuide.account.delete.text"]).toContain("ごみ箱にあるマシンも含む");
  });

  it("English and Traditional Chinese say the same", () => {
    expect(en["UserGuide.account.delete.text"]).toContain("(including ones in the Recycle Bin)");
    expect(zhTW["UserGuide.account.delete.text"]).toContain("包括資源回收桶裡的");
  });
});

describe("AI API usage guide counts only key calls", () => {
  it("Traditional Chinese says only calls made with your keys are counted", () => {
    expect(zhTW["UserGuide.aiApi.step15.title"]).not.toContain("兩種路由");
    expect(zhTW["UserGuide.aiApi.step15.text"]).toContain("只統計用你的金鑰發出的呼叫");
    expect(zhTW["UserGuide.aiApi.step15.text"]).not.toContain("AI 系統路由");
    expect(zhTW["UserGuide.aiApi.step15.text"]).not.toContain("加總");
  });

  it("English says only calls made with your keys are counted", () => {
    expect(en["UserGuide.aiApi.step15.text"]).toContain("Counts only calls made with your keys");
    expect(en["UserGuide.aiApi.step15.text"]).not.toContain("AI system route");
    expect(en["UserGuide.aiApi.step15.title"]).not.toContain("both routes");
  });

  it("Japanese says only calls made with your keys are counted", () => {
    expect(ja["UserGuide.aiApi.step15.text"]).toContain("自分のキーによる呼び出しのみを集計します");
    expect(ja["UserGuide.aiApi.step15.text"]).not.toContain("AI システムルート");
  });
});

describe("template delete guide describes the Recycle Bin", () => {
  it("Traditional Chinese says the disk is deleted only on permanent deletion", () => {
    const text = zhTW["UserGuide.templates.menu.text"];
    expect(text).toContain("資源回收桶");
    expect(text).toContain("30 天後才連同 PVE 上的範本磁碟永久刪除");
    expect(text).not.toContain("會一併刪掉 PVE");
  });

  it("English says the disk is deleted only on permanent deletion", () => {
    const text = en["UserGuide.templates.menu.text"];
    expect(text).toContain("Recycle Bin");
    expect(text).toContain("30 days");
    expect(text).not.toContain("also deletes the template disk on PVE");
  });

  it("Japanese says the disk is deleted only on permanent deletion", () => {
    const text = ja["UserGuide.templates.menu.text"];
    expect(text).toContain("ごみ箱");
    expect(text).toContain("30 日後");
    expect(text).not.toContain("PVE 上のテンプレートディスクも削除");
  });
});

describe("class setup guide offers adding unregistered emails to the roster", () => {
  it("Traditional Chinese names the add-to-roster action as shown", () => {
    const text = zhTW["UserGuide.classSetup.emails.text"];
    expect(text).toContain("平台開放註冊時");
    expect(text).toContain(`「${zhTWTeaching["UnregisteredInvite.action"]}」`);
  });

  it("English names the add-to-roster action as shown", () => {
    const text = en["UserGuide.classSetup.emails.text"];
    expect(text).toContain("open for registration");
    expect(text).toContain(`"${enTeaching["UnregisteredInvite.action"]}"`);
  });

  it("Japanese names the add-to-roster action as shown", () => {
    const text = ja["UserGuide.classSetup.emails.text"];
    expect(text).toContain("登録を受け付けている");
    expect(text).toContain(`「${jaTeaching["UnregisteredInvite.action"]}」`);
  });
});

describe("weekly task file guide describes the Recycle Bin", () => {
  it("Traditional Chinese says the file can be restored from the Recycle Bin", () => {
    const text = zhTW["UserGuide.classWorkspace.weekly.files.text"];
    expect(text).toContain("資源回收桶");
    expect(text).toContain("30 天內可以還原");
    expect(text).not.toContain("直接刪除");
  });

  it("English says the file can be restored from the Recycle Bin", () => {
    const text = en["UserGuide.classWorkspace.weekly.files.text"];
    expect(text).toContain("Recycle Bin");
    expect(text).toContain("30 days");
    expect(text).not.toContain("deletes that file immediately");
  });

  it("Japanese says the file can be restored from the Recycle Bin", () => {
    const text = ja["UserGuide.classWorkspace.weekly.files.text"];
    expect(text).toContain("ごみ箱");
    expect(text).toContain("30 日以内に復元");
    expect(text).not.toContain("すぐに削除されます");
  });
});

describe("AI judge rubric guide uses the actual auto-check label", () => {
  it("Traditional Chinese quotes the auto-check label as shown", () => {
    const text = zhTW["UserGuide.aiJudge.rubric.text"];
    expect(text).toContain(`「${zhTWTeaching["AiJudgePanel.detectableAuto"]}」`);
    expect(text).not.toContain("「可以」");
  });

  it("English quotes the auto-check label as shown", () => {
    const text = en["UserGuide.aiJudge.rubric.text"];
    expect(text).toContain(`"${enTeaching["AiJudgePanel.detectableAuto"]}"`);
    expect(text).not.toContain('"Supported"');
  });

  it("Japanese quotes the auto-check label as shown", () => {
    const text = ja["UserGuide.aiJudge.rubric.text"];
    expect(text).toContain(`「${jaTeaching["AiJudgePanel.detectableAuto"]}」`);
    expect(text).not.toContain("「対応」");
  });
});

describe("IP management guide releases IPs only on permanent deletion", () => {
  it("Traditional Chinese says the IP is released after permanent deletion", () => {
    const text = zhTW["UserGuide.ipManagement.table.text"];
    expect(text).toContain("從資源回收桶永久刪除後 IP 才會釋放");
    expect(text).not.toContain("機器刪除後 IP 會自動釋放");
  });

  it("English says the IP is released after permanent deletion", () => {
    const text = en["UserGuide.ipManagement.table.text"];
    expect(text).toContain("deleted permanently from the Recycle Bin");
    expect(text).not.toContain("released automatically when machines are deleted");
  });

  it("Japanese says the IP is released after permanent deletion", () => {
    const text = ja["UserGuide.ipManagement.table.text"];
    expect(text).toContain("ごみ箱から完全に削除されたときに解放");
    expect(text).not.toContain("マシンを削除すると IP は自動的に解放されます");
  });
});
