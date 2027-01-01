// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const { state, i18n, toast } = vi.hoisted(() => ({
  /* fitSize 是這個瀏覽器的視窗放得下的格數；writeCallbacks 是 xterm 還沒畫完的寫入 */
  state: { term: null, termOptions: null, sockets: [], fitSize: { cols: 120, rows: 40 }, writeCallbacks: [], resizeObservers: [] },
  i18n: { t: (key) => key, i18n: { language: "zh-TW" } },
  toast: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("@xterm/xterm/css/xterm.css", () => ({}));
vi.mock("@xterm/xterm", () => ({
  Terminal: class {
    constructor(options) {
      state.termOptions = options;
      this.cols = 80;
      this.rows = 24;
      this.written = [];
      this.dataHandlers = [];
      this.resizeHandlers = [];
      this.keyHandlers = [];
      state.term = this;
    }
    loadAddon(addon) { addon.terminal = this; }
    open() {}
    attachCustomKeyEventHandler(handler) { this.keyHandlers.push(handler); }
    hasSelection() { return true; }
    getSelection() { return "selected text"; }
    focus() {}
    dispose() {}
    /* 真的 xterm 是非同步畫的：callback 要等測試放行才叫 */
    write(data, callback) {
      const text = typeof data === "string" ? data : new TextDecoder().decode(data);
      this.written.push({ text, cols: this.cols, rows: this.rows });
      if (callback) state.writeCallbacks.push(callback);
    }
    resize(cols, rows) {
      if (cols === this.cols && rows === this.rows) return;
      this.cols = cols;
      this.rows = rows;
      this.resizeHandlers.forEach((handler) => handler({ cols, rows }));
    }
    onData(handler) { this.dataHandlers.push(handler); }
    onResize(handler) { this.resizeHandlers.push(handler); }
  },
}));
vi.mock("@xterm/addon-fit", () => ({
  FitAddon: class {
    proposeDimensions() { return state.fitSize; }
    fit() { this.terminal.resize(state.fitSize.cols, state.fitSize.rows); }
  },
}));
vi.mock("@xterm/addon-web-links", () => ({ WebLinksAddon: class {} }));
vi.mock("../../../services/auth", () => ({ AuthStorage: { getAccessToken: () => "token" } }));
vi.mock("../../../services/recentMachines", () => ({ recordMachineUse: vi.fn() }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toast }));
vi.mock("../../../hooks/useConsoleKeyboard", () => ({ default: () => {}, isKeyboardLockSupported: () => false }));
vi.mock("../../../components/Modal/Modal", () => ({
  default: ({ children, ...props }) => {
    state.modalProps = props;
    return <div>{children}</div>;
  },
}));

import TerminalDialog from "./TerminalDialog";

class FakeWebSocket {
  static OPEN = 1;
  constructor(url) {
    this.url = url;
    this.readyState = FakeWebSocket.OPEN;
    this.sent = [];
    state.sockets.push(this);
  }
  send(data) { this.sent.push(data); }
  close() {}
}

/* 記住觀察的目標，讓測試可以模擬瀏覽器在元素大小改變（捲軸出現也會）時呼叫回呼 */
class FakeResizeObserver {
  constructor(callback) {
    this.callback = callback;
    this.targets = [];
    state.resizeObservers.push(this);
  }
  observe(target) { this.targets.push(target); }
  unobserve() {}
  disconnect() {}
  trigger() { this.callback([], this); }
}

let host, root;
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", FakeWebSocket);
  vi.stubGlobal("ResizeObserver", FakeResizeObserver);
  vi.stubGlobal("requestAnimationFrame", (callback) => setTimeout(callback, 16));
  state.term = null;
  state.termOptions = null;
  state.sockets = [];
  state.fitSize = { cols: 120, rows: 40 };
  state.writeCallbacks = [];
  state.resizeObservers = [];
  i18n.i18n.language = "zh-TW";
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

function binary(text) {
  return new TextEncoder().encode(text).buffer;
}

function sizeEvent(cols, rows) {
  return JSON.stringify({ type: "size", cols, rows });
}

function grid() {
  return [state.term.cols, state.term.rows];
}

/* 終端目前的格數是不是別人調的（這時畫面可能比視窗大，要能捲動） */
function sharedSize() {
  return host.querySelector("[data-shared-size]") !== null;
}

