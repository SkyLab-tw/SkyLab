// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import TerminalGame from "./TerminalGame";
import { createPixelI18n } from "../i18n";

let host;
let root;

function render(props = {}) {
  root = createRoot(host);
  act(() => {
    root.render(
      <I18nextProvider i18n={createPixelI18n("zh-TW")}>
        <TerminalGame {...props} />
      </I18nextProvider>,
    );
  });
}

function clickHint(cmd) {
  act(() => host.querySelector(`[data-act="cmd:${cmd}"]`).click());
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
});

afterEach(() => {
  act(() => root?.unmount());
  root = undefined;
  host.remove();
});

test("preview 與 onWin 已移除：傳入也只顯示歡迎訊息，跑過三種指令仍發 cmd 事件但不呼叫 onWin", () => {
  const onEvent = vi.fn();
  const onWin = vi.fn();
  render({ preview: true, onWin, onEvent });

  expect(host.textContent).toContain("SkyLab 容器終端機：在瀏覽器裡直接下指令");
  expect(host.textContent).not.toContain("homework/  lab-03.py");

  clickHint("whoami");
  clickHint("ls");
  clickHint("uname -a");

  expect(onEvent).toHaveBeenCalledWith("cmd", "whoami");
  expect(onEvent).toHaveBeenCalledWith("cmd", "ls");
  expect(onEvent).toHaveBeenCalledWith("cmd", "uname -a");
  expect(host.textContent).toContain("homework/  lab-03.py");
  expect(onWin).not.toHaveBeenCalled();
});
