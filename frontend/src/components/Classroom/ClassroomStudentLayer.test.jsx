// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const socket = vi.hoisted(() => ({ handler: null, connected: false }));
const { getLive } = vi.hoisted(() => ({ getLive: vi.fn() }));

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../services/classroom", () => ({ ClassroomService: { getLive } }));
vi.mock("../../hooks/useClassroomSocket", () => ({
  useClassroomSocket: (handler) => {
    socket.handler = handler;
    return { connected: socket.connected };
  },
}));
vi.mock("./LiveBanner", () => ({
  default: ({ onWatch, onDismiss }) => (
    <>
      <button type="button" data-testid="banner" onClick={onWatch}>
        banner
      </button>
      <button type="button" data-testid="banner-dismiss" onClick={onDismiss}>
        dismiss
      </button>
    </>
  ),
}));
vi.mock("./ClassroomWatchDialog", () => ({
  default: ({ sessionId }) => <div data-testid="watch" data-session={sessionId} />,
}));

import ClassroomStudentLayer, { useClassroomTakeover } from "./ClassroomStudentLayer";
import { createTestQueryClient, withQueryClient } from "../../queries/testing";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

function Probe() {
  return <span data-testid="takeover">{String(useClassroomTakeover(101))}</span>;
}

let host;
let root;
let client;

beforeEach(() => {
  socket.handler = null;
  socket.connected = false;
  getLive.mockReset();
  getLive.mockResolvedValue({ session: null });
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  /* 每個測試一個 QueryClient；同一個測試裡重畫要沿用同一個，否則等於重新掛載 */
  client = createTestQueryClient();
});

afterEach(async () => {
  await act(async () => root.unmount());
  document.body.innerHTML = "";
});

const render = () =>
  act(async () =>
    root.render(withQueryClient(
      <ClassroomStudentLayer>
        <Probe />
      </ClassroomStudentLayer>,
      client,
    )),
  );
const emit = (event) => act(async () => socket.handler(event));
const q = (id) => document.querySelector(`[data-testid='${id}']`);

