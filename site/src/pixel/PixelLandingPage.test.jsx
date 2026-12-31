// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

vi.mock("../RotatingTagline", () => ({ default: () => null }));
vi.mock("./Octo", () => ({ default: () => null }));
vi.mock("./OctoPose", () => ({ default: () => null }));
vi.mock("./PixelSprite", () => ({ default: () => null }));
vi.mock("./PlayIcon", () => ({ default: () => null }));
vi.mock("./campus/CampusMap", () => ({ default: () => null }));
vi.mock("./specs/SpecSheet", () => ({ default: () => null }));
vi.mock("./SkyLayer", () => ({ default: () => null, OUTRO_SKY: {} }));
vi.mock("./useTypeIn", () => ({ default: () => {} }));
vi.mock("./tour/studentChapters", () => ({ STUDENT_CHAPTERS: [] }));
vi.mock("./tour/Tour", async () => {
  const { createElement: h, useState: useStateHook } = await import("react");
  return {
    default: function MockTour({ startAt }) {
      const [initialStart] = useStateHook(startAt);
      return h("div", { "data-testid": "tour", "data-initial-start": initialStart, "data-start": startAt });
    },
  };
});
vi.mock("./campus/RoomScene", async () => {
  const { createElement: h, useEffect: useEffectHook, useState: useStateHook } = await import("react");
  return {
    // 模擬真實 RoomScene：從有影片的那一步開始，overlayOpen 為 false 時每 3.6 秒換一步；
    // 只有目前這步有 shot 才有「看實際畫面」按鈕，換到沒有 shot 的步按鈕就被卸載。
    default: function MockRoomScene({ roomId, stations, onTry, onWatch, overlayOpen }) {
      const [step, setStep] = useStateHook(() => Math.max(0, stations.findIndex((s) => s.shot)));
      useEffectHook(() => {
        if (overlayOpen) return undefined;
        const id = setTimeout(() => setStep((s) => (s + 1) % stations.length), 3600);
        return () => clearTimeout(id);
      }, [overlayOpen, step, stations.length]);
      const current = stations[step];
      return h(
        "div",
        { "data-room": roomId, "data-step": step, "data-overlay-open": String(!!overlayOpen) },
        h("button", { type: "button", "data-testid": "room-item", "data-room": roomId }, roomId),
        h("button", { type: "button", "data-testid": "room-try", onClick: () => onTry(stations[0].chapter) }, "try"),
        current?.shot &&
          h("button", { type: "button", "data-testid": "room-watch", onClick: () => onWatch(current) }, "watch"),
      );
    },
  };
});

import PixelLandingPage from "./PixelLandingPage";
import { createPixelI18n } from "./i18n";

let host;
let root;
let dialogClose;
const originalMatchMedia = window.matchMedia;

function render() {
  root = createRoot(host);
  act(() => {
    root.render(
      <I18nextProvider i18n={createPixelI18n("zh-TW")}>
        <PixelLandingPage lang="zh-TW" />
      </I18nextProvider>,
    );
  });
}

function byTestId(id) {
  return host.querySelector(`[data-testid="${id}"]`);
}

function section() {
  return host.querySelector("section[data-fit-screen]");
}

function pressKey(target, key) {
  act(() => {
    target.dispatchEvent(new KeyboardEvent("keydown", { key, bubbles: true }));
  });
}

