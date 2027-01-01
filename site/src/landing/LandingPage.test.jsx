// @vitest-environment happy-dom
import { act } from "react";
import { createRoot, hydrateRoot } from "react-dom/client";
import { renderToString } from "react-dom/server";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  to: vi.fn(),
  context: vi.fn(),
  scrollTrigger: { create: () => {}, isTouch: 0 },
}));

vi.mock("gsap", () => ({
  default: {
    registerPlugin: () => {},
    context: (fn) => { mocks.context(fn); fn(); return { revert: () => {} }; },
    set: () => {},
    to: (...args) => mocks.to(...args),
    from: () => {},
    timeline: () => ({ to() { return this; }, set() { return this; }, fromTo() { return this; } }),
  },
}));
vi.mock("gsap/ScrollTrigger", () => ({ ScrollTrigger: mocks.scrollTrigger }));

import LandingPage from "./LandingPage";
import { createI18n } from "../i18n";
import { CONTACT_EMAIL, DOCS_URL, GITHUB_URL } from "../config";
import { LANGUAGE_STORAGE_KEY } from "../languagePreference";
import STATS from "../stats.json";

let host;
let root;
const originalMatchMedia = window.matchMedia;

const page = (lang) => (
  <I18nextProvider i18n={createI18n(lang)}>
    <LandingPage />
  </I18nextProvider>
);

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.to.mockReset();
  mocks.context.mockReset();
  mocks.scrollTrigger.isTouch = 0;
  window.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
  Object.defineProperty(window, "innerWidth", { value: 1280, configurable: true });
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
  host.remove();
  window.matchMedia = originalMatchMedia;
});

test("教室座位的點亮動畫套到 stats.json 裡亮著的座位上", async () => {
  root = createRoot(host);
  await act(async () => { root.render(page("zh-TW")); });

  const online = STATS.classroom.online;
  expect(host.querySelectorAll("[data-seat]").length).toBe(online);
  const seatTweens = mocks.to.mock.calls.filter(
    ([targets]) => targets?.length && targets[0]?.hasAttribute?.("data-seat"),
  );
  expect(seatTweens.at(-1)?.[0].length).toBe(online);
});

/* 預渲染在 Node 上跑,沒有 window:暫時拿掉 happy-dom 的 window 來畫 */
function renderOnServer(lang) {
  vi.stubGlobal("window", undefined);
  try {
    return renderToString(page(lang));
  } finally {
    vi.unstubAllGlobals();
  }
}

/* 正式站是預渲染再 hydrate:首次 render 必須跟預渲染一模一樣(桌機運鏡版、夜間),
   否則 React 會丟掉預渲染的內容或留下錯的屬性;記住的日間模式要在 hydrate 後才切過去 */
test("預渲染的 HTML 在桌機上 hydrate 不會有不一致,記住的日間模式隨後套用", async () => {
  window.localStorage.setItem("skylab.landing.mode", "day");
  host.innerHTML = renderOnServer("zh-TW");
  expect(host.firstElementChild.getAttribute("data-mode")).toBe("night");

  const onRecoverableError = vi.fn();
  const consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
  try {
    await act(async () => { root = hydrateRoot(host, page("zh-TW"), { onRecoverableError }); });
    expect(onRecoverableError).not.toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();
    expect(host.firstElementChild.getAttribute("data-mode")).toBe("day");
  } finally {
    consoleError.mockRestore();
    window.localStorage.clear();
  }
});

test("聯繫按鈕都寄信到聯絡信箱並帶上該語言的主旨", async () => {
  root = createRoot(host);
  await act(async () => { root.render(page("en")); });

  const mailto = [...host.querySelectorAll('a[href^="mailto:"]')].map((a) => a.getAttribute("href"));
  // 頂列、收尾按鈕、頁尾信箱
  expect(mailto).toEqual(Array(3).fill(`mailto:${CONTACT_EMAIL}?subject=SkyLab%20trial%20inquiry`));
  expect(host.textContent).toContain(CONTACT_EMAIL);
  expect(host.querySelector(`a[href="${GITHUB_URL}"]`)).not.toBeNull();
});

test.each([
  ["zh-TW", "/zh-TW/guides/deployment"],
  ["en", "/guides/deployment"],
  ["ja", "/guides/deployment"],
])("部署指南連到文件站對應語言的頁面(%s)", async (lang, docsPath) => {
  root = createRoot(host);
  await act(async () => { root.render(page(lang)); });

  expect(host.querySelector(`a[href="${DOCS_URL}${docsPath}"]`)).not.toBeNull();
});

