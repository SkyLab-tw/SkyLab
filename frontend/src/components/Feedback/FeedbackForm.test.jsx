// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import FeedbackForm from "./FeedbackForm";
import { useFeedbackDraft } from "./useFeedbackDraft";
import { FeedbackService } from "../../services/feedback";

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));
const prepare = vi.hoisted(() => ({ fn: null }));

vi.mock("../../hooks/useToast", () => ({ useToast: () => toast }));
vi.mock("./feedbackImages", () => ({ prepareFeedbackImage: (file) => prepare.fn(file) }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({
    t: (key, options) => (options?.index !== undefined ? `${key}:${options.index}` : key),
  }),
}));

let host;
let root;
let submit;
let onSent;
let objectUrls;

function Harness({ appVersion }) {
  const draft = useFeedbackDraft();
  return <FeedbackForm draft={draft} appVersion={appVersion} onSent={onSent} />;
}

const png = (name = "shot.png") => new File(["png"], name, { type: "image/png" });
const textarea = () => host.querySelector("textarea");
const thumbs = () => [...host.querySelectorAll("ul img")];
const submitButton = () => host.querySelector('button[type="submit"]');

async function flush() {
  await act(async () => {
    for (let i = 0; i < 6; i += 1) await Promise.resolve();
  });
}

async function typeInto(value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(textarea(), value);
    textarea().dispatchEvent(new Event("input", { bubbles: true }));
  });
}

/* happy-dom 的 ClipboardEvent／DataTransfer 不完整：把資料直接掛在原生事件上，React 的合成事件會讀到 */
async function paste(files, text = "") {
  const event = new Event("paste", { bubbles: true, cancelable: true });
  Object.defineProperty(event, "clipboardData", { value: { files, getData: () => text } });
  await act(async () => {
    textarea().dispatchEvent(event);
  });
  await flush();
  return event;
}

async function drop(files) {
  const event = new Event("drop", { bubbles: true, cancelable: true });
  Object.defineProperty(event, "dataTransfer", { value: { files, types: ["Files"] } });
  await act(async () => {
    textarea().dispatchEvent(event);
  });
  await flush();
  return event;
}