function currentRoom() {
  return byTestId("room-item")?.dataset.room;
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  dialogClose = vi.fn();
  HTMLDialogElement.prototype.showModal = function showModal() {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = dialogClose;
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

test("L-922 焦點在房間內容時按左右鍵連續換頁，焦點移到穩定的容器", () => {
  render();
  expect(currentRoom()).toBe("serverRoom");

  const item = byTestId("room-item");
  act(() => item.focus());
  expect(document.activeElement).toBe(item);

  pressKey(item, "ArrowRight");
  expect(currentRoom()).toBe("office");
  // 舊按鈕被卸載後焦點應移到 .slides 容器，而不是落到 body
  expect(document.activeElement).toBe(host.querySelector("[data-room-area]"));

  pressKey(document.activeElement, "ArrowRight");
  expect(currentRoom()).toBe("classroom");
});

test("L-922 邊界箭頭用 aria-disabled，仍可聚焦，點了也不換頁", () => {
  render();
  const prevBtn = host.querySelector('[aria-label="上一個"]');
  const nextBtn = host.querySelector('[aria-label="下一個"]');
  expect(prevBtn).not.toBeNull();
  expect(nextBtn).not.toBeNull();
  expect(prevBtn.getAttribute("aria-disabled")).toBe("true");
  expect(prevBtn.hasAttribute("disabled")).toBe(false);
  expect(nextBtn.getAttribute("aria-disabled")).toBe("false");

  act(() => prevBtn.focus());
  expect(document.activeElement).toBe(prevBtn);
  act(() => prevBtn.click());
  expect(currentRoom()).toBe("serverRoom");
});

test("L-042 彈窗開著時按左右鍵不換背景頁", () => {
  render();
  expect(currentRoom()).toBe("serverRoom");
  act(() => byTestId("room-watch").click());
  expect(host.querySelector("dialog")).not.toBeNull();

  const closeBtn = host.querySelector("dialog button");
  pressKey(closeBtn, "ArrowRight");
  expect(currentRoom()).toBe("serverRoom");
});

test("L-041 影片子元素的 click 冒泡不關彈窗，點遮罩本身才關", () => {
  render();
  act(() => byTestId("room-watch").click());
  const dialog = host.querySelector("dialog");
  const video = dialog.querySelector("video");
  expect(video).not.toBeNull();
  // 給 dialog 一個真實的矩形，讓 (0,0) 的鍵盤 click 若只比座標會被判成在視窗外
  dialog.getBoundingClientRect = () => ({ left: 100, top: 100, right: 500, bottom: 400, width: 400, height: 300, x: 100, y: 100 });

  act(() => {
    video.dispatchEvent(new MouseEvent("click", { bubbles: true, clientX: 0, clientY: 0 }));
  });
  expect(dialogClose).not.toHaveBeenCalled();

  act(() => {
    dialog.dispatchEvent(new MouseEvent("click", { bubbles: true, clientX: 999, clientY: 999 }));
  });
  expect(dialogClose).toHaveBeenCalled();
});

test("L-923 同一套導覽換起點時重掛，Tour 讀到新的 startAt", () => {
  render();
  // 點老師證件：general 從 classroom 開始
  const teacher = host.querySelector('[data-role="teacher"]');
  act(() => teacher.click());
  expect(byTestId("tour")?.dataset.initialStart).toBe("classroom");

  // 頂列「全部功能導覽」：general 從 intro 開始，key 相同也要重掛
  const tourBtn = [...host.querySelectorAll("nav button")].find((b) => b.textContent.trim().length > 0);
  act(() => tourBtn.click());
  expect(byTestId("tour")?.dataset.initialStart).toBe("intro");
  expect(byTestId("tour")?.dataset.start).toBe("intro");
});

test("L-915 彈窗開著時房間步驟停住，關閉後原按鈕仍在", () => {
  vi.useFakeTimers();
  try {
    render();
    const room = () => host.querySelector('[data-room="serverRoom"]');
    // 初始停在有影片的 firewall 步（station index 2）
    expect(room().dataset.step).toBe("2");
    expect(room().dataset.overlayOpen).toBe("false");
    const watchBtn = byTestId("room-watch");
    expect(watchBtn).not.toBeNull();

    act(() => watchBtn.click());
    expect(host.querySelector("dialog")).not.toBeNull();
    expect(room().dataset.overlayOpen).toBe("true");

    // 看影片超過一個輪播週期，步驟不變、按鈕不會被卸載
    act(() => {
      vi.advanceTimersByTime(7200);
    });
    expect(room().dataset.step).toBe("2");
    expect(byTestId("room-watch")).not.toBeNull();

    // 關彈窗：原按鈕仍在（步驟沒被帶走），輪播才恢復
    const dialog = host.querySelector("dialog");
    act(() => {
      dialog.dispatchEvent(new Event("close"));
    });
    expect(host.querySelector("dialog")).toBeNull();
    expect(room().dataset.overlayOpen).toBe("false");
    expect(room().dataset.step).toBe("2");
    expect(byTestId("room-watch")).not.toBeNull();

    act(() => {
      vi.advanceTimersByTime(3600);
    });
    expect(room().dataset.step).toBe("0");
    expect(byTestId("room-watch")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});