async function open() {
  await act(async () => root.render(<TerminalDialog resource={{ vmid: 105, name: "lab" }} onClose={() => {}} />));
  return state.sockets[0];
}

async function receive(socket, ...frames) {
  await act(async () => { frames.forEach((data) => socket.onmessage({ data })); });
}

async function settle(ms = 200) {
  await act(async () => {
    state.writeCallbacks.splice(0).forEach((callback) => callback());
    vi.advanceTimersByTime(ms);
  });
}

/* 連上、畫完重播、報過自己的大小之後的狀態 */
async function openConnected() {
  const socket = await open();
  await receive(socket, binary("OK"));
  await settle();
  socket.sent.length = 0;
  return socket;
}

/* 模擬被觀察元素大小改變，等待防抖之後的排版 */
async function triggerResizeObserver() {
  await act(async () => {
    state.resizeObservers.forEach((observer) => observer.trigger());
    vi.advanceTimersByTime(100);
  });
}

/* 誤點視窗旁邊不能把操作中的終端關掉：只能按標題列的 × */
it("does not close when the area beside the window is clicked", async () => {
  await open();

  expect(state.modalProps.backdropClose).toBe(false);
});

it("asks the backend for control events", async () => {
  const socket = await open();

  expect(socket.url).toContain("/ws/terminal/105?");
  expect(socket.url).toContain("events=1");
});

it("sends the interface language and reconnects when it changes", async () => {
  const socket = await open();
  expect(new URL(socket.url).searchParams.get("lang")).toBe("zh-TW");

  i18n.i18n.language = "ja";
  await act(async () => root.render(<TerminalDialog resource={{ vmid: 105, name: "lab" }} onClose={() => {}} />));

  expect(state.sockets).toHaveLength(2);
  expect(new URL(state.sockets[1].url).searchParams.get("lang")).toBe("ja");
  i18n.i18n.language = "zh-TW";
});

it("reports its own size once after connecting to a fresh session", async () => {
  const socket = await open();
  await receive(socket, binary("OK"));
  await settle();

  expect(grid()).toEqual([120, 40]);
  expect(socket.sent).toEqual(["1:120:40:"]);
});

it("does not convert line feeds, leaving newline handling to the PTY", async () => {
  await open();

  /* 全螢幕程式用單獨的 LF 往下移一列時，convertEol 會把游標拉回行首 */
  expect(state.termOptions.convertEol).toBeFalsy();
});

it("does not send terminal query replies generated while the replayed output is drawn", async () => {
  const socket = await open();
  await receive(socket, binary("OK\x1b[6nhello"));

  /* 重播還沒畫完：xterm 回答重播裡的游標位置查詢，這不是使用者輸入，不能送進容器 */
  await act(async () => { state.term.dataHandlers.forEach((handler) => handler("\x1b[1;1R")); });
  expect(socket.sent).toEqual([]);

  await settle();
  expect(socket.sent).toEqual(["1:120:40:"]);
  await act(async () => { state.term.dataHandlers.forEach((handler) => handler("a")); });
  expect(socket.sent).toEqual(["1:120:40:", "0:1:a"]);
});

it("draws the replay at the size it was printed in before taking its own size", async () => {
  const socket = await open();
  await receive(socket, sizeEvent(100, 30), binary("OKhello"));

  expect(state.term.written).toEqual([{ text: "hello", cols: 100, rows: 30 }]);
  /* 重播還沒畫完：不能換成自己的大小，也不能跟後端報大小 */
  await act(async () => { vi.advanceTimersByTime(500); });
  expect(grid()).toEqual([100, 30]);
  expect(socket.sent).toEqual([]);

  await settle();
  expect(grid()).toEqual([120, 40]);
  expect(socket.sent).toEqual(["1:120:40:"]);
  expect(sharedSize()).toBe(false);
});

it("follows another viewer's resize without echoing it back", async () => {
  const socket = await openConnected();
  await receive(socket, sizeEvent(90, 20));

  expect(grid()).toEqual([90, 20]);
  expect(socket.sent).toEqual([]);
  expect(sharedSize()).toBe(true);
});

it("takes the terminal back to its own size when typing after someone else resized", async () => {
  const socket = await openConnected();
  await receive(socket, sizeEvent(90, 20));

  await act(async () => { state.term.dataHandlers.forEach((handler) => handler("a")); });

  expect(grid()).toEqual([120, 40]);
  expect(socket.sent).toEqual(["1:120:40:", "0:1:a"]);
  expect(sharedSize()).toBe(false);
});

