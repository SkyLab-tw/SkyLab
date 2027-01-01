import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import en from "../../locales/en/common.json";
import ja from "../../locales/ja/common.json";
import zhTW from "../../locales/zh-TW/common.json";

const here = path.dirname(fileURLToPath(import.meta.url));

describe("已移除的空狀態模擬", () => {
  it("三個語系都不再保留模擬畫面的文字", () => {
    for (const catalog of [zhTW, en, ja]) {
      expect(Object.keys(catalog).filter((key) => key.startsWith("UserGuide.emptySimulation."))).toEqual([]);
    }
  });

  it("元件與樣式檔都不再保留模擬畫面", () => {
    const jsx = fs.readFileSync(path.join(here, "UserGuide.jsx"), "utf8");
    const scss = fs.readFileSync(path.join(here, "UserGuide.module.scss"), "utf8");
    expect(jsx).not.toContain("emptySimulation");
    expect(jsx).not.toContain("EmptyGuideSimulation");
    expect(scss).not.toContain("emptySimulation");
  });
});
