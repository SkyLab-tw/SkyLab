// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import MiniTopology from "./MiniTopology";
import { ThemeContext } from "../../../../../contexts/ThemeContext";

vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));

let host;
let root;

describe("MiniTopology", () => {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  /* 用真的 xyflow：屬性改名時它只會默默忽略，畫布配色就變成跟著作業系統、不跟平台的主題 */
  it.each(["light", "dark"])("畫布配色跟著平台的主題：%s", async (theme) => {
    await act(async () => {
      root.render(
        <ThemeContext.Provider value={{ theme }}>
          <MiniTopology topology={{ nodes: [], edges: [] }} vmid={101} />
        </ThemeContext.Provider>,
      );
    });

    const canvas = host.querySelector(".react-flow");
    expect(canvas.classList.contains(theme)).toBe(true);
    expect(canvas.classList.contains(theme === "dark" ? "light" : "dark")).toBe(false);
  });
});
