// @vitest-environment happy-dom
import { act, forwardRef, useEffect, useImperativeHandle } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const { setControl, confirmMock } = vi.hoisted(() => ({ setControl: vi.fn(), confirmMock: vi.fn() }));
const fake = vi.hoisted(() => ({ autoConnect: true, props: null }));
const i18nState = vi.hoisted(() => ({ language: "zh-TW" }));

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key) => key, i18n: i18nState }),
}));
vi.mock("../../services/classroom", () => ({ ClassroomService: { setControl } }));
vi.mock("../ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => confirmMock }));
vi.mock("../../services/auth", () => ({ AuthStorage: { getAccessToken: () => "tok" } }));
vi.mock("../../utils/wsUrl", () => ({ wsBaseUrl: () => "ws://test" }));
vi.mock("../../hooks/useToast", () => ({ useToast: () => ({ error: vi.fn(), success: vi.fn() }) }));
vi.mock("../NoVncScreen/NoVncScreen", () => ({
  default: forwardRef(function FakeVnc(props, ref) {
    fake.props = props;
    const { onConnect, onDisconnect } = props;
    useImperativeHandle(ref, () => ({ disconnect: () => {} }));
    /* 只在掛載時連一次：onConnect 每次 render 都是新函式，依它當依賴會在斷線後立刻重連 */
    useEffect(() => {
      if (fake.autoConnect) onConnect?.();
    }, []);
    return (
      <div data-testid="vnc">
        <button type="button" data-testid="simulate-connect" onClick={() => onConnect?.()}>
          simulate-connect
        </button>
        <button type="button" data-testid="simulate-disconnect" onClick={() => onDisconnect?.()}>
          simulate-disconnect
        </button>
      </div>
    );
  }),
}));

import ClassroomWatchDialog from "./ClassroomWatchDialog";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  setControl.mockReset();
  setControl.mockResolvedValue({});
  confirmMock.mockReset();
  confirmMock.mockResolvedValue(true);
  fake.autoConnect = true;
  fake.props = null;
  i18nState.language = "zh-TW";
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  document.body.innerHTML = "";
});

