// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test } from "vitest";
import { ThemeProvider } from "./ThemeContext";
import { THEME_PRESET_FAMILIES } from "../utils/theme/themePresets";
import { contrastRatio } from "../utils/theme/derivePrimaryShades";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const DEFAULT_PRIMARY = "#5471bf";
const nonDefaultPresets = THEME_PRESET_FAMILIES.flatMap((family) => family.presets).filter(
  (preset) => preset.primaryColor.toLowerCase() !== DEFAULT_PRIMARY
);

/** color-mix(in srgb, info P%, transparent) 疊在 surface 上的結果色 */
function mixWithSurface(hex, surface, percent) {
  const channel = (value, i) => parseInt(value.slice(i, i + 2), 16);
  const toHex = (v) => v.toString(16).padStart(2, "0");
  const mix = (fg, bg) => Math.round((fg * percent + bg * (100 - percent)) / 100);
  return `#${toHex(mix(channel(hex, 1), channel(surface, 1)))}${toHex(mix(channel(hex, 3), channel(surface, 3)))}${toHex(mix(channel(hex, 5), channel(surface, 5)))}`;
}

function readInfo(css, dark) {
  const section = dark ? css.split("body.dark")[1] : css.split("body.dark")[0];
  const match = section?.match(/--color-info:\s*(#[0-9a-f]{6})/i);
  expect(match, `找不到 ${dark ? "body.dark" : "body"} 的 --color-info`).toBeTruthy();
  return match[1].toLowerCase();
}

let host;
let root;

async function mountWithPrimary(primaryColor) {
  await act(async () => root?.unmount());
  document.getElementById("skylab-primary-theme")?.remove();
  localStorage.clear();
  if (primaryColor) localStorage.setItem("SkyLab-theme-primary", primaryColor);
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root.render(<ThemeProvider>主題</ThemeProvider>));
}

beforeEach(() => {
  window.matchMedia = () => ({ matches: false, media: "", addEventListener() {}, removeEventListener() {} });
});

afterEach(async () => {
  await act(async () => root?.unmount());
  document.body.innerHTML = "";
  document.getElementById("skylab-primary-theme")?.remove();
  localStorage.clear();
});

test("非預設主色的注入樣式：info 在淺色白卡與深色卡片底上、及徽章混色底上都達 4.5:1", async () => {
  expect(nonDefaultPresets).toHaveLength(18);
  for (const preset of nonDefaultPresets) {
    await mountWithPrimary(preset.primaryColor);
    const tag = document.getElementById("skylab-primary-theme");
    expect(tag, `${preset.id} 應注入主色樣式`).toBeTruthy();
    const lightInfo = readInfo(tag.textContent, false);
    const darkInfo = readInfo(tag.textContent, true);
    // 深色 info 不得是使用者選的原色（原色對深色卡片底多半低於 4.5:1）
    expect(darkInfo).not.toBe(preset.primaryColor.toLowerCase());
    for (const [info, surface] of [[lightInfo, "#ffffff"], [darkInfo, "#161b26"]]) {
      expect(contrastRatio(info, surface), `${preset.id} info ${info} 對 ${surface}`).toBeGreaterThanOrEqual(4.5);
      // 徽章淡底：12% 與最高的 15% 混色疊在卡片上，文字仍要達標
      for (const percent of [12, 15]) {
        expect(
          contrastRatio(info, mixWithSurface(info, surface, percent)),
          `${preset.id} info ${info} 對 ${percent}% 混色底`
        ).toBeGreaterThanOrEqual(4.5);
      }
    }
  }
});

test("預設主色不注入樣式，維持 _themes.scss 原始配色", async () => {
  await mountWithPrimary(DEFAULT_PRIMARY);
  expect(document.getElementById("skylab-primary-theme")).toBeNull();
});
