/**
 * derivePrimaryShades.test.js
 * 驗證主色衍生色階：
 *   - 一般色：light 比主色亮、dark 比主色暗，色相不變
 *   - 極亮 / 極暗輸入：lightness 被 clamp 在可視範圍，且 light 恆亮於 dark
 *   - 色碼正規化與不合法輸入
 */

import { describe, expect, test } from "vitest";
import {
  contrastRatio,
  deriveBackgroundPalettes,
  deriveDeepPalette,
  derivePrimaryShades,
  derivePrimaryTheme,
  hexToHsl,
} from "./derivePrimaryShades";

const HEX6_RE = /^#[0-9a-f]{6}$/;

function lightnessOf(hex) {
  return hexToHsl(hex).l;
}

describe("derivePrimaryShades — 一般色", () => {
  test("預設主色 #5471bf：light 較亮、dark 較暗", () => {
    const { primary, light, dark } = derivePrimaryShades("#5471bf");
    expect(primary).toBe("#5471bf");
    expect(lightnessOf(light)).toBeGreaterThan(lightnessOf(primary));
    expect(lightnessOf(dark)).toBeLessThan(lightnessOf(primary));
  });

  test("色相維持不變", () => {
    const { primary, light, dark } = derivePrimaryShades("#e91e63");
    const baseHue = hexToHsl(primary).h;
    expect(hexToHsl(light).h).toBeCloseTo(baseHue, 0);
    expect(hexToHsl(dark).h).toBeCloseTo(baseHue, 0);
  });
});

describe("derivePrimaryTheme — 介面用色（hover / 邊框 / 底色）", () => {
  test("主色上的文字依亮度自動選色：極亮主色配深字、一般主色配白字", () => {
    const bright = derivePrimaryTheme("#ffffff");
    expect(lightnessOf(bright.light.textOnPrimary)).toBeLessThan(25);
    expect(bright.light.textOnPrimary).toBe(bright.dark.textOnPrimary);

    const normal = derivePrimaryTheme("#5471bf");
    expect(normal.light.textOnPrimary).toBe("#ffffff");
  });

  test("flowBg 為帶透明度的 color-mix 值", () => {
    const { light, dark } = derivePrimaryTheme("#5471bf");
    expect(light.flowBg).toMatch(/^color-mix\(in srgb, #[0-9a-f]{6} \d+%, transparent\)$/);
    expect(dark.flowBg).toMatch(/^color-mix\(in srgb, #[0-9a-f]{6} \d+%, transparent\)$/);
  });
});

describe("deriveBackgroundPalettes — 柔和雙色 / 對角三色", () => {
  test("淺色套組為粉彩（高亮度）、深色套組壓暗", () => {
    const { duo, tri } = deriveBackgroundPalettes("#5471bf");
    for (const c of [...duo.light, ...tri.light]) {
      expect(lightnessOf(c)).toBeGreaterThanOrEqual(88);
    }
    for (const c of [...duo.dark, ...tri.dark]) {
      expect(lightnessOf(c)).toBeLessThanOrEqual(18);
    }
  });

  test("雙色 2 色、三色 3 色，且互不相同", () => {
    const { duo, tri } = deriveBackgroundPalettes("#e91e63");
    expect(new Set(duo.light).size).toBe(2);
    expect(new Set(tri.light).size).toBe(3);
  });

  test("極亮 / 極暗基準色仍產生有效色碼", () => {
    for (const base of ["#ffffff", "#000000"]) {
      const { duo, tri } = deriveBackgroundPalettes(base);
      for (const c of [...duo.light, ...duo.dark, ...tri.light, ...tri.dark]) {
        expect(c).toMatch(HEX6_RE);
      }
    }
  });
});

describe("色碼正規化", () => {
  test("縮寫 #abc 等同 #aabbcc", () => {
    expect(derivePrimaryShades("#abc")).toEqual(derivePrimaryShades("#aabbcc"));
  });

  test("不合法輸入丟出 TypeError", () => {
    for (const bad of ["blue", "#12", "5471bf", "", null, undefined, 0x5471bf]) {
      expect(() => derivePrimaryShades(bad)).toThrow(TypeError);
    }
  });
});

describe("deriveDeepPalette（快速練習資料夾、機器卡終端）", () => {
  // 預設藍、偏亮的綠／黃／橘、灰調、極暗極亮都要過
  const samples = ["#5471bf", "#268264", "#ae6032", "#c84376", "#4b5563", "#e6c229", "#111111", "#f0f0f0"];

  test.each(samples.flatMap((hex) => ["light", "dark"].map((mode) => [hex, mode])))(
    "%s（%s）文字對底色都達標、資料夾前蓋比後片亮",
    (hex, mode) => {
      const d = deriveDeepPalette(hex, mode);
      expect(contrastRatio("#ffffff", d.folderFrontLight)).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(d.folderInk, d.folderPaper)).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(d.terminalText, d.terminalBg)).toBeGreaterThanOrEqual(7);
      expect(contrastRatio(d.terminalKey, d.terminalBg)).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(d.terminalDim, d.terminalBg)).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(d.terminalTextOff, d.terminalBgOff)).toBeGreaterThanOrEqual(4.5);
      // 前蓋比後片亮，層次才不會顛倒（照 HSL 亮度算時，綠、橘會讓後片比前蓋亮）
      expect(contrastRatio(d.folderFrontLight, "#000000")).toBeGreaterThan(contrastRatio(d.folderBackTop, "#000000"));
    }
  );

  test("陰影只在淺色模式帶色調，深色模式沿用黑色陰影", () => {
    expect(deriveDeepPalette("#ae6032", "light").folderShadow).toContain("color-mix");
    expect(deriveDeepPalette("#ae6032", "dark").folderShadow).toBeUndefined();
  });

  test("主題配色帶著這組色票，明暗各一套", () => {
    const theme = derivePrimaryTheme("#ae6032");
    expect(theme.light.deep.folderBackTop).not.toBe(theme.dark.deep.folderBackTop);
    expect(theme.light.deep.terminalBg).toBe(theme.dark.deep.terminalBg);
  });
});

describe("primaryOnSurface（卡片上的主色文字／邊框）", () => {
  test.each(["#5471bf", "#ae6032", "#268264", "#e6c229", "#4b5563", "#f0f0f0", "#111111"])(
    "%s 淺色對白底、深色對深色卡片底都達 4.5:1",
    (hex) => {
      const theme = derivePrimaryTheme(hex);
      expect(contrastRatio(theme.light.primaryOnSurface, "#ffffff")).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(theme.dark.primaryOnSurface, "#161b26")).toBeGreaterThanOrEqual(4.5);
    }
  );
});

describe("高亮度色相的主色文字對比", () => {
  // 黃、橘即使 HSL 亮度不高，看起來仍很亮；只看亮度會選白字或保留亮文字
  test.each(["#ffff00", "#ffc107", "#ff9800"])(
    "%s：主色上的文字與淺色模式文字對白底都達 4.5:1",
    (hex) => {
      const theme = derivePrimaryTheme(hex);
      expect(contrastRatio(theme.light.textOnPrimary, hex)).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(theme.dark.textOnPrimary, hex)).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(theme.light.text, "#ffffff")).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(theme.light.textPrimary, "#ffffff")).toBeGreaterThanOrEqual(4.5);
      expect(contrastRatio(theme.light.textSecondary, "#ffffff")).toBeGreaterThanOrEqual(4.5);
    }
  );
});
