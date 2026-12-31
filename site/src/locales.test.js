import { describe, expect, test } from "vitest";

import zhTW from "./locales/zh-TW.json";
import en from "./locales/en.json";
import ja from "./locales/ja.json";

const LOCALES = {
  "zh-TW": zhTW,
  en,
  ja,
};

describe("workflow 審核權限文案", () => {
  test("三語第二步只寫管理員審核,不寫老師也能審核", () => {
    expect(zhTW.workflow.steps[1]).toBe("管理員審核");
    expect(en.workflow.steps[1]).toBe("Admin reviews");
    expect(ja.workflow.steps[1]).toBe("管理者が審査");
    for (const locale of Object.values(LOCALES)) {
      expect(locale.workflow.steps).toHaveLength(3);
      expect(locale.workflow.steps[1]).not.toContain("教師");
      expect(locale.workflow.steps[1]).not.toContain("Teacher");
      expect(locale.workflow.steps[1]).not.toContain("教員");
    }
  });

  test("desc 說明管理員核准後才自動供應,不暗示審核本身自動進行", () => {
    expect(zhTW.workflow.desc).toContain("管理員核准");
    expect(zhTW.workflow.desc).not.toContain("審核與租借時段");
    expect(en.workflow.desc).toContain("administrator");
    expect(en.workflow.desc).not.toContain("review, capacity");
    expect(ja.workflow.desc).toContain("管理者が審査");
    expect(ja.workflow.desc).toContain("承認後");
    expect(ja.workflow.desc).not.toContain("審査・時間帯");
  });
});
