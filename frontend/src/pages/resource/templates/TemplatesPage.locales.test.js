import { describe, expect, test } from "vitest";

import ja from "../../../locales/ja/resource.json";

describe("取消更新循環的日文", () => {
  test("用「取り消す」一貫表述，不用缺送假名的「取消して」或按鈕的「キャンセル」", () => {
    expect(ja["TemplatesPage.cancelCycleConfirmTitle"]).toBe(
      "更新サイクルを取り消して一時保存用マシンを削除しますか？",
    );
    expect(ja["TemplatesPage.cancelCycleConfirmMessage"]).toBe(
      "一時保存用マシンとその中の変更は完全に削除され、復元できません。更新サイクルを取り消しますか？",
    );
    expect(ja["TemplatesPage.cancelCycleConfirmButton"]).toBe("取り消して完全に削除");
  });
});
