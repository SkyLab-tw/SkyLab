import { describe, expect, test } from "vitest";
import en from "./en/components.json";
import ja from "./ja/components.json";
import zhTW from "./zh-TW/components.json";

describe("components 語系的接近配額上限提示", () => {
  test("三語都寫明要到資源回收桶永久刪除，回收桶裡的機器仍計入配額", () => {
    /* 刪除只會進回收桶、配額要永久刪除才釋放；只說刪除會讓人刪完還是一樣被擋。
       規格調整同樣受同一份配額限制，不能拿來增加配額，提示不應再建議它 */
    expect(zhTW["QuotaUsageBar.nearLimitHint"]).toContain("資源回收桶");
    expect(zhTW["QuotaUsageBar.nearLimitHint"]).toContain("永久刪除");
    expect(zhTW["QuotaUsageBar.nearLimitHint"]).toContain("回收桶裡的機器仍計入配額");
    expect(zhTW["QuotaUsageBar.nearLimitHint"]).not.toContain("規格調整");

    expect(en["QuotaUsageBar.nearLimitHint"]).toContain("Recycle Bin");
    expect(en["QuotaUsageBar.nearLimitHint"]).toContain("permanently delete");
    expect(en["QuotaUsageBar.nearLimitHint"]).toContain("machines in the Recycle Bin still count toward your quota");
    expect(en["QuotaUsageBar.nearLimitHint"].toLowerCase()).not.toContain("spec change");

    expect(ja["QuotaUsageBar.nearLimitHint"]).toContain("ごみ箱");
    expect(ja["QuotaUsageBar.nearLimitHint"]).toContain("完全に削除");
    expect(ja["QuotaUsageBar.nearLimitHint"]).toContain("ごみ箱にあるマシンもクォータに含まれます");
    expect(ja["QuotaUsageBar.nearLimitHint"]).not.toContain("仕様変更");
  });
});