test("polls /classroom/live so a live_started missed by the signalling socket is recovered", async () => {
  vi.useFakeTimers();
  try {
    getLive.mockResolvedValue({ session: null });
    await render();
    expect(q("banner")).toBeNull();

    /* 班級稍後才轉成 active、信令沒推到：定期重查要把直播補回來 */
    getLive.mockResolvedValue({ session: { id: "late" } });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(q("banner")).not.toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

test("periodic re-query keeps the watched broadcast when the snapshot reports a different session", async () => {
  vi.useFakeTimers();
  try {
    /* 後端一次只回一場（最早建立的 A），信令卻先通知較新的 B */
    getLive.mockResolvedValue({ session: { id: "A" } });
    await render();
    await emit({ type: "live_started", session_id: "B" });
    await act(async () => q("banner").click());
    expect(q("watch").dataset.session).toBe("B");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(q("watch")).not.toBeNull();
    expect(q("watch").dataset.session).toBe("B");
  } finally {
    vi.useRealTimers();
  }
});

test("periodic re-query with no broadcast still closes the watch", async () => {
  vi.useFakeTimers();
  try {
    getLive.mockResolvedValue({ session: { id: "A" } });
    await render();
    await emit({ type: "live_started", session_id: "B" });
    await act(async () => q("banner").click());
    expect(q("watch").dataset.session).toBe("B");

    getLive.mockResolvedValue({ session: null });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(q("banner")).toBeNull();
    expect(q("watch")).toBeNull();
  } finally {
    vi.useRealTimers();
  }
});

test("reconnect re-query still switches to a different broadcast reported by the snapshot", async () => {
  socket.connected = true;
  await render();
  await emit({ type: "live_started", session_id: "B" });
  await act(async () => q("banner").click());
  expect(q("watch").dataset.session).toBe("B");

  socket.connected = false;
  await render();
  getLive.mockResolvedValue({ session: { id: "A" } });
  socket.connected = true;
  await render();
  expect(q("banner")).not.toBeNull();
  await act(async () => q("banner").click());
  expect(q("watch").dataset.session).toBe("A");
});

test("a stale takeover overlay is cleared when the signalling socket reconnects", async () => {
  socket.connected = true;
  await render();
  await emit({ type: "takeover_started", vmid: 101 });
  expect(q("takeover").textContent).toBe("true");

  socket.connected = false;
  await render();
  socket.connected = true;
  await render();
  expect(q("takeover").textContent).toBe("false");
});

test("on reconnect the takeover state follows taken_over_vmids when the backend reports it", async () => {
  socket.connected = true;
  await render();
  socket.connected = false;
  await render();
  getLive.mockResolvedValue({ session: null, taken_over_vmids: [101] });
  socket.connected = true;
  await render();
  expect(q("takeover").textContent).toBe("true");
});

test("live_stopped for another session keeps the current broadcast and its watch dialog", async () => {
  await render();
  await emit({ type: "live_started", session_id: "A" });
  await emit({ type: "live_started", session_id: "B" });
  await act(async () => q("banner").click());
  expect(q("watch").dataset.session).toBe("B");

  await emit({ type: "live_stopped", session_id: "A" });
  expect(q("banner")).not.toBeNull();
  expect(q("watch").dataset.session).toBe("B");
});

test("live_stopped for the current session re-queries so a still-running broadcast takes over", async () => {
  await render();
  await emit({ type: "live_started", session_id: "B" });
  getLive.mockResolvedValue({ session: { id: "A" } });
  await emit({ type: "live_stopped", session_id: "B" });
  expect(q("banner")).not.toBeNull();
  await act(async () => q("banner").click());
  expect(q("watch").dataset.session).toBe("A");
});

test("a live_started received during a re-query is not overwritten by the older snapshot", async () => {
  let resolveFirst;
  getLive.mockImplementationOnce(
    () => new Promise((resolve) => { resolveFirst = resolve; }),
  );
  await render();
  /* 重查還在途中時直播開始，事件先設好新場次 */
  await emit({ type: "live_started", session_id: "new" });
  expect(q("banner")).not.toBeNull();
  /* 重新查一次時後端已看得到這場直播 */
  getLive.mockResolvedValue({ session: { id: "new" } });
  await act(async () => resolveFirst({ session: null }));
  expect(q("banner")).not.toBeNull();
  await act(async () => q("banner").click());
  expect(q("watch").dataset.session).toBe("new");
});

test("a failed re-query keeps the broadcast set by an event instead of clearing it", async () => {
  socket.connected = true;
  await render();
  await emit({ type: "live_started", session_id: "A" });
  expect(q("banner")).not.toBeNull();

  getLive.mockRejectedValue(new Error("backend restarting"));
  socket.connected = false;
  await render();
  socket.connected = true;
  await render();
  expect(q("banner")).not.toBeNull();
});

test("reconnecting into no broadcast closes the watch, and the next broadcast does not open it by itself", async () => {
  socket.connected = true;
  await render();
  await emit({ type: "live_started", session_id: "A" });
  await act(async () => q("banner").click());
  expect(q("watch").dataset.session).toBe("A");

  /* 斷線期間直播已結束，重連重查拿到沒有直播 */
  socket.connected = false;
  await render();
  getLive.mockResolvedValue({ session: null });
  socket.connected = true;
  await render();
  expect(q("watch")).toBeNull();

  /* 之後開始新直播時只顯示橫幅，學生按觀看才開視窗 */
  await emit({ type: "live_started", session_id: "B" });
  expect(q("banner")).not.toBeNull();
  expect(q("watch")).toBeNull();
  await act(async () => q("banner").click());
  expect(q("watch").dataset.session).toBe("B");
});

test("dismissing the banner for one broadcast does not hide the banner for the next one", async () => {
  await render();
  await emit({ type: "live_started", session_id: "A" });
  await act(async () => q("banner-dismiss").click());
  expect(q("banner")).toBeNull();

  getLive.mockResolvedValue({ session: { id: "B" } });
  await emit({ type: "live_stopped", session_id: "A" });
  expect(q("banner")).not.toBeNull();
  await act(async () => q("banner").click());
  expect(q("watch").dataset.session).toBe("B");
});
