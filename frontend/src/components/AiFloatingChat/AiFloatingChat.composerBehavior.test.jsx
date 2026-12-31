// @vitest-environment happy-dom
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import AiFloatingChat from "./AiFloatingChat";
import { LayoutContext } from "../../layout/layoutContext";
import { AiAssistantService } from "../../services/aiAssistant";
import { AiTemplateRecommendationApi } from "../../services/aiTemplateRecommendation";
import { listGuideSteps } from "../UserGuide/guideCommands";
import translations from "../../locales/zh-TW/components.json";
import { withQueryClient } from "../../queries/testing";

vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "student" } }) }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({ t: translate, i18n: { language: "zh-TW" } }),
}));
vi.mock("../../services/aiAssistant", async (importOriginal) => ({
  ...(await importOriginal()),
  AiAssistantService: { chat: vi.fn(), surfaces: vi.fn(), resetSurfaces: vi.fn() },
}));
vi.mock("../../services/aiTemplateRecommendation", () => ({ AiTemplateRecommendationApi: { recommend: vi.fn() } }));
vi.mock("../UserGuide/guideCommands", async (importOriginal) => ({
  ...(await importOriginal()),
  listGuideSteps: vi.fn(() => []),
  executeGuideCommand: vi.fn(() => true),
  requestGuideOnArrival: vi.fn(),
  clearArrivalCommand: vi.fn(),
}));
vi.mock("../OctoPet/OctoPet", () => ({ default: () => <span /> }));

function translate(key, vars) {
  return Object.entries(vars ?? {}).reduce(
    (text, [name, value]) => text.replaceAll(`{{${name}}}`, value),
    translations[key] ?? key,
  );
}

const NO_TOUR_PATH = "/page-without-a-tour";
const facts = { purpose: "Node.js 網站上線", gpu: "不需要 GPU", display: "Linux 指令列就好", duration: "2周", inferred: ["gpu", "display"] };
const ask = {
  reply: "這台機器大概要用多久？",
  plan: { status: "ask", facts, question: { key: "duration", text: "大概要用多久？", options: ["3天", "2周"] }, answered: 3, total: 4 },
  choices: ["3天", "2周"],
};

let host;
let root;

function Harness() {
  const [open, setOpen] = useState(true);
  return (
    <LayoutContext.Provider value={{ requestForm: null, surface: null, requestSubmission: null }}>
      <input data-testid="page-field" aria-label="頁面欄位" />
      <AiFloatingChat open={open} onOpenChange={setOpen} />
    </LayoutContext.Provider>
  );
}

async function mount(entry = "/my-resources") {
  root = createRoot(host);
  await act(async () => root.render(withQueryClient(<MemoryRouter initialEntries={[entry]}><Harness /></MemoryRouter>)));
}

async function wait(ms) {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
}

async function settle() {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}

const textarea = () => host.querySelector("textarea");
const pageField = () => host.querySelector('[data-testid="page-field"]');
const lastRequest = () => AiAssistantService.chat.mock.calls.at(-1)[0];

async function typeInto(text) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(textarea(), text);
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function sendViaComposer(text) {
  await typeInto(text);
  await act(async () => host.querySelector(`button[aria-label="${translate("AiFloatingChat.sendMessageAriaLabel")}"]`).click());
  await settle();
}

function holdReply() {
  const held = {};
  AiAssistantService.chat.mockImplementationOnce(({ onEvent }) => new Promise((resolve, reject) => {
    Object.assign(held, { onEvent, resolve, reject });
  }));
  return held;
}

async function clickByText(text) {
  const button = [...host.querySelectorAll("button")].find((item) => item.textContent.trim().endsWith(text));
  expect(button, `找不到按鈕「${text}」`).toBeTruthy();
  await act(async () => button.click());
  await settle();
}

