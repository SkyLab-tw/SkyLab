// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import RoomScene from "./RoomScene";
import { createPixelI18n } from "../i18n";

const stations = [
  { id: "cloud", chapter: "lifecycle" },
  { id: "placement", chapter: "placement" },
  { id: "firewall", chapter: "firewall", shot: { id: "firewall", path: "/firewall" } },
];

let host;
let root;
const originalMatchMedia = window.matchMedia;

function render({ overlayOpen = false } = {}) {
  root = createRoot(host);
  const renderScene = (nextOverlayOpen) =>
    act(() => {
      root.render(
        <I18nextProvider i18n={createPixelI18n("zh-TW")}>
          <RoomScene
            roomId="serverRoom"
            roles={["admin"]}
            stations={stations}
            onTry={() => {}}
            onWatch={() => {}}
            overlayOpen={nextOverlayOpen}
          />
        </I18nextProvider>,
      );
    });
  renderScene(overlayOpen);
  return { rerender: (next) => renderScene(next.overlayOpen) };
}

/* IntersectionObserver 回報相交：inView 為 true，輪播只剩其他暫停條件決定 */
function installIntersectingObserver() {
  globalThis.IntersectionObserver = class {
    constructor(callback) {
      this.callback = callback;
    }
    observe() {
      this.callback([{ isIntersecting: true }]);
    }
    unobserve() {}
    disconnect() {}
  };
}

function item(facet) {
  return host.querySelector(`button[data-facet="${facet}"]`);
}

function pressed(facet) {
  return item(facet).getAttribute("aria-pressed") === "true";
}

function hover(facet) {
  act(() => {
    item(facet).dispatchEvent(new window.MouseEvent("mouseover", { bubbles: true }));
  });
}

function leave(facet) {
  act(() => {
    item(facet).dispatchEvent(new window.MouseEvent("mouseout", { bubbles: true }));
  });
}

function advance(ms) {
  act(() => {
    vi.advanceTimersByTime(ms);
  });
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  // 不回報相交：輪播保持暫停，只測滑過的行為
  globalThis.IntersectionObserver = class {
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
  vi.useRealTimers();
});

test("滑過房間物件停留夠久才換步驟，掃過去不會立刻換(L-916)", () => {
  render();
  expect(pressed("pool")).toBe(true);

  hover("firewall");
  advance(100);
  expect(pressed("firewall")).toBe(false);
  expect(pressed("pool")).toBe(true);

  advance(100);
  expect(pressed("firewall")).toBe(true);
});

test("滑過後離開就取消，步驟不換(L-916)", () => {
  render();

  hover("firewall");
  advance(100);
  leave("firewall");
  advance(500);

  expect(pressed("firewall")).toBe(false);
  expect(pressed("pool")).toBe(true);
});

test("點房間物件仍是立刻換步驟，不等滑過延遲(L-916)", () => {
  render();

  act(() => item("vms").click());
  expect(pressed("vms")).toBe(true);
});

test("overlayOpen 為 true 時即使在畫面內也不自動換步驟(L-915)", () => {
  installIntersectingObserver();
  render({ overlayOpen: true });

  expect(pressed("pool")).toBe(true);
  advance(7200);
  expect(pressed("pool")).toBe(true);
});

test("overlayOpen 為 false 時在畫面內會自動換步驟(L-915)", () => {
  installIntersectingObserver();
  render({ overlayOpen: false });

  advance(3600);
  expect(pressed("vms")).toBe(true);
});

test("overlayOpen 開著時停住、關掉後恢復輪播(L-915)", () => {
  installIntersectingObserver();
  const { rerender } = render({ overlayOpen: false });

  advance(3600);
  expect(pressed("vms")).toBe(true);

  rerender({ overlayOpen: true });
  advance(7200);
  expect(pressed("vms")).toBe(true);

  rerender({ overlayOpen: false });
  advance(3600);
  expect(pressed("placement")).toBe(true);
});
