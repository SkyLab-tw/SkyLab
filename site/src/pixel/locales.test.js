import { describe, expect, test } from "vitest";

import { createPixelI18n } from "./i18n";
import pixelZhTW from "./locales/zh-TW.json";
import pixelEn from "./locales/en.json";
import pixelJa from "./locales/ja.json";

const LOCALES = {
  "zh-TW": pixelZhTW,
  en: pixelEn,
  ja: pixelJa,
};

const STATION_IDS = ["cloud", "placement", "firewall", "review", "class", "check", "browser"];

describe("日文 review.blocked", () => {
  test("把 review.students 的名字代入後不會重複「さん」", () => {
    const i18n = createPixelI18n("ja");
    const students = i18n.t("review.students", { returnObjects: true });
    expect(students.length).toBeGreaterThan(0);
    // 名字清單本身帶敬稱（清單卡片直接顯示），模板不能再加一次
    for (const student of students) {
      expect(student).toContain("さん");
      const rendered = i18n.t("review.blocked", { who: student });
      expect(rendered).not.toContain("さんさん");
      expect(rendered).toContain(student);
    }
    expect(i18n.t("review.blocked")).not.toContain("{{who}}さん");
  });
});

describe("placement.clear", () => {
  test("中文文案是重設負載，不是負載歸零（按鈕是還原起始負載，不是歸零）", () => {
    expect(pixelZhTW.placement.clear).toBe("重設負載");
    expect(pixelZhTW.placement.clear).not.toContain("歸零");
    expect(pixelEn.placement.clear).toBe("Reset load");
    expect(pixelJa.placement.clear).toBe("負荷をリセット");
  });
});

describe("route 命名空間只留程式實際用到的 key", () => {
  test.each(Object.entries(LOCALES))("%s 沒有未用的 route.title／route.desc 與 stations.*.text", (_lang, locale) => {
    const route = locale.route;
    expect("title" in route).toBe(false);
    expect("desc" in route).toBe(false);
    expect(Object.keys(route.stations).sort()).toEqual([...STATION_IDS].sort());
    for (const station of Object.values(route.stations)) {
      expect("text" in station).toBe(false);
      // 程式實際讀取的 title 必須保留
      expect(typeof station.title).toBe("string");
      expect(station.title.length).toBeGreaterThan(0);
    }
  });

  test("三語的 route 仍保留實際用到的 key", () => {
    for (const locale of Object.values(LOCALES)) {
      expect(typeof locale.route.try).toBe("string");
      expect(typeof locale.route.play).toBe("string");
      expect(typeof locale.route.playShort).toBe("string");
      expect(Object.keys(locale.route.stops).sort()).toEqual(["classroom", "home", "office", "serverRoom"]);
      for (const stop of Object.values(locale.route.stops)) {
        expect(typeof stop.place).toBe("string");
        expect(typeof stop.who).toBe("string");
      }
    }
  });
});