test.each([
  ["zh-TW", "zh-TW"],
  ["en", "en"],
  ["ja", "en"],
])("實際操作影片用對應語言的畫面,分頁可以切換(%s)", async (lang, dir) => {
  root = createRoot(host);
  await act(async () => { root.render(page(lang)); });

  expect(host.querySelector("video").getAttribute("poster")).toBe(`/demo/${dir}/console.jpg`);
  // 還沒捲到附近前不載入影片
  expect(host.querySelector("video").getAttribute("src")).toBeNull();
  const tabs = [...host.querySelectorAll('[role="tab"]')];
  expect(tabs).toHaveLength(4);
  await act(async () => { tabs[3].click(); });
  expect(host.querySelector("video").getAttribute("poster")).toBe(`/demo/${dir}/firewall.jpg`);
  expect(tabs[3].getAttribute("aria-selected")).toBe("true");
  expect(tabs[0].getAttribute("aria-selected")).toBe("false");
});

test("語言切換是連到各語言的網址,目前語言標成 aria-current", async () => {
  root = createRoot(host);
  await act(async () => { root.render(page("ja")); });

  const links = [...host.querySelectorAll("a[hreflang]")];
  expect(links.map((a) => a.getAttribute("href"))).toEqual(["/", "/en/", "/ja/"]);
  expect(links.filter((a) => a.getAttribute("aria-current") === "page").map((a) => a.hreflang)).toEqual(["ja"]);
});

test("點語言選單會記下選擇,根網址之後就不再依瀏覽器語言轉走", async () => {
  root = createRoot(host);
  await act(async () => { root.render(page("ja")); });
  // 只看點擊時記了什麼,不讓 happy-dom 真的換頁
  const stopNavigation = (event) => event.preventDefault();
  document.addEventListener("click", stopNavigation, true);
  try {
    await act(async () => { host.querySelector('a[hreflang="zh-TW"]').click(); });
    expect(window.localStorage.getItem(LANGUAGE_STORAGE_KEY)).toBe("zh-TW");
  } finally {
    document.removeEventListener("click", stopNavigation, true);
    window.localStorage.clear();
  }
});

test("自動播放被瀏覽器拒絕時出現播放控制,點目前分頁會再試一次播放", async () => {
  const originalPlay = window.HTMLMediaElement.prototype.play;
  const originalPause = window.HTMLMediaElement.prototype.pause;
  const originalIO = globalThis.IntersectionObserver;
  let ioCallback;
  class MockIntersectionObserver {
    constructor(callback) { ioCallback = callback; }
    observe() {}
    disconnect() {}
  }
  // 第一次自動播放被拒(NotAllowedError),之後使用者點分頁時才成功
  window.HTMLMediaElement.prototype.play = vi
    .fn()
    .mockRejectedValueOnce(new DOMException("", "NotAllowedError"))
    .mockResolvedValue(undefined);
  window.HTMLMediaElement.prototype.pause = vi.fn();
  globalThis.IntersectionObserver = MockIntersectionObserver;
  try {
    root = createRoot(host);
    await act(async () => { root.render(page("zh-TW")); });
    const video = host.querySelector("video");
    expect(video.controls).toBe(false);

    await act(async () => {
      ioCallback([{ isIntersecting: true }]);
      await Promise.resolve();
    });
    expect(window.HTMLMediaElement.prototype.play).toHaveBeenCalledTimes(1);
    expect(video.controls).toBe(true);

    // 點目前作用中的分頁:effect 不會重跑,select 必須自己再呼叫 play()
    const tabs = [...host.querySelectorAll('[role="tab"]')];
    await act(async () => {
      tabs[0].click();
      await Promise.resolve();
    });
    expect(window.HTMLMediaElement.prototype.play).toHaveBeenCalledTimes(2);
    expect(video.controls).toBe(false);
  } finally {
    window.HTMLMediaElement.prototype.play = originalPlay;
    window.HTMLMediaElement.prototype.pause = originalPause;
    globalThis.IntersectionObserver = originalIO;
  }
});

