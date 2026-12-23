import * as fc from "fast-check";
import { afterEach, describe, expect, it, vi } from "vitest";
import { RECONNECT_BASE_MS, RECONNECT_MAX_MS, connectReconnectingWebSocket } from "./reconnectingWebSocket";

let sockets = [];

/* 假的 WebSocket：記下建立的時間與網址；close() 跟瀏覽器一樣會觸發 onclose（這裡同步觸發） */
class FakeSocket {
  constructor(url) {
    this.url = url;
    this.createdAt = Date.now();
    this.closed = false;
    sockets.push(this);
  }

  close() {
    if (this.closed) return;
    this.closed = true;
    this.onclose?.({ code: 1000 });
  }
}

function setUp(randoms) {
  vi.useFakeTimers();
  sockets = [];
  let i = 0;
  vi.spyOn(Math, "random").mockImplementation(() => randoms[i++ % randoms.length]);
  vi.stubGlobal("WebSocket", FakeSocket);
}

function tearDown(stop) {
  stop?.();
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
}

afterEach(() => tearDown());

const randomsArb = fc.array(fc.double({ min: 0, max: 1, maxExcluded: true, noNaN: true }), { minLength: 1, maxLength: 8 });

describe("connectReconnectingWebSocket properties", () => {
  // Regression: fcb54de6 各頁自己寫的重連改成共用：抖動的指數退避，有上限，連上之後重新從 5 秒算
  it("waits between half and all of the capped exponential delay, and resets after a successful open", async () => {
    await fc.assert(
      fc.property(randomsArb, fc.array(fc.boolean(), { minLength: 1, maxLength: 10 }), (randoms, openedBeforeClose) => {
        setUp(randoms);
        const stop = connectReconnectingWebSocket(() => "ws://test");
        try {
          let failures = 0;
          for (const opened of openedBeforeClose) {
            const current = sockets.at(-1);
            if (opened) {
              current.onopen();
              failures = 0;
            }
            const closedAt = Date.now();
            current.onclose({ code: 1006 });
            expect(vi.getTimerCount()).toBe(1);
            vi.advanceTimersToNextTimer();
            const delay = Math.min(RECONNECT_BASE_MS * 2 ** failures, RECONNECT_MAX_MS);
            const waited = sockets.at(-1).createdAt - closedAt;
            expect(sockets.at(-1)).not.toBe(current);
            expect(waited).toBeGreaterThanOrEqual(Math.floor(delay / 2));
            expect(waited).toBeLessThanOrEqual(delay);
            failures += 1;
          }
        } finally {
          tearDown(stop);
        }
      }),
    );
  });

  // Regression: fcb54de6 重連的生命週期：舊連線的事件不能再交出去、停止後不再重連、同時只排一次重連
  it("only reports events of the live socket, never more than one pending reconnect, and nothing after stop or a policy close", async () => {
    const action = fc.oneof(
      fc.record({ type: fc.constantFrom("open", "message", "close", "policyClose", "error"), target: fc.constantFrom("current", "stale") }),
      fc.record({ type: fc.constant("advance"), ms: fc.integer({ min: 0, max: 70_000 }) }),
      fc.record({ type: fc.constant("toggleUrl") }),
      fc.record({ type: fc.constant("stop") }),
    );
    await fc.assert(
      fc.property(randomsArb, fc.boolean(), fc.array(action, { maxLength: 40 }), (randoms, retryPolicyClose, actions) => {
        setUp(randoms);
        let url = "ws://test";
        const seen = { open: [], message: [], close: [] };
        const stop = connectReconnectingWebSocket(() => url, {
          retryPolicyClose,
          onOpen: () => seen.open.push(sockets.at(-1)),
          onMessage: (event) => seen.message.push(event.data),
          onClose: (event) => seen.close.push(event.code),
        });
        const stopRef = { stop, stopped: false, policyStopped: false };
        try {
          /* 模型：目前那條連線＝最後建立、還沒收到 close 的那條 */
          const dead = new Set();
          const live = () => {
            const last = sockets.at(-1);
            return last && !dead.has(last) && !stopRef.stopped && !stopRef.policyStopped ? last : null;
          };
          for (const step of actions) {
            const before = { sockets: sockets.length, ...Object.fromEntries(Object.entries(seen).map(([k, v]) => [k, v.length])) };
            const current = live();
            const stale = sockets.find((socket) => socket !== current);
            const target = step.target === "stale" ? stale : sockets.at(-1);
            const quiet = stopRef.stopped || stopRef.policyStopped;
            switch (step.type) {
              case "open":
                target?.onopen?.();
                expect(seen.open.length - before.open).toBe(target && target === current ? 1 : 0);
                break;
              case "message":
                target?.onmessage?.({ data: sockets.indexOf(target) });
                expect(seen.message.length - before.message).toBe(target && target === current ? 1 : 0);
                break;
              case "close":
              case "policyClose": {
                const code = step.type === "close" ? 1006 : 1008;
                target?.onclose?.({ code });
                const counted = Boolean(target) && target === current;
                expect(seen.close.length - before.close).toBe(counted ? 1 : 0);
                if (target) dead.add(target);
                if (counted && code === 1008 && !retryPolicyClose) stopRef.policyStopped = true;
                break;
              }
              case "error":
                target?.onerror?.();
                expect(seen.close.length - before.close).toBe(target && target === current ? 1 : 0);
                if (target && target === current) dead.add(target);
                break;
              case "advance":
                vi.advanceTimersByTime(step.ms);
                break;
              case "toggleUrl":
                url = url ? null : "ws://test";
                break;
              case "stop":
                stopRef.stop();
                stopRef.stopped = true;
                break;
              default:
                break;
            }
            /* 停止或被政策拒絕之後：不再建立連線、不再回呼、也沒有排著的重連 */
            if (quiet || stopRef.stopped || stopRef.policyStopped) {
              expect(vi.getTimerCount()).toBe(0);
              if (quiet) {
                expect(sockets.length).toBe(before.sockets);
                expect(seen.open.length + seen.message.length + seen.close.length)
                  .toBe(before.open + before.message + before.close);
              }
            }
            expect(vi.getTimerCount()).toBeLessThanOrEqual(1);
            /* 沒有網址（token）時不會建立沒帶認證的連線 */
            expect(sockets.every((socket) => typeof socket.url === "string" && socket.url)).toBe(true);
            /* 收到的訊息都來自當時那條連線 */
            for (const data of seen.message.slice(before.message)) expect(sockets[data]).toBe(current);
          }
        } finally {
          tearDown(stopRef.stop);
        }
      }),
      { numRuns: 200 },
    );
  });
});
