// @vitest-environment happy-dom
/**
 * 樣式對照頁的分頁捲動：切分頁時 hash 先改、目標區塊要等下一次 render 才進 DOM，
 * 瀏覽器當下找不到錨點就不捲，所以渲染完成後要依目前 hash 補捲到對應區塊。
 * 區塊換成只留 id 的假元件，捲動以 Element.prototype.scrollIntoView 的呼叫紀錄驗證。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import DevStylePage from "./DevStylePage";

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));

vi.mock("../../contexts/ThemeContext", async (importOriginal) => ({
  ...await importOriginal(),
  useTheme: () => ({
    theme: "light",
    mode: "light",
    setMode: vi.fn(),
    style: "glass",
    setStyle: vi.fn(),
  }),
}));

vi.mock("../../i18n", () => ({
  SUPPORTED_LANGUAGES: ["zh-TW", "en", "ja"],
  setLanguage: vi.fn(),
}));

vi.mock("./sections/FoundationSections", () => ({
  ColorsSection: () => <section id="colors">colors</section>,
  TypeSection: () => <section id="type">type</section>,
  DimsSection: () => <section id="dims">dims</section>,
  ZIndexSection: () => <section id="zindex">zindex</section>,
}));

vi.mock("./sections/ControlSections", () => ({
  ButtonsSection: () => <section id="buttons">buttons</section>,
  FormsSection: () => <section id="forms">forms</section>,
  SegmentSection: () => <section id="segment">segment</section>,
  TabsSection: () => <section id="tabs">tabs</section>,
  ListboxSection: () => <section id="listbox">listbox</section>,
  ActionMenuSection: () => <section id="actionmenu">actionmenu</section>,
  StepperSection: () => <section id="stepper">stepper</section>,
  BadgesSection: () => <section id="badges">badges</section>,
}));

vi.mock("./sections/DataSections", () => ({
  TablesSection: () => <section id="tables">tables</section>,
  DropzoneSection: () => <section id="dropzone">dropzone</section>,
  CardRulesSection: () => <section id="cardrules">cardrules</section>,
}));

vi.mock("./sections/StateSections", () => ({
  EmptyStateSection: () => <section id="emptystate">emptystate</section>,
  ModalSection: () => <section id="modal">modal</section>,
  ToastSection: () => <section id="toast">toast</section>,
  LoadingSection: () => <section id="loading">loading</section>,
  MiscSection: () => <section id="misc">misc</section>,
}));

vi.mock("./sections/IndicatorSections", () => ({
  IndicatorsSection: () => <section id="indicators">indicators</section>,
}));

vi.mock("./sections/FlowSections", () => ({
  NotFoundSection: () => <section id="notfound">notfound</section>,
  TotpSection: () => <section id="totp">totp</section>,
  CrashSection: () => <section id="crash">crash</section>,
  ConnectionLostSection: () => <section id="connectionlost">connectionlost</section>,
}));

let host;
let root;
let scrolledIds;
let scrollPaddings;
let originalScrollIntoView;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  originalScrollIntoView = Element.prototype.scrollIntoView;
  scrolledIds = [];
  scrollPaddings = [];
  Element.prototype.scrollIntoView = vi.fn(function () {
    scrolledIds.push(this.id);
    scrollPaddings.push(document.documentElement.style.scrollPaddingTop);
  });
  window.history.replaceState(null, "", "/dev/style");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  if (originalScrollIntoView === undefined) delete Element.prototype.scrollIntoView;
  else Element.prototype.scrollIntoView = originalScrollIntoView;
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/dev/style");
});

async function renderPage() {
  await act(async () => root.render(<DevStylePage />));
}

function clickTab(label) {
  const button = [...host.querySelectorAll("button")].find((b) => b.textContent === label);
  expect(button, `找不到分頁按鈕 ${label}`).toBeTruthy();
  return act(async () => button.click());
}

describe("DevStylePage 分頁捲動", () => {
  test("直接開帶錨點的網址，渲染後捲到對應區塊", async () => {
    window.location.hash = "totp";
    await renderPage();
    expect(host.querySelector("#totp")).not.toBeNull();
    expect(scrolledIds).toContain("totp");
  });

  test("直接開帶錨點的網址時，捲動前已依頂欄高度設定好 scroll-padding-top", async () => {
    window.location.hash = "totp";
    await renderPage();
    expect(scrolledIds).toContain("totp");
    /* 預設頂欄高度 64px，留白應為 64 + 16 = 80px；若捲動 effect 先於
       設定留白的 effect 執行，捲動當下留白還沒設好（空字串） */
    expect(scrollPaddings[scrolledIds.indexOf("totp")]).toBe("80px");
  });

  test("頂欄切到流程型分頁，渲染後捲到新分頁的第一區", async () => {
    window.location.hash = "zindex";
    await renderPage();
    expect(host.querySelector("#zindex")).not.toBeNull();
    scrolledIds = [];

    await clickTab("流程型");

    expect(window.location.hash).toBe("#notfound");
    expect(host.querySelector("#notfound")).not.toBeNull();
    expect(host.querySelector("#zindex")).toBeNull();
    expect(scrolledIds).toContain("notfound");
  });

  test("頂欄切回共用元件分頁，渲染後捲到第一區", async () => {
    window.location.hash = "totp";
    await renderPage();
    scrolledIds = [];

    await clickTab("共用元件");

    expect(window.location.hash).toBe("#colors");
    expect(host.querySelector("#colors")).not.toBeNull();
    expect(scrolledIds).toContain("colors");
  });

  test("網址沒有 hash 時不捲動", async () => {
    await renderPage();
    expect(host.querySelector("#colors")).not.toBeNull();
    expect(scrolledIds).toEqual([]);
  });
});
