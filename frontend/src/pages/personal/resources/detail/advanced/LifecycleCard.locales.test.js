import { describe, expect, test } from "vitest";
import zhTW from "../../../../../locales/zh-TW/personal.json";
import en from "../../../../../locales/en/personal.json";
import ja from "../../../../../locales/ja/personal.json";

const LOCALES = [
  ["zh-TW", zhTW],
  ["en", en],
  ["ja", ja],
];

describe("LifecycleCard 語系", () => {
  test("新的到期日提示以今天起算 366 天為上限，而不是從目前到期日再延一年", () => {
    const expected = {
      "zh-TW": "必須晚於目前的到期日，且最晚只能選今天起 366 天內的日子",
      en: "Must be later than the current expiry date and no later than 366 days from today",
      ja: "現在の有効期限より後で、かつ今日から 366 日以内でなければなりません",
    };
    for (const [lng, messages] of LOCALES) {
      expect(messages["LifecycleCard.newExpiryHint"]).toBe(expected[lng]);
      expect(messages["LifecycleCard.newExpiryHint"]).toContain("366");
    }
  });
});