async function pick(files) {
  const input = host.querySelector('input[type="file"]');
  Object.defineProperty(input, "files", { value: files, configurable: true });
  await act(async () => {
    input.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await flush();
}

async function send() {
  await act(async () => {
    host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();
}

beforeEach(async () => {
  vi.clearAllMocks();
  prepare.fn = vi.fn(async (file) => file);
  submit = vi.spyOn(FeedbackService, "submit").mockResolvedValue({ id: "f1" });
  onSent = vi.fn();
  objectUrls = 0;
  URL.createObjectURL = vi.fn(() => `blob:feedback-${(objectUrls += 1)}`);
  URL.revokeObjectURL = vi.fn();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => root.render(<Harness appVersion="1.2.3" />));
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("FeedbackForm", () => {
  test("內容太短不送出，標出欄位", async () => {
    await typeInto("短");
    await send();

    expect(submit).not.toHaveBeenCalled();
    expect(textarea().getAttribute("aria-invalid")).toBe("true");
    expect(host.textContent).toContain("FeedbackForm.tooShort");
  });

  test("含表情符號時以碼位數算最短字數，三個表情符號不夠送出", async () => {
    /* 「👍👍👍」在 JavaScript 的 length 是 6（UTF-16 單位），後端數碼位是 3 */
    await typeInto("👍👍👍");
    await send();

    expect(submit).not.toHaveBeenCalled();
    expect(textarea().getAttribute("aria-invalid")).toBe("true");
    expect(host.textContent).toContain("FeedbackForm.tooShort");

    await typeInto("👍👍👍👍👍");
    expect(textarea().getAttribute("aria-invalid")).toBe("false");
  });

  test("貼上截圖直接變成附圖，不會被當成文字貼進內容", async () => {
    const event = await paste([png()]);

    expect(event.defaultPrevented).toBe(true);
    expect(thumbs()).toHaveLength(1);
    expect(thumbs()[0].getAttribute("src")).toBe("blob:feedback-1");
    expect(thumbs()[0].getAttribute("alt")).toBe("FeedbackForm.imageAlt:1");
  });

  test("剪貼簿同時有文字與圖（從試算表複製）時照常貼文字，不附圖", async () => {
    const event = await paste([png()], "A1\tB1");

    expect(event.defaultPrevented).toBe(false);
    expect(thumbs()).toHaveLength(0);
    expect(prepare.fn).not.toHaveBeenCalled();
  });

  test("貼上的不是圖片就不攔，交給瀏覽器照常處理", async () => {
    const event = await paste([new File(["x"], "notes.txt", { type: "text/plain" })]);

    expect(event.defaultPrevented).toBe(false);
    expect(toast.error).not.toHaveBeenCalled();
  });

  test("選檔與拖放都能加圖；拖進來的不是圖片會說明", async () => {
    await pick([png("a.png")]);
    const event = await drop([png("b.png"), new File(["%PDF"], "doc.pdf", { type: "application/pdf" })]);

    /* 不攔的話瀏覽器會直接開啟丟進來的檔案、離開這一頁 */
    expect(event.defaultPrevented).toBe(true);
    expect(thumbs()).toHaveLength(2);
    expect(toast.error).toHaveBeenCalledWith("FileDropzone.notAnImage");
  });

  test("最多三張：超過的不加入並提示，選檔鈕停用", async () => {
    await pick([png("1.png"), png("2.png")]);
    await paste([png("3.png"), png("4.png")]);

    expect(thumbs()).toHaveLength(3);
    expect(toast.error).toHaveBeenCalledTimes(1);
    expect(host.querySelector('button[class*="attachBtn"]').disabled).toBe(true);

    await paste([png("5.png")]);
    expect(thumbs()).toHaveLength(3);
  });

  test("移除附圖會釋放它的 object URL，名額空出來", async () => {
    await pick([png("1.png"), png("2.png"), png("3.png")]);

    await act(async () => {
      host.querySelector('button[aria-label="FeedbackForm.removeImage:2"]').click();
    });

    expect(thumbs().map((img) => img.getAttribute("src"))).toEqual(["blob:feedback-1", "blob:feedback-3"]);
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:feedback-2");
    expect(host.querySelector('button[class*="attachBtn"]').disabled).toBe(false);
  });

  test("整理失敗的那張不加入，錯誤訊息照實顯示，其他張照常", async () => {
    prepare.fn = vi.fn(async (file) => {
      if (file.name === "huge.png") throw new Error("圖片太大，縮小後仍超過 5 MB");
      return file;
    });

    await pick([png("ok.png"), png("huge.png")]);

    expect(thumbs()).toHaveLength(1);
    expect(toast.error).toHaveBeenCalledWith("圖片太大，縮小後仍超過 5 MB");
  });

  test("送出時帶類型、去掉前後空白的內容、版本與附圖；成功後清空並通知外層", async () => {
    const first = png("1.png");
    const second = png("2.png");
    await typeInto("  按鈕按了沒有反應  ");
    await pick([first, second]);

    await send();

    expect(submit).toHaveBeenCalledWith({
      category: "bug",
      content: "按鈕按了沒有反應",
      app_version: "1.2.3",
      images: [first, second],
    });
    expect(toast.success).toHaveBeenCalledWith("FeedbackForm.sent");
    expect(onSent).toHaveBeenCalledTimes(1);
    expect(textarea().value).toBe("");
    expect(thumbs()).toHaveLength(0);
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(2);
  });

  test("送出失敗保留內容與附圖，顯示後端的訊息", async () => {
    submit.mockRejectedValueOnce({ status: 400, message: "只能附 PNG、JPEG、WebP 或 GIF 圖片" });
    await typeInto("畫面整個跑版了");
    await pick([png()]);

    await send();

    expect(toast.error).toHaveBeenCalledWith("只能附 PNG、JPEG、WebP 或 GIF 圖片");
    expect(onSent).not.toHaveBeenCalled();
    expect(textarea().value).toBe("畫面整個跑版了");
    expect(thumbs()).toHaveLength(1);
    expect(submitButton().disabled).toBe(false);
  });

  test("圖片還在整理時不能送出", async () => {
    let finish;
    prepare.fn = vi.fn(() => new Promise((resolve) => { finish = resolve; }));
    await typeInto("附圖還在處理");
    const file = png();
    await pick([file]);

    expect(submitButton().disabled).toBe(true);
    await send();
    expect(submit).not.toHaveBeenCalled();

    await act(async () => finish(file));
    await flush();
    expect(submitButton().disabled).toBe(false);
    expect(thumbs()).toHaveLength(1);
  });

  test("字數在輸入框裡的右下角，打滿時變紅；送出列只剩送出鈕", async () => {
    const count = () => textarea().parentElement.querySelector('[class*="count"]');
    expect(count()).not.toBeNull();
    expect(count().textContent).toBe("0 / 2000");
    expect(host.querySelector('[class*="foot"]').textContent).not.toContain("2000");

    await typeInto("說明一下狀況");
    expect(count().textContent).toBe("6 / 2000");
    expect(count().className).not.toContain("countFull");

    await typeInto("字".repeat(2000));
    expect(count().textContent).toBe("2000 / 2000");
    expect(count().className).toContain("countFull");
  });

  test("卸載時釋放還沒送出的附圖", async () => {
    await pick([png("1.png"), png("2.png")]);

    await act(async () => root.render(null));

    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:feedback-1");
    expect(URL.revokeObjectURL).toHaveBeenCalledWith("blob:feedback-2");
  });
});
