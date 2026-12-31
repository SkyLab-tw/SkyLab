import { describe, expect, it } from "vitest";
import zhTWResource from "./zh-TW/resource.json";
import enResource from "./en/resource.json";
import jaResource from "./ja/resource.json";
import zhTWServices from "./zh-TW/services.json";
import enServices from "./en/services.json";
import jaServices from "./ja/services.json";

const resources = { "zh-TW": zhTWResource, en: enResource, ja: jaResource };
const services = { "zh-TW": zhTWServices, en: enServices, ja: jaServices };

describe("resource 語系：套用結果不只適用於規格調整", () => {
  it("applyResultApplied 三語都不提規格或スペック", () => {
    expect(zhTWResource["RequestReviewPage.applyResultApplied"]).toBe("已套用");
    expect(enResource["RequestReviewPage.applyResultApplied"]).toBe("Applied");
    expect(jaResource["RequestReviewPage.applyResultApplied"]).toBe("適用しました");
  });
});

describe("resource 語系：編輯範本說明只列實際欄位", () => {
  it("editDescription 三語都不提克隆政策，並列出 GPU 需求與附件", () => {
    expect(zhTWResource["TemplateFormDialog.editDescription"]).not.toContain("克隆政策");
    expect(enResource["TemplateFormDialog.editDescription"]).not.toContain("clone policy");
    expect(jaResource["TemplateFormDialog.editDescription"]).not.toContain("クローンポリシー");

    for (const text of [
      zhTWResource["TemplateFormDialog.editDescription"],
      enResource["TemplateFormDialog.editDescription"],
      jaResource["TemplateFormDialog.editDescription"],
    ]) {
      expect(text).toContain("GPU");
    }
    expect(zhTWResource["TemplateFormDialog.editDescription"]).toContain("附件");
    expect(enResource["TemplateFormDialog.editDescription"]).toContain("attachments");
    expect(jaResource["TemplateFormDialog.editDescription"]).toContain("添付ファイル");
  });
});

describe("resource 與 services 語系：沒有程式引用的 key 已移除", () => {
  it("ResourceMgmtPage.clearSelection 三語都不存在", () => {
    for (const resource of Object.values(resources)) {
      expect("ResourceMgmtPage.clearSelection" in resource).toBe(false);
    }
  });

  it("aiJudge 的預設空白名稱 key 三語都不存在", () => {
    for (const service of Object.values(services)) {
      expect("aiJudge.defaultBlankSessionTitle" in service).toBe(false);
      expect("aiJudge.defaultBlankRubricName" in service).toBe(false);
    }
  });
});