it("does not take over the size for terminal query replies when watching at someone else's size", async () => {
  const socket = await openConnected();
  await receive(socket, sizeEvent(90, 20));

  await act(async () => { state.term.dataHandlers.forEach((handler) => handler("\x1b[?1;2c")); });
  await act(async () => { state.term.dataHandlers.forEach((handler) => handler("\x1b[1;1R")); });

  /* 回應本身仍要送給容器（只有一個用戶端時程式還需要收到），但不能搶大小 */
  expect(socket.sent).toEqual(["0:7:\x1b[?1;2c", "0:6:\x1b[1;1R"]);
  expect(grid()).toEqual([90, 20]);
  expect(sharedSize()).toBe(true);

  await act(async () => { state.term.dataHandlers.forEach((handler) => handler("a")); });

  expect(socket.sent).toEqual(["0:7:\x1b[?1;2c", "0:6:\x1b[1;1R", "1:120:40:", "0:1:a"]);
  expect(grid()).toEqual([120, 40]);
  expect(sharedSize()).toBe(false);
});

it("keeps a shared size for other terminal query replies, including DCS and OSC responses", async () => {
  const socket = await openConnected();
  await receive(socket, sizeEvent(90, 20));

  const replies = [
    "\x1b[>0;276;0c",
    "\x1b[0n",
    "\x1b[?25;1$y",
    /* 帶修飾鍵的 F3 也是這種形狀：只略過搶大小，不丟資料 */
    "\x1b[1;2R",
    "\x1b[?1;1R",
    "\x1bP1$r0m\x1b\\",
    "\x1b]11;rgb:0000/0000/0000\x07",
    "\x1b]11;rgb:0000/0000/0000\x1b\\",
    "\x1b[?1;2c\x1b[1;1R",
  ];
  for (const reply of replies) {
    await act(async () => { state.term.dataHandlers.forEach((handler) => handler(reply)); });

    expect(socket.sent.at(-1)).toBe(`0:${new TextEncoder().encode(reply).length}:${reply}`);
    expect(socket.sent).not.toContain("1:120:40:");
    expect(grid()).toEqual([90, 20]);
    expect(sharedSize()).toBe(true);
  }

  /* 混入一般輸入就不是整段自動回應：照使用者打字處理，先換回自己的大小 */
  await act(async () => { state.term.dataHandlers.forEach((handler) => handler("\x1b[?1;2ca")); });

  expect(socket.sent.at(-2)).toBe("1:120:40:");
  expect(grid()).toEqual([120, 40]);
  expect(sharedSize()).toBe(false);
});

it("scrolls the frame back to the start once the terminal is its own size again", async () => {
  const socket = await openConnected();
  await receive(socket, sizeEvent(200, 80));
  /* 別人的畫面比視窗大時可以捲動；換回自己的大小後外框不能捲，位置留著整個終端就會歪掉 */
  const frame = host.querySelector("[data-shared-size]");
  frame.scrollTop = 300;
  frame.scrollLeft = 120;

  await act(async () => { state.term.dataHandlers.forEach((handler) => handler("a")); });

  expect([frame.scrollTop, frame.scrollLeft]).toEqual([0, 0]);
});

it("sends only the input when nobody else changed the size", async () => {
  const socket = await openConnected();

  await act(async () => { state.term.dataHandlers.forEach((handler) => handler("é")); });

  expect(socket.sent).toEqual(["0:2:é"]);
});

it("reports its own size again when its window changes after someone else resized", async () => {
  const socket = await openConnected();
  await receive(socket, sizeEvent(90, 20));
  state.fitSize = { cols: 110, rows: 35 };

  await act(async () => {
    window.dispatchEvent(new Event("resize"));
    vi.advanceTimersByTime(100);
  });

  expect(grid()).toEqual([110, 35]);
  expect(socket.sent).toEqual(["1:110:35:"]);
  expect(sharedSize()).toBe(false);
});

