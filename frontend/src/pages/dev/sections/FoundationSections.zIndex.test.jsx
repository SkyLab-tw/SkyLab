// @vitest-environment happy-dom
/**
 * 層級表要與規範一致：Toast 用 sonner 預設值、高於其他所有層級，
 * 排在最後一列；疊層示意也要以 Toast 為最上層。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

vi.mock("../../../contexts/ThemeContext", () => ({
  useTheme: () => ({ theme: "light", style: "glass", primaryColor: null }),
}));

import { ZIndexSection } from "./FoundationSections";

let host;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

test("層級表把 Toast 排在最後，值寫 sonner 預設值", async () => {
  await act(async () => root.render(<ZIndexSection />));

  const rows = [...host.querySelectorAll("tbody tr")].map((tr) => [...tr.querySelectorAll("td")].map((td) => td.textContent));
  const toastIndex = rows.findIndex((row) => row[0].includes("Toast"));
  expect(toastIndex).toBe(rows.length - 1);
  expect(rows[toastIndex][1]).toContain("sonner 預設值");
  expect(rows[toastIndex][1]).not.toBe("400");
  expect(rows[toastIndex][1]).not.toContain("400");
  const aiIndex = rows.findIndex((row) => row[0] === "AI 助手");
  const screenIndex = rows.findIndex((row) => row[0] === "畫面型對話框");
  const guideIndex = rows.findIndex((row) => row[0].includes("導覽 UserGuide"));
  expect(aiIndex).toBeGreaterThanOrEqual(0);
  expect(screenIndex).toBeGreaterThan(aiIndex);
  expect(guideIndex).toBeGreaterThan(screenIndex);
  expect(toastIndex).toBeGreaterThan(guideIndex);
});

test("疊層示意的最上層是 Toast", async () => {
  await act(async () => root.render(<ZIndexSection />));

  const stack = host.querySelector('[aria-hidden="true"]');
  expect(stack).not.toBeNull();
  const layers = [...stack.children].map((el) => el.textContent);
  expect(layers).toHaveLength(7);
  expect(layers.at(-1)).toContain("Toast");
  expect(layers.at(-1)).toContain("sonner 預設值");
  expect(layers.at(-2)).toContain("導覽 UserGuide");
});