test("play() 以 AbortError 被拒(例如 pause 或換片)時不出現播放控制", async () => {
  const originalPlay = window.HTMLMediaElement.prototype.play;
  const originalPause = window.HTMLMediaElement.prototype.pause;
  const originalIO = globalThis.IntersectionObserver;
  let ioCallback;
  class MockIntersectionObserver {
    constructor(callback) { ioCallback = callback; }
    observe() {}
    disconnect() {}
  }
  window.HTMLMediaElement.prototype.play = vi
    .fn()
    .mockRejectedValueOnce(new DOMException("", "AbortError"))
    .mockResolvedValue(undefined);
  window.HTMLMediaElement.prototype.pause = vi.fn();
  globalThis.IntersectionObserver = MockIntersectionObserver;
  try {
    root = createRoot(host);
    await act(async () => { root.render(page("zh-TW")); });
    const video = host.querySelector("video");
    expect(video.controls).toBe(false);

    await act(async () => {
      ioCallback([{ isIntersecting: true }]);
      await Promise.resolve();
    });
    expect(window.HTMLMediaElement.prototype.play).toHaveBeenCalledTimes(1);
    // AbortError 不是自動播放被擋,不可改成顯示播放控制
    expect(video.controls).toBe(false);
  } finally {
    window.HTMLMediaElement.prototype.play = originalPlay;
    window.HTMLMediaElement.prototype.pause = originalPause;
    globalThis.IntersectionObserver = originalIO;
  }
});

