// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import DesktopClientPrompt from "./DesktopClientPrompt";
import translations from "../../../locales/zh-TW/personal.json";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => translations[key] ?? key }) }));

const KEY = "skylab:desktop-client-prompt:u1";
let host, root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
});

async function render(props = {}) {
  await act(async () => root.render(
    <DesktopClientPrompt enabled userId="u1" downloadUrl="/dl?platform=windows" {...props}>
      <a href="/dl?platform=windows">header button</a>
    </DesktopClientPrompt>,
  ));
}
async function advance(ms) { await act(async () => vi.advanceTimersByTimeAsync(ms)); }
const card = () => host.querySelector('[role="dialog"]');

test("shows a non-modal card next to the button without moving focus or adding an overlay", async () => {
  const input = document.createElement("input");
  document.body.append(input);
  input.focus();
  await render();
  expect(card()).toBeNull();
  await advance(600);
  expect(card()).not.toBeNull();
  expect(card().getAttribute("aria-modal")).toBeNull();
  expect(card().querySelector(`a[href="/dl?platform=windows"]`).textContent).toContain("下載連線 App (Windows)");
  expect(document.activeElement).toBe(input);
  input.remove();
});

test("downloading or choosing never-remind hides it for good", async () => {
  await render();
  await advance(600);
  await act(async () => card().querySelector("a").click());
  expect(card()).toBeNull();
  expect(localStorage.getItem(KEY)).toBe("1");

  await act(async () => root.unmount());
  root = createRoot(host);
  await render();
  await advance(1000);
  expect(card()).toBeNull();
});

test("has no close button; Esc only snoozes for this browser session", async () => {
  await render();
  await advance(600);
  expect(card().querySelectorAll("button")).toHaveLength(1);
  await act(async () => document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" })));
  expect(card()).toBeNull();
  expect(sessionStorage.getItem(KEY)).toBe("1");
  expect(localStorage.getItem(KEY)).toBeNull();
});

test("stays hidden while disabled (loading or tour running)", async () => {
  await render({ enabled: false });
  await advance(1000);
  expect(card()).toBeNull();
  await render({ enabled: true });
  await advance(600);
  expect(card()).not.toBeNull();
  await render({ enabled: false });
  expect(card()).toBeNull();
});
