// @vitest-environment happy-dom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ThemeProvider } from "../../../contexts/ThemeContext";
import AppearanceSettings from "./AppearanceSettings";

/* t 必須是穩定參考，標籤直接用翻譯 key 辨識 */
const translation = { t: (key) => key, i18n: { language: "zh-TW" } };
vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => translation }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../utils/image/downscaleImage", () => ({ downscaleImage: vi.fn() }));

let host, root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  window.matchMedia = () => ({ matches: false, media: "", addEventListener() {}, removeEventListener() {} });
  localStorage.clear();
});

afterEach(async () => {
  await act(async () => root?.unmount());
  host?.remove();
  document.body.innerHTML = "";
  document.getElementById("skylab-primary-theme")?.remove();
  localStorage.clear();
});

async function mount({ primaryColor = "#5471bf", backgroundColor = "" } = {}) {
  localStorage.setItem("SkyLab-theme", "light");
  localStorage.setItem("SkyLab-theme-primary", primaryColor);
  localStorage.setItem("SkyLab-theme-style", "glass");
  localStorage.setItem("SkyLab-theme-background", "auto-gradient");
  localStorage.setItem("SkyLab-theme-background-color", backgroundColor);
  localStorage.setItem("SkyLab-theme-background-image", "");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => {
    root.render(
      <ThemeProvider>
        <AppearanceSettings />
      </ThemeProvider>,
    );
  });
}

const buttonByText = (text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));

const storedBackgroundColor = () => localStorage.getItem("SkyLab-theme-background-color");

it("keeps the chosen custom background color when the already-selected custom option is clicked again", async () => {
  await mount({ primaryColor: "#5471bf", backgroundColor: "#c7b2a8" });

  await act(async () => buttonByText("AppearanceTab.bgColorCustom").click());
  await act(async () => buttonByText("AppearanceTab.bgColorCustom").click());

  expect(storedBackgroundColor()).toBe("#c7b2a8");
});

it("seeds the background color from the primary color when switching from follow to custom", async () => {
  await mount({ primaryColor: "#336699", backgroundColor: "" });

  await act(async () => buttonByText("AppearanceTab.bgColorCustom").click());

  expect(storedBackgroundColor()).toBe("#336699");
});

it("clears the custom background color when switching back to follow", async () => {
  await mount({ primaryColor: "#5471bf", backgroundColor: "#c7b2a8" });

  await act(async () => buttonByText("AppearanceTab.bgColorFollow").click());

  expect(storedBackgroundColor()).toBe("");
});