test("換片後舊影片 play() 晚到的拒絕不應改到新影片的播放控制", async () => {
  const originalPlay = window.HTMLMediaElement.prototype.play;
  const originalPause = window.HTMLMediaElement.prototype.pause;
  const originalIO = globalThis.IntersectionObserver;
  let ioCallback;
  let rejectFirst;
  const firstPlay = new Promise((_, reject) => { rejectFirst = reject; });
  class MockIntersectionObserver {
    constructor(callback) { ioCallback = callback; }
    observe() {}
    disconnect() {}
  }
  window.HTMLMediaElement.prototype.play = vi
    .fn()
    .mockReturnValueOnce(firstPlay)
    .mockResolvedValue(undefined);
  window.HTMLMediaElement.prototype.pause = vi.fn();
  globalThis.IntersectionObserver = MockIntersectionObserver;
  try {
    root = createRoot(host);
    await act(async () => { root.render(page("zh-TW")); });
    await act(async () => {
      ioCallback([{ isIntersecting: true }]);
      await Promise.resolve();
    });
    expect(window.HTMLMediaElement.prototype.play).toHaveBeenCalledTimes(1);

    // 第一支影片的 play() 還沒結算就換片,新影片自己播放成功
    const tabs = [...host.querySelectorAll('[role="tab"]')];
    await act(async () => {
      tabs[1].click();
      await Promise.resolve();
    });
    expect(window.HTMLMediaElement.prototype.play).toHaveBeenCalledTimes(2);
    const newVideo = host.querySelector("video");
    expect(newVideo.controls).toBe(false);

    // 舊影片晚到以 NotAllowedError 拒絕,不可把新影片改成顯示播放控制
    await act(async () => {
      rejectFirst(new DOMException("", "NotAllowedError"));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(newVideo.controls).toBe(false);
  } finally {
    window.HTMLMediaElement.prototype.play = originalPlay;
    window.HTMLMediaElement.prototype.pause = originalPause;
    globalThis.IntersectionObserver = originalIO;
  }
});

test("換片後舊影片 play() 晚到成功不應清除新影片的播放控制", async () => {
  const originalPlay = window.HTMLMediaElement.prototype.play;
  const originalPause = window.HTMLMediaElement.prototype.pause;
  const originalIO = globalThis.IntersectionObserver;
  let ioCallback;
  let resolveFirst;
  const firstPlay = new Promise((resolve) => { resolveFirst = resolve; });
  class MockIntersectionObserver {
    constructor(callback) { ioCallback = callback; }
    observe() {}
    disconnect() {}
  }
  window.HTMLMediaElement.prototype.play = vi
    .fn()
    .mockReturnValueOnce(firstPlay)
    .mockRejectedValueOnce(new DOMException("", "NotAllowedError"))
    .mockResolvedValue(undefined);
  window.HTMLMediaElement.prototype.pause = vi.fn();
  globalThis.IntersectionObserver = MockIntersectionObserver;
  try {
    root = createRoot(host);
    await act(async () => { root.render(page("zh-TW")); });
    await act(async () => {
      ioCallback([{ isIntersecting: true }]);
      await Promise.resolve();
    });
    expect(window.HTMLMediaElement.prototype.play).toHaveBeenCalledTimes(1);

    // 換片後新影片的自動播放被拒,出現播放控制
    const tabs = [...host.querySelectorAll('[role="tab"]')];
    await act(async () => {
      tabs[1].click();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(window.HTMLMediaElement.prototype.play).toHaveBeenCalledTimes(2);
    const newVideo = host.querySelector("video");
    expect(newVideo.controls).toBe(true);

    // 舊影片晚到成功,不可把新影片的播放控制拿掉
    await act(async () => {
      resolveFirst(undefined);
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(newVideo.controls).toBe(true);
  } finally {
    window.HTMLMediaElement.prototype.play = originalPlay;
    window.HTMLMediaElement.prototype.pause = originalPause;
    globalThis.IntersectionObserver = originalIO;
  }
});

test("非觸控裝置高度分多次小幅變化仍要重建運鏡", async () => {
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  mocks.scrollTrigger.isTouch = 0;
  Object.defineProperty(window, "innerHeight", { value: 800, configurable: true });
  root = createRoot(host);
  await act(async () => { root.render(page("zh-TW")); });
  // 主運鏡 effect 與教室座位 effect 各建一次 context
  expect(mocks.context).toHaveBeenCalledTimes(2);

  // 每次只減 20px,累積到 720:非觸控沒有 100px 忽略規則,尺寸有變就要重建
  await act(async () => {
    for (const height of [780, 760, 740, 720]) {
      Object.defineProperty(window, "innerHeight", { value: height, configurable: true });
      window.dispatchEvent(new window.Event("resize"));
    }
    await wait(250);
  });
  expect(mocks.context).toHaveBeenCalledTimes(4);
});

test("觸控裝置只改高度在 25% 以內不重建運鏡,累積超過 25% 才重建", async () => {
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  mocks.scrollTrigger.isTouch = 1;
  Object.defineProperty(window, "innerHeight", { value: 800, configurable: true });
  root = createRoot(host);
  await act(async () => { root.render(page("zh-TW")); });
  // 主運鏡 effect 與教室座位 effect 各建一次 context
  expect(mocks.context).toHaveBeenCalledTimes(2);

  await act(async () => {
    Object.defineProperty(window, "innerHeight", { value: 720, configurable: true });
    window.dispatchEvent(new window.Event("resize"));
    await wait(250);
  });
  expect(mocks.context).toHaveBeenCalledTimes(2);

  // 基準仍是 timeline 建立時的 800,560 相對 800 超過 25%,要重建;
  // 若被忽略的 720 已更新基準,相對 720 只差 22.2% 就不會重建
  await act(async () => {
    Object.defineProperty(window, "innerHeight", { value: 560, configurable: true });
    window.dispatchEvent(new window.Event("resize"));
    await wait(250);
  });
  expect(mocks.context).toHaveBeenCalledTimes(4);
});

test("焦點落進收尾區塊時把頁面捲到最底,讓 CTA 先浮現", async () => {
  const originalScrollTo = window.scrollTo;
  const originalScrollHeight = Object.getOwnPropertyDescriptor(document.documentElement, "scrollHeight");
  window.scrollTo = vi.fn();
  Object.defineProperty(document.documentElement, "scrollHeight", { value: 10000, configurable: true });
  try {
    root = createRoot(host);
    await act(async () => { root.render(page("zh-TW")); });
    const outroLink = host.querySelector('section[data-section="outro"] a');
    expect(outroLink).not.toBeNull();

    await act(async () => {
      outroLink.dispatchEvent(new window.FocusEvent("focusin", { bubbles: true }));
    });
    expect(window.scrollTo).toHaveBeenCalledWith({
      top: 10000 - window.innerHeight,
      behavior: "auto",
    });
  } finally {
    window.scrollTo = originalScrollTo;
    if (originalScrollHeight) {
      Object.defineProperty(document.documentElement, "scrollHeight", originalScrollHeight);
    } else {
      Object.defineProperty(document.documentElement, "scrollHeight", { value: 0, configurable: true });
    }
  }
});

test("切換日夜模式時教室座位的點亮動畫會重建,避免留著舊模式的起始色", async () => {
  const seatTweenCount = () =>
    mocks.to.mock.calls.filter(
      ([targets]) => targets?.length && targets[0]?.hasAttribute?.("data-seat"),
    ).length;
  try {
    root = createRoot(host);
    await act(async () => { root.render(page("zh-TW")); });
    expect(host.firstElementChild.getAttribute("data-mode")).toBe("night");
    expect(seatTweenCount()).toBe(1);

    const modeButton = [...host.querySelectorAll("button")].find((button) => button.querySelector("svg"));
    await act(async () => { modeButton.click(); });
    expect(host.firstElementChild.getAttribute("data-mode")).toBe("day");
    expect(seatTweenCount()).toBe(2);
  } finally {
    window.localStorage.clear();
  }
});