function findButton(text) {
  return [...document.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

test("sends the interface language and rebuilds the connection when it changes", async () => {
  await act(async () =>
    root.render(<ClassroomWatchDialog sessionId="s1" onClose={() => {}} />),
  );
  expect(new URL(fake.props.url).searchParams.get("lang")).toBe("zh-TW");

  i18nState.language = "en";
  await act(async () =>
    root.render(<ClassroomWatchDialog sessionId="s1" onClose={() => {}} />),
  );
  expect(new URL(fake.props.url).searchParams.get("lang")).toBe("en");
});

test("unmounting while holding control releases it so the student's console is unlocked", async () => {
  await act(async () =>
    root.render(<ClassroomWatchDialog sessionId="s1" canControl onClose={() => {}} />),
  );
  await act(async () => findButton("ClassroomWatchDialog.takeControl").click());
  expect(setControl).toHaveBeenCalledWith("s1", "take");

  await act(async () => root.unmount());
  expect(setControl).toHaveBeenLastCalledWith("s1", "release");
  root = createRoot(host);
});

test("closing through the dialog releases once, and the later unmount does not release again", async () => {
  vi.useFakeTimers();
  try {
    const onClose = vi.fn();
    await act(async () =>
      root.render(<ClassroomWatchDialog sessionId="s1" canControl onClose={onClose} />),
    );
    await act(async () => findButton("ClassroomWatchDialog.takeControl").click());
    await act(async () =>
      document.querySelector("[aria-label='ClassroomWatchDialog.closeTitle']").click(),
    );
    await act(async () => vi.advanceTimersByTime(200));
    expect(onClose).toHaveBeenCalled();

    await act(async () => root.unmount());
    root = createRoot(host);
    const releases = setControl.mock.calls.filter(([, action]) => action === "release");
    expect(releases).toHaveLength(1);
  } finally {
    vi.useRealTimers();
  }
});

test("unmounting without having taken control sends no release", async () => {
  await act(async () =>
    root.render(<ClassroomWatchDialog sessionId="s1" canControl onClose={() => {}} />),
  );
  await act(async () => root.unmount());
  root = createRoot(host);
  expect(setControl).not.toHaveBeenCalled();
});

test("dropping after connecting shows disconnected and reconnecting restores the stream", async () => {
  await act(async () =>
    root.render(<ClassroomWatchDialog sessionId="s1" onClose={() => {}} />),
  );
  expect(document.body.textContent).toContain("ClassroomWatchDialog.statusConnected");

  await act(async () =>
    document.querySelector("[data-testid='simulate-disconnect']").click(),
  );
  expect(document.body.textContent).toContain("ClassroomWatchDialog.statusDisconnected");
  expect(document.body.textContent).toContain("ClassroomWatchDialog.disconnectedTitle");
  expect(findButton("ClassroomWatchDialog.reconnect")).toBeDefined();

  await act(async () => findButton("ClassroomWatchDialog.reconnect").click());
  expect(document.body.textContent).toContain("ClassroomWatchDialog.statusConnected");
});

test("dropping before ever connecting shows an error instead of spinning forever", async () => {
  fake.autoConnect = false;
  await act(async () =>
    root.render(<ClassroomWatchDialog sessionId="s1" onClose={() => {}} />),
  );
  await act(async () =>
    document.querySelector("[data-testid='simulate-disconnect']").click(),
  );
  expect(document.body.textContent).toContain("ClassroomWatchDialog.statusError");
  expect(document.body.textContent).toContain("ClassroomWatchDialog.connectFailedTitle");
  expect(document.body.textContent).not.toContain("ClassroomWatchDialog.statusConnecting");
});

test("dropping clears the taken-over display", async () => {
  await act(async () =>
    root.render(<ClassroomWatchDialog sessionId="s1" canControl onClose={() => {}} />),
  );
  await act(async () => findButton("ClassroomWatchDialog.takeControl").click());
  expect(document.body.textContent).toContain("ClassroomWatchDialog.statusTakenOverSuffix");

  await act(async () =>
    document.querySelector("[data-testid='simulate-disconnect']").click(),
  );
  expect(document.body.textContent).not.toContain("ClassroomWatchDialog.statusTakenOverSuffix");
  expect(findButton("ClassroomWatchDialog.takeControl")).toBeDefined();
});

test("opening a session already controlled by me starts in the taken-over state", async () => {
  await act(async () =>
    root.render(<ClassroomWatchDialog sessionId="s1" canControl controllerUserId="u1" currentUserId="u1" onClose={() => {}} />),
  );
  expect(document.body.textContent).toContain("ClassroomWatchDialog.statusTakenOverSuffix");
  expect(findButton("ClassroomWatchDialog.releaseControl")).toBeDefined();
  expect(findButton("ClassroomWatchDialog.takeControl")).toBeUndefined();

  await act(async () => findButton("ClassroomWatchDialog.releaseControl").click());
  expect(setControl).toHaveBeenCalledWith("s1", "release");
  expect(confirmMock).not.toHaveBeenCalled();
});

test("taking over from someone else asks first, and cancelling sends nothing", async () => {
  confirmMock.mockResolvedValue(false);
  await act(async () =>
    root.render(<ClassroomWatchDialog sessionId="s1" canControl controllerUserId="other" currentUserId="me" onClose={() => {}} />),
  );
  expect(document.body.textContent).not.toContain("ClassroomWatchDialog.statusTakenOverSuffix");
  expect(findButton("ClassroomWatchDialog.takeControl")).toBeDefined();

  await act(async () => findButton("ClassroomWatchDialog.takeControl").click());
  expect(confirmMock).toHaveBeenCalledTimes(1);
  expect(confirmMock.mock.calls[0][0].title).toBe("ClassroomWatchDialog.takeoverConfirmTitle");
  expect(setControl).not.toHaveBeenCalled();

  confirmMock.mockResolvedValue(true);
  await act(async () => findButton("ClassroomWatchDialog.takeControl").click());
  expect(setControl).toHaveBeenCalledWith("s1", "take");
  expect(document.body.textContent).toContain("ClassroomWatchDialog.statusTakenOverSuffix");
});
