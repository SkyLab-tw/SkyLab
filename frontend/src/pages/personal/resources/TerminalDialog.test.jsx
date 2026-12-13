// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const { state, i18n, toast } = vi.hoisted(() => ({
  /* fitSize 是這個瀏覽器的視窗放得下的格數；writeCallbacks 是 xterm 還沒畫完的寫入 */
  state: { term: null, sockets: [], fitSize: { cols: 120, rows: 40 }, writeCallbacks: [] },
  i18n: { t: (key) => key, i18n: { language: "zh-TW" } },
  toast: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("@xterm/xterm/css/xterm.css", () => ({}));
vi.mock("@xterm/xterm", () => ({
  Terminal: class {
    constructor() {
      this.cols = 80;
      this.rows = 24;
      this.written = [];
      this.dataHandlers = [];
      this.resizeHandlers = [];
      state.term = this;
    }
    loadAddon(addon) { addon.terminal = this; }
    open() {}
    attachCustomKeyEventHandler() {}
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

let host, root;
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  vi.stubGlobal("WebSocket", FakeWebSocket);
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.stubGlobal("requestAnimationFrame", (callback) => setTimeout(callback, 16));
  state.term = null;
  state.sockets = [];
  state.fitSize = { cols: 120, rows: 40 };
  state.writeCallbacks = [];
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

it("reports its own size once after connecting to a fresh session", async () => {
  const socket = await open();
  await receive(socket, binary("OK"));
  await settle();

  expect(grid()).toEqual([120, 40]);
  expect(socket.sent).toEqual(["1:120:40:"]);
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

it("uses neutral icon buttons with accessible names for clear and reset", async () => {
  await openConnected();
  const clear = host.querySelector('button[aria-label="TerminalDialog.clear"]');
  const reset = host.querySelector('button[aria-label="TerminalDialog.reset"]');

  expect(clear).not.toBeNull();
  expect(reset).not.toBeNull();
  /* 標題只寫機器名稱，類型給報讀與滑過圖示 */
  expect(host.textContent).not.toContain("titlePrefix");
  expect(host.textContent).toContain("lab");
});