beforeEach(() => {
  vi.clearAllMocks();
  sessionStorage.clear();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  window.matchMedia = (query) => ({ matches: false, media: query, addEventListener() {}, removeEventListener() {} });
  AiAssistantService.surfaces.mockResolvedValue([]);
  AiAssistantService.chat.mockResolvedValue({ reply: "收到。", pages: [], flow: null, plan: null, spotlight: null, choices: [], degraded: false });
  AiTemplateRecommendationApi.recommend.mockResolvedValue({ final_plan: { summary: "已準備配置", form_prefill: { resource_type: "lxc" } } });
  listGuideSteps.mockReturnValue([]);
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(async () => {
  if (root) await act(async () => root.unmount());
  host.remove();
  root = null;
  delete HTMLElement.prototype.offsetTop;
  delete HTMLElement.prototype.scrollHeight;
});

describe("回覆完成時不要搶走頁面上的焦點", () => {
  test("等回覆期間焦點已在頁面欄位時，回覆完成後留在那裡", async () => {
    await mount();
    await wait(150);
    const held = holdReply();
    await sendViaComposer("防火牆怎麼開");
    expect(textarea().disabled).toBe(true);
    await act(async () => pageField().focus());
    expect(document.activeElement).toBe(pageField());
    await act(async () => held.resolve({ reply: "這樣開。" }));
    await settle();
    expect(document.activeElement).toBe(pageField());
  });

  test("焦點掉到頁面外時，回覆完成後仍把游標還給輸入框", async () => {
    await mount();
    await wait(150);
    const held = holdReply();
    await sendViaComposer("防火牆怎麼開");
    await act(async () => {
      pageField().focus();
      pageField().blur();
    });
    expect(document.activeElement).toBe(document.body);
    await act(async () => held.resolve({ reply: "這樣開。" }));
    await settle();
    expect(document.activeElement).toBe(textarea());
  });
});

describe("關閉後重開面板要回到最後一輪問答", () => {
  test("重開後訊息區重新對齊到最後一句提問，而不是停在最上面", async () => {
    /* happy-dom 不排版：訊息區與每一則訊息的版面位置由測試指定，
       訊息區高 1000px、每一則訊息往下排 200px */
    Object.defineProperty(HTMLElement.prototype, "offsetTop", {
      configurable: true,
      get() {
        if (typeof this.className === "string" && this.className.includes("messages")) return 0;
        const parent = this.parentElement;
        if (!parent) return 0;
        return Array.from(parent.children).indexOf(this) * 200;
      },
    });
    Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
      configurable: true,
      get() {
        return typeof this.className === "string" && this.className.includes("messages") ? 1000 : 0;
      },
    });
    await mount();
    await sendViaComposer("第一個問題");
    await sendViaComposer("第二個問題");
    const messagesBox = () => host.querySelector('aside div[class*="messages"]');
    expect(messagesBox().scrollTop).toBe(384);

    await act(async () => host.querySelector(`button[aria-label="${translate("AiFloatingChat.closeLabel")}"]`).click());
    await wait(220);
    expect(host.querySelector("aside")).toBeNull();
    await act(async () => host.querySelector(`button[aria-label="${translate("AiFloatingChat.openAssistantAriaLabel")}"]`).click());
    await settle();
    expect(messagesBox().scrollTop).toBe(384);
  });
});

describe("送出外部句子不要清掉輸入框的草稿", () => {
  test("點選項晶片只送出晶片文字，輸入框的草稿保留", async () => {
    AiAssistantService.chat.mockResolvedValueOnce(ask);
    await mount();
    await sendViaComposer("我想放 Node.js 網站並上線");
    await typeInto("需要 Node.js 18 與 PostgreSQL");
    await clickByText("2周");
    expect(lastRequest().messages.at(-1)).toEqual({ role: "user", content: "2周" });
    expect(textarea().value).toBe("需要 Node.js 18 與 PostgreSQL");
  });

  test("沒有前端導覽時點頁面導覽只送出固定句子，草稿保留", async () => {
    AiAssistantService.surfaces.mockResolvedValue([{ id: "no-tour", path: NO_TOUR_PATH, title: "沒有導覽的頁面" }]);
    await mount(NO_TOUR_PATH);
    await settle();
    await typeInto("先補充說明一下");
    await clickByText(translate("AiFloatingChat.pageGuideButton"));
    expect(lastRequest().messages.at(-1)).toEqual({ role: "user", content: translate("AiFloatingChat.pageGuideQuestion") });
    expect(textarea().value).toBe("先補充說明一下");
  });

  test("從輸入框送出時還是要清掉輸入框", async () => {
    await mount();
    await sendViaComposer("帶我去防火牆");
    expect(textarea().value).toBe("");
  });
});

describe("Safari 注音選字確認的 Enter 不送出", () => {
  function pressEnter(keyCode) {
    const event = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true });
    Object.defineProperty(event, "keyCode", { value: keyCode });
    return event;
  }

  test("keyCode 229 的 Enter 不送出，普通的 Enter 會送出", async () => {
    await mount();
    await typeInto("防火牆怎麼");
    await act(async () => textarea().dispatchEvent(pressEnter(229)));
    expect(AiAssistantService.chat).not.toHaveBeenCalled();
    expect(textarea().value).toBe("防火牆怎麼");

    await act(async () => textarea().dispatchEvent(pressEnter(13)));
    await settle();
    expect(AiAssistantService.chat).toHaveBeenCalledTimes(1);
    expect(lastRequest().messages.at(-1)).toEqual({ role: "user", content: "防火牆怎麼" });
  });
});
