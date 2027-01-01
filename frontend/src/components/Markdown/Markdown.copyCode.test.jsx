// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import Markdown from "./Markdown";

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

let host, root, writeText;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  writeText = vi.fn().mockResolvedValue(undefined);
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText } });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function render(markdown) {
  await act(async () => root.render(<Markdown copyCode>{markdown}</Markdown>));
  for (let i = 0; i < 5; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
}

test("複製程式碼不帶 markdown 補上的結尾換行，貼進主控台不會立刻執行", async () => {
  await render("```bash\nls -la\n```");
  const button = host.querySelector('button[aria-label="Markdown.copyCode"]');
  expect(button).not.toBeNull();
  await act(async () => button.click());
  expect(writeText).toHaveBeenCalledWith("ls -la");
});

test("複製多行程式碼只去掉最後一個換行，內部換行保留", async () => {
  await render("```bash\nls -la\npwd\n```");
  const button = host.querySelector('button[aria-label="Markdown.copyCode"]');
  await act(async () => button.click());
  expect(writeText).toHaveBeenCalledWith("ls -la\npwd");
});
