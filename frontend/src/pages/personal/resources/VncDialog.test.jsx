// @vitest-environment happy-dom
import { act, forwardRef, useEffect, useImperativeHandle, useRef } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const { service, i18n, vnc, toast } = vi.hoisted(() => ({
  service: { getConsole: vi.fn() },
  i18n: { t: (key) => key, i18n: { language: "zh-TW" } },
  vnc: { focus: vi.fn(), props: null, rfb: null, autoConnect: true },
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("../../../components/NoVncScreen/NoVncScreen", () => ({
  default: forwardRef(function FakeVnc(props, ref) {
    vnc.props = props;
    useImperativeHandle(ref, () => ({ focus: vnc.focus, sendCtrlAltDel: () => {}, get rfb() { return vnc.rfb; } }));
    /* 真的 NoVncScreen 只在連上時叫一次 onConnect，之後 re-render 不會再叫 */
    const onConnectRef = useRef(props.onConnect);
    useEffect(() => {
      if (vnc.autoConnect) onConnectRef.current?.();
    }, []);
    return <div data-testid="vnc-screen" />;
  }),
}));
vi.mock("../../../services/resources", () => ({ ResourcesService: service }));
vi.mock("../../../services/auth", () => ({ AuthStorage: { getAccessToken: () => "token" } }));
vi.mock("../../../services/recentMachines", () => ({ recordMachineUse: vi.fn() }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1" } }) }));
vi.mock("../../../components/Classroom/ClassroomStudentLayer", () => ({ useClassroomTakeover: () => false }));
vi.mock("../../../components/Classroom/TakeoverOverlay", () => ({ default: () => null }));
vi.mock("../../../components/Modal/Modal", () => ({ default: ({ children }) => <div>{children}</div> }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toast }));

import VncDialog from "./VncDialog";

let host, root;
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  vnc.focus.mockReset();
  vnc.props = null;
  vnc.autoConnect = true;
  vnc.rfb = { _rfbConnectionState: "connected", sendKey: vi.fn() };
  Object.values(toast).forEach((fn) => fn.mockReset());
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
});

async function renderConnected(consoleInfo = { ticket: "PVEVNC:abc", port: "5900" }) {
  service.getConsole.mockResolvedValue(consoleInfo);
  await act(async () => root.render(<VncDialog resource={{ vmid: 105, name: "lab" }} onClose={() => {}} />));
}

function ctrlAltDelButton() {
  return host.querySelector('button[title="Ctrl+Alt+Del"]');
}

it("clears the timeout banner when a slow console request finally succeeds", async () => {
  let resolveConsole;
  service.getConsole.mockReturnValue(new Promise((resolve) => { resolveConsole = resolve; }));
  await act(async () => root.render(<VncDialog resource={{ vmid: 105, name: "lab" }} onClose={() => {}} />));

  await act(async () => { vi.advanceTimersByTime(16_000); });
  expect(host.textContent).toContain("VncDialog.timeoutError");

  await act(async () => { resolveConsole({ ticket: "PVEVNC:abc", port: "5900" }); });
  expect(host.querySelector('[data-testid="vnc-screen"]')).not.toBeNull();
  expect(host.textContent).not.toContain("VncDialog.timeoutError");
});

it("keeps the screen focused when a toolbar button is pressed with the mouse", async () => {
  await renderConnected();
  const mousedown = new MouseEvent("mousedown", { bubbles: true, cancelable: true });
  await act(async () => ctrlAltDelButton().dispatchEvent(mousedown));
  expect(mousedown.defaultPrevented).toBe(true);
});

it("focuses the remote screen as soon as it connects so typing works without moving the mouse", async () => {
  await renderConnected();
  expect(vnc.focus).toHaveBeenCalled();
  /* NoVncScreen 預設點畫面就取得焦點，對話框不能把它關掉 */
  expect(vnc.props.focusOnClick).not.toBe(false);
});

function keydown(target, init) {
  const event = new KeyboardEvent("keydown", { bubbles: true, cancelable: true, ...init });
  target.dispatchEvent(event);
  return event;
}

it("keeps browser shortcuts away from the remote screen", async () => {
  await renderConnected();
  expect(keydown(host.querySelector('[data-testid="vnc-screen"]'), { key: "f", code: "KeyF", ctrlKey: true }).defaultPrevented).toBe(true);
});

/* ── 貼上文字（模擬鍵入） ── */

function pasteEvent(text) {
  const event = new Event("paste", { bubbles: true, cancelable: true });
  event.clipboardData = { getData: (type) => (type === "text/plain" ? text : "") };
  return event;
}

function typedCodes() {
  return vnc.rfb.sendKey.mock.calls.filter(([, , down]) => down).map(([, code]) => code);
}

it("Ctrl+Shift+V hands the paste to a hidden box instead of the machine, then types the text", async () => {
  await renderConnected();
  const screen = host.querySelector('[data-testid="vnc-screen"]');
  const catcher = host.querySelector('[data-testid="vnc-paste-catcher"]');

  const press = keydown(screen, { key: "V", code: "KeyV", ctrlKey: true, shiftKey: true });
  /* 不擋預設動作，瀏覽器才會觸發貼上；焦點借給接收框 */
  expect(press.defaultPrevented).toBe(false);
  expect(document.activeElement).toBe(catcher);

  const paste = pasteEvent("ls -A\n中");
  await act(async () => catcher.dispatchEvent(paste));
  expect(paste.defaultPrevented).toBe(true);
  expect(vnc.focus).toHaveBeenCalled();

  /* 按著 Ctrl／Shift 就一直等，不會逾時就開始打 */
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(typedCodes()).toEqual([]);
  /* 先放開 Ctrl、還按著 Shift：繼續等 */
  await act(async () => window.dispatchEvent(new KeyboardEvent("keyup", { key: "Control", code: "ControlLeft", shiftKey: true })));
  await act(async () => { await vi.advanceTimersByTimeAsync(200); });
  expect(typedCodes()).toEqual([]);
  await act(async () => window.dispatchEvent(new KeyboardEvent("keyup", { key: "Shift", code: "ShiftLeft" })));
  await act(async () => { await vi.advanceTimersByTimeAsync(200); });

  expect(typedCodes()).toEqual(["KeyL", "KeyS", "Space", "Minus", "ShiftLeft", "KeyA", "Enter"]);
  expect(toast.warning).toHaveBeenCalledWith("VncDialog.pasteSkipped");
  /* 第一次貼上提醒切英文輸入法 */
  expect(toast.info).toHaveBeenCalledWith("VncDialog.pasteImeTip");
});

it("keeps the user's own key presses out of the machine while it is typing", async () => {
  await renderConnected();
  const screen = host.querySelector('[data-testid="vnc-screen"]');
  const catcher = host.querySelector('[data-testid="vnc-paste-catcher"]');
  const reachedScreen = vi.fn();
  screen.addEventListener("keydown", reachedScreen);

  await act(async () => catcher.dispatchEvent(pasteEvent("a".repeat(50))));
  await act(async () => { await vi.advanceTimersByTimeAsync(30); });
  const press = keydown(screen, { key: "x", code: "KeyX" });
  expect(press.defaultPrevented).toBe(true);
  expect(reachedScreen).not.toHaveBeenCalled();

  /* 打完之後恢復正常 */
  await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
  keydown(screen, { key: "x", code: "KeyX" });
  expect(reachedScreen).toHaveBeenCalledTimes(1);
});

it("shows typing progress on the toolbar button and stops when it is clicked", async () => {
  await renderConnected();
  const catcher = host.querySelector('[data-testid="vnc-paste-catcher"]');
  await act(async () => catcher.dispatchEvent(pasteEvent("a".repeat(50))));
  await act(async () => { await vi.advanceTimersByTimeAsync(60); });

  const button = host.querySelector('[data-testid="vnc-paste-text"]');
  expect(button.textContent).toContain("VncDialog.pasteTyping");
  const typedSoFar = typedCodes().length;
  expect(typedSoFar).toBeGreaterThan(0);
  expect(typedSoFar).toBeLessThan(50);

  await act(async () => button.click());
  await act(async () => { await vi.advanceTimersByTimeAsync(1000); });
  expect(typedCodes().length).toBeLessThanOrEqual(typedSoFar + 1);
  expect(button.textContent).toContain("VncDialog.pasteText");
});

it("tells the user to use the shortcut when the browser can't read the clipboard", async () => {
  await renderConnected();
  const original = navigator.clipboard;
  Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
  try {
    await act(async () => host.querySelector('[data-testid="vnc-paste-text"]').click());
  } finally {
    Object.defineProperty(navigator, "clipboard", { value: original, configurable: true });
  }
  expect(toast.info).toHaveBeenCalledWith("VncDialog.pasteUseShortcut");
  expect(typedCodes()).toEqual([]);
});

it("warns instead of typing when nothing on the clipboard can be typed", async () => {
  await renderConnected();
  const catcher = host.querySelector('[data-testid="vnc-paste-catcher"]');
  await act(async () => catcher.dispatchEvent(pasteEvent("中文")));
  expect(toast.warning).toHaveBeenCalledWith("VncDialog.pasteUnsupported");
  expect(typedCodes()).toEqual([]);
});

/* ── 連不上、斷線：跟終端機同一套置中說明，帶重新連線 ── */

function buttonWithText(text) {
  return [...host.querySelectorAll("button")].find((button) => button.textContent.includes(text));
}

it("shows a lost-connection notice with reconnect when the screen drops after connecting", async () => {
  await renderConnected();
  expect(host.textContent).toContain("VncDialog.statusConnected");

  await act(async () => vnc.props.onDisconnect());

  expect(host.textContent).toContain("VncDialog.statusDisconnected");
  expect(host.textContent).toContain("VncDialog.disconnectedTitle");
  expect(ctrlAltDelButton()).toBeNull();

  service.getConsole.mockClear();
  await act(async () => buttonWithText("VncDialog.reconnect").click());
  await act(async () => {});

  /* 票證只能用一次：重新拿連線資訊、重建畫面 */
  expect(service.getConsole).toHaveBeenCalledTimes(1);
  expect(host.textContent).toContain("VncDialog.statusConnected");
  expect(buttonWithText("VncDialog.reconnect")).toBeUndefined();
});

it("treats a drop before ever connecting as a failed connection", async () => {
  vnc.autoConnect = false;
  await renderConnected();
  expect(host.textContent).toContain("VncDialog.connecting");

  await act(async () => vnc.props.onDisconnect());

  expect(host.textContent).toContain("VncDialog.connectFailedTitle");
  expect(host.textContent).toContain("VncDialog.connectFailed");
  expect(buttonWithText("VncDialog.reconnect")).toBeDefined();
});

it("offers reconnect when the console information can't be fetched", async () => {
  service.getConsole.mockRejectedValue(new Error("boom"));
  await act(async () => root.render(<VncDialog resource={{ vmid: 105, name: "lab" }} onClose={() => {}} />));

  expect(host.textContent).toContain("VncDialog.connectFailedTitle");
  expect(host.textContent).toContain("boom");

  service.getConsole.mockResolvedValue({ ticket: "PVEVNC:abc", port: "5900" });
  await act(async () => buttonWithText("VncDialog.reconnect").click());
  await act(async () => {});
  expect(host.querySelector('[data-testid="vnc-screen"]')).not.toBeNull();
});