it("keeps a larger shared size when only the frame's scrollbar appears", async () => {
  const socket = await openConnected();
  /* 先讓尺寸觀察記住外層目前的寬高（瀏覽器剛開始觀察時就會回報一次） */
  await triggerResizeObserver();
  await receive(socket, sizeEvent(90, 20));
  expect(grid()).toEqual([90, 20]);
  expect(sharedSize()).toBe(true);

  /* 跟著別人的格數後 .terminalWrap 出現捲軸，觀察回呼又來一次，但外層寬高沒變，
     不能把大小搶回自己的 */
  await triggerResizeObserver();

  expect(grid()).toEqual([90, 20]);
  expect(socket.sent).toEqual([]);
  expect(sharedSize()).toBe(true);
});

it("takes its own size again when the outer frame really changes size", async () => {
  const socket = await openConnected();
  await triggerResizeObserver();
  await receive(socket, sizeEvent(90, 20));
  const area = host.querySelector("[data-shared-size]").parentElement;
  Object.defineProperty(area, "offsetWidth", { configurable: true, get: () => 800 });
  Object.defineProperty(area, "offsetHeight", { configurable: true, get: () => 600 });

  await triggerResizeObserver();

  expect(grid()).toEqual([120, 40]);
  expect(socket.sent).toEqual(["1:120:40:"]);
  expect(sharedSize()).toBe(false);
});

it("does not mark the size as someone else's when it already matches", async () => {
  const socket = await openConnected();
  await receive(socket, sizeEvent(120, 40));

  expect(sharedSize()).toBe(false);
});

it("ignores control frames it does not understand", async () => {
  const socket = await openConnected();
  const written = state.term.written.length;
  await receive(
    socket,
    JSON.stringify({ type: "something-new" }),
    JSON.stringify({ type: "size", cols: "wide", rows: 20 }),
    JSON.stringify({ type: "size", cols: 0, rows: 20 }),
  );

  expect(grid()).toEqual([120, 40]);
  expect(state.term.written.length).toBe(written);
  expect(socket.sent).toEqual([]);
});

/* 手冊截圖、示範影片用的假後端把終端輸出當文字框送；只有 JSON 控制事件才不算輸出 */
it("still shows output from a server that sends it as text frames", async () => {
  const socket = await open();
  await receive(socket, "OKwelcome");
  await settle();
  await receive(socket, "ls\r\n", '{"status": "ok"}\r\n');

  expect(state.term.written.map((entry) => entry.text)).toEqual(["welcome", "ls\r\n", '{"status": "ok"}\r\n']);
  expect(socket.sent).toEqual(["1:120:40:"]);
});

it("writes terminal output that arrives after connecting", async () => {
  const socket = await openConnected();
  await receive(socket, binary("ls\r\n"));

  expect(state.term.written.at(-1).text).toBe("ls\r\n");
});

/* ── 連不上、斷線：畫面上直接重新連線，不必重新整理整頁 ── */

function buttonWithText(text) {
  return [...host.querySelectorAll("button")].find((button) => button.textContent.includes(text));
}

it("offers reconnect after the connection drops, and reconnecting opens a new socket", async () => {
  const socket = await openConnected();
  await act(async () => socket.onclose({ code: 1006 }));

  expect(host.textContent).toContain("TerminalDialog.disconnectedTitle");
  expect(host.textContent).toContain("TerminalDialog.connectionLost");
  expect(host.textContent).toContain("TerminalDialog.statusDisconnected");

  await act(async () => buttonWithText("TerminalDialog.reconnect").click());

  expect(state.sockets).toHaveLength(2);
  expect(host.textContent).toContain("TerminalDialog.statusConnecting");
  await receive(state.sockets[1], binary("OK"));
  await settle();
  expect(host.textContent).toContain("TerminalDialog.statusConnected");
  expect(buttonWithText("TerminalDialog.reconnect")).toBeUndefined();
});

it("treats a socket that closes before connecting as a failed connection", async () => {
  const socket = await open();
  await act(async () => {
    socket.onerror?.({});
    socket.onclose({ code: 1006 });
  });

  expect(host.textContent).toContain("TerminalDialog.connectFailedTitle");
  expect(host.textContent).toContain("TerminalDialog.connectFailed");
  expect(buttonWithText("TerminalDialog.reconnect")).toBeDefined();
});

