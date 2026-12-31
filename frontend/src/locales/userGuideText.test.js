import { readFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import en from "./en/common.json";
import ja from "./ja/common.json";
import zhTW from "./zh-TW/common.json";
import enResource from "./en/resource.json";
import jaResource from "./ja/resource.json";
import zhTWResource from "./zh-TW/resource.json";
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
import enSystem from "./en/system.json";
import jaSystem from "./ja/system.json";
import zhTWSystem from "./zh-TW/system.json";

/* 導覽文字引用的按鈕名稱要和畫面上實際的標籤一致，否則使用者照著找會找不到 */
describe("firewall guide toolbar names match the buttons", () => {
  it("English names the arrange, mini map and reset layout buttons as shown", () => {
    const text = en["UserGuide.firewall.step4.text"];
    expect(text).toContain(enNetwork["FirewallPage.autoArrange"]);
    expect(text).toContain(enNetwork["FirewallPage.connectionLabels"]);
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

describe("gateway install guide keeps the admin on the page until rules are synced", () => {
  it("Traditional Chinese says to stay, then syncs, and names the manual fallback", () => {
    const text = zhTW["UserGuide.gateway.install.text"];
    expect(text).toContain("請留在這個頁面");
    expect(text).toContain("安裝完成後平台會把網域與 Port 轉發規則重新同步到 Gateway");
    expect(text).toContain("回到「安裝服務」分頁");
    expect(text).toContain(`「${zhTWSystem["GatewayPage.installSyncRules"]}」`);
    expect(text).not.toContain("可以離開此頁");
    expect(text).not.toContain("自動把網域");
  });

  it("English says to stay, then syncs, and names the manual fallback", () => {
    const text = en["UserGuide.gateway.install.text"];
    expect(text).toMatch(/stay on this page/i);
    expect(text).toContain("the platform syncs the domain and port forwarding rules back to the Gateway");
    expect(text).toContain("Install services");
    expect(text).toContain(`"${enSystem["GatewayPage.installSyncRules"]}"`);
    expect(text).not.toContain("you can leave this page");
    expect(text).not.toMatch(/automatically/i);
  });

  it("Japanese says to stay, then syncs, and names the manual fallback", () => {
    const text = ja["UserGuide.gateway.install.text"];
    expect(text).toContain("このページに留まってください");
    expect(text).toContain("プラットフォームがドメインとポート転送のルールを Gateway へ再同期します");
    expect(text).toContain("「サービスのインストール」");
    expect(text).toContain(`「${jaSystem["GatewayPage.installSyncRules"]}」`);
    expect(text).not.toContain("離れても構いません");
    expect(text).not.toContain("自動で Gateway に同期されます");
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

describe("GPU management guide names vGPU and the unknown type, like the page", () => {
  /* 頁面的類型標示有 SR-IOV、Passthrough、vGPU 與類型不明四種，導覽與手冊不能只寫前兩種 */
  it("Traditional Chinese explains vGPU and the unknown type", () => {
    const text = zhTW["UserGuide.gpuMgmt.table.text"];
    expect(text).toContain(zhTWResource["GpuMgmtPage.typeVgpu"]);
    expect(text).toContain(zhTWResource["GpuMgmtPage.typeUnknown"]);
    expect(text).toContain("不走 SR-IOV 的 mdev 卡，一張卡切給多台 VM");
    expect(text).toContain("PVE 的 mdev 查詢失敗、無法判定類型");
  });

  it("English explains vGPU and the unknown type", () => {
    const text = en["UserGuide.gpuMgmt.table.text"];
    expect(text).toContain(enResource["GpuMgmtPage.typeVgpu"]);
    expect(text).toContain(enResource["GpuMgmtPage.typeUnknown"]);
    expect(text).toContain("an mdev card that does not use SR-IOV");
    expect(text).toContain("splitting one card across multiple VMs");
    expect(text).toContain("PVE's mdev lookup fails");
  });

  it("Japanese explains vGPU and the unknown type", () => {
    const text = ja["UserGuide.gpuMgmt.table.text"];
    expect(text).toContain(jaResource["GpuMgmtPage.typeVgpu"]);
    expect(text).toContain(jaResource["GpuMgmtPage.typeUnknown"]);
    expect(text).toContain("SR-IOV を使わない mdev カード");
    expect(text).toContain("1 枚のカードを複数の VM に分割");
    expect(text).toContain("PVE の mdev 照会に失敗");
  });

  it("the English manual names vGPU and Type unknown in the mapping row and the table", () => {
    const root = fileURLToPath(new URL("../../..", import.meta.url));
    const manual = readFileSync(path.join(root, "website", "manual", "gpu-management.md"), "utf8");
    expect(manual).toContain("**vGPU**");
    expect(manual).toContain("**Type unknown**");
    expect(manual).toContain("an mdev card that does not use SR-IOV");
    expect(manual).toContain("splitting one card across multiple VMs");
    expect(manual).toContain("PVE's mdev lookup fails");
    expect(manual).toContain("| SR-IOV / Passthrough / vGPU / Type unknown |");
  });

  it("the Traditional Chinese manual names vGPU and 類型不明 in the mapping row and the table", () => {
    const root = fileURLToPath(new URL("../../..", import.meta.url));
    const manual = readFileSync(
      path.join(root, "website", "zh-TW", "manual", "gpu-management.md"),
      "utf8",
    );
    expect(manual).toContain("**vGPU**");
    expect(manual).toContain("**類型不明**");
    expect(manual).toContain("不走 SR-IOV 的 mdev 卡，一張卡切給多台 VM");
    expect(manual).toContain("PVE 的 mdev 查詢失敗、無法判定類型");
    expect(manual).toContain("| SR-IOV / Passthrough / vGPU / 類型不明 |");
  });
});
