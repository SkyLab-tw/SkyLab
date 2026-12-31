// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

vi.mock("../Octo", () => ({ default: () => null }));

import Tour from "./Tour";
import { createPixelI18n } from "../i18n";

const chapters = [
  { id: "intro", beats: [{}, {}] },
  { id: "lifecycle", beats: [{}] },
];

let host;
let root;
const originalMatchMedia = window.matchMedia;

function render() {
  root = createRoot(host);
  act(() => {
    root.render(
      <I18nextProvider i18n={createPixelI18n("zh-TW")}>
        <Tour chapters={chapters} onClose={() => {}} />
      </I18nextProvider>,
    );
  });
}

function body() {
  return host.querySelector('[role="dialog"]').children[1];
}

function scrollBodyTo(value) {
  const el = body();
  Object.defineProperty(el, "scrollTop", { configurable: true, writable: true, value });
  return el;
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
  host.remove();
  window.matchMedia = originalMatchMedia;
  vi.restoreAllMocks();
});

test("換章時把主體捲回頂端", () => {
  render();
  const el = scrollBodyTo(300);
  expect(el.scrollTop).toBe(300);

  const buttons = [...host.querySelectorAll("nav button")];
  act(() => buttons[1].click());

  expect(el.scrollTop).toBe(0);
});

test("重看同一章時也把主體捲回頂端", () => {
  render();
  const el = scrollBodyTo(300);

  const buttons = [...host.querySelectorAll("nav button")];
  act(() => buttons[0].click());

  expect(el.scrollTop).toBe(0);
});