it("uses red icon buttons with accessible names for clear and reset", async () => {
  await openConnected();
  const clear = host.querySelector('button[aria-label="TerminalDialog.clear"]');
  const reset = host.querySelector('button[aria-label="TerminalDialog.reset"]');

  expect(clear).not.toBeNull();
  expect(reset).not.toBeNull();
  /* 清除與重設是破壞性動作：標題列要給它們紅色款，不只是有名字 */
  expect(clear.className).toMatch(/btnDanger/);
  expect(reset.className).toMatch(/btnDanger/);
  /* 標題只寫機器名稱，類型給報讀與滑過圖示 */
  expect(host.textContent).not.toContain("titlePrefix");
  expect(host.textContent).toContain("lab");
});

/* ── 複製失敗的提示：全螢幕時全站通知看不到，要畫在終端裡 ── */

async function pressCopyShortcut() {
  await act(async () => {
    state.term.keyHandlers.forEach((handler) => handler({ type: "keydown", ctrlKey: true, shiftKey: true, code: "KeyC" }));
    await Promise.resolve();
  });
}

it("shows the copy failure inside the console while fullscreen instead of a toast", async () => {
  toast.error.mockReset();
  await open();
  const originalFullscreen = document.fullscreenElement;
  const originalClipboard = navigator.clipboard;
  Object.defineProperty(document, "fullscreenElement", { value: host, configurable: true });
  Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
  try {
    await pressCopyShortcut();

    expect(host.querySelector('[data-testid="terminal-copy-notice"]')?.textContent).toContain("TerminalDialog.copyFailed");
    expect(toast.error).not.toHaveBeenCalled();

    await act(async () => { vi.advanceTimersByTime(4500); });
    expect(host.querySelector('[data-testid="terminal-copy-notice"]')).toBeNull();
  } finally {
    Object.defineProperty(document, "fullscreenElement", { value: originalFullscreen, configurable: true });
    Object.defineProperty(navigator, "clipboard", { value: originalClipboard, configurable: true });
  }
});

it("shows the copy failure inside the console while fullscreen when the clipboard write rejects", async () => {
  toast.error.mockReset();
  await open();
  const originalFullscreen = document.fullscreenElement;
  const originalClipboard = navigator.clipboard;
  Object.defineProperty(document, "fullscreenElement", { value: host, configurable: true });
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: vi.fn(() => Promise.reject(new Error("denied"))) },
    configurable: true,
  });
  try {
    await pressCopyShortcut();

    expect(host.querySelector('[data-testid="terminal-copy-notice"]')?.textContent).toContain("TerminalDialog.copyFailed");
    expect(toast.error).not.toHaveBeenCalled();
  } finally {
    Object.defineProperty(document, "fullscreenElement", { value: originalFullscreen, configurable: true });
    Object.defineProperty(navigator, "clipboard", { value: originalClipboard, configurable: true });
  }
});

it("still uses a toast for the copy failure outside fullscreen", async () => {
  toast.error.mockReset();
  await open();
  const originalClipboard = navigator.clipboard;
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText: vi.fn(() => Promise.reject(new Error("denied"))) },
    configurable: true,
  });
  try {
    await pressCopyShortcut();
  } finally {
    Object.defineProperty(navigator, "clipboard", { value: originalClipboard, configurable: true });
  }

  expect(toast.error).toHaveBeenCalledWith("TerminalDialog.copyFailed");
  expect(host.querySelector('[data-testid="terminal-copy-notice"]')).toBeNull();
});

it("copies the selection with the legacy path when the Clipboard API is unavailable", async () => {
  toast.error.mockReset();
  await open();
  const originalClipboard = navigator.clipboard;
  Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
  let valueInTextarea;
  document.execCommand = vi.fn(() => {
    valueInTextarea = document.querySelector("textarea")?.value;
    return true;
  });
  const focusTarget = document.createElement("button");
  document.body.append(focusTarget);
  focusTarget.focus();
  try {
    await pressCopyShortcut();

    expect(document.execCommand).toHaveBeenCalledWith("copy");
    expect(valueInTextarea).toBe("selected text");
    expect(document.querySelector("textarea")).toBeNull();
    expect(document.activeElement).toBe(focusTarget);
    expect(toast.error).not.toHaveBeenCalled();
    expect(host.querySelector('[data-testid="terminal-copy-notice"]')).toBeNull();
  } finally {
    Object.defineProperty(navigator, "clipboard", { value: originalClipboard, configurable: true });
    delete document.execCommand;
    focusTarget.remove();
  }
});
