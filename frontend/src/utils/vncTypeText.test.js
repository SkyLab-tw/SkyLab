import { expect, test, vi } from "vitest";
import { releaseModifiers, textToKeystrokes, typeKeystrokes } from "./vncTypeText";

test("maps letters, digits and symbols to US-keyboard codes with Shift where needed", () => {
  const { strokes, skipped } = textToKeystrokes("aZ1!_ ");
  expect(skipped).toBe(0);
  expect(strokes).toEqual([
    { keysym: 0x61, code: "KeyA", shift: false, letter: true },
    { keysym: 0x5a, code: "KeyZ", shift: true, letter: true },
    { keysym: 0x31, code: "Digit1", shift: false },
    { keysym: 0x21, code: "Digit1", shift: true },
    { keysym: 0x5f, code: "Minus", shift: true },
    { keysym: 0x20, code: "Space", shift: false },
  ]);
});

test("turns CRLF / CR / LF into a single Enter and keeps tabs", () => {
  const codes = textToKeystrokes("a\r\nb\rc\nd\te").strokes.map((s) => s.code);
  expect(codes).toEqual(["KeyA", "Enter", "KeyB", "Enter", "KeyC", "Enter", "KeyD", "Tab", "KeyE"]);
});

test("skips characters a keyboard can't type (Chinese, full-width, emoji)", () => {
  const { strokes, skipped } = textToKeystrokes("ls 中文，😀");
  expect(strokes.map((s) => s.code)).toEqual(["KeyL", "KeyS", "Space"]);
  expect(skipped).toBe(4);
});

function fakeRfb() {
  return { _rfbConnectionState: "connected", sendKey: vi.fn() };
}

test("wraps shifted characters in Shift down/up and reports progress", async () => {
  const rfb = fakeRfb();
  const progress = vi.fn();
  const sent = await typeKeystrokes(rfb, textToKeystrokes("aB").strokes, { delayMs: 0, onProgress: progress });
  expect(sent).toBe(2);
  expect(rfb.sendKey.mock.calls).toEqual([
    [0x61, "KeyA", true], [0x61, "KeyA", false],
    [0xffe1, "ShiftLeft", true], [0x42, "KeyB", true], [0x42, "KeyB", false], [0xffe1, "ShiftLeft", false],
  ]);
  expect(progress).toHaveBeenLastCalledWith(2, 2);
});

test("flips Shift for letters only when the machine has Caps Lock on", async () => {
  const rfb = fakeRfb();
  rfb._remoteCapsLock = true;
  await typeKeystrokes(rfb, textToKeystrokes("aB1!").strokes, { delayMs: 0 });
  expect(rfb.sendKey.mock.calls).toEqual([
    /* a：Caps Lock 開著，按 Shift 才是小寫 */
    [0xffe1, "ShiftLeft", true], [0x61, "KeyA", true], [0x61, "KeyA", false], [0xffe1, "ShiftLeft", false],
    /* B：Caps Lock 開著，不按 Shift 就是大寫 */
    [0x42, "KeyB", true], [0x42, "KeyB", false],
    /* 數字與符號不受 Caps Lock 影響 */
    [0x31, "Digit1", true], [0x31, "Digit1", false],
    [0xffe1, "ShiftLeft", true], [0x21, "Digit1", true], [0x21, "Digit1", false], [0xffe1, "ShiftLeft", false],
  ]);
});

test("stops when aborted or the connection drops", async () => {
  const rfb = fakeRfb();
  const controller = new AbortController();
  const sent = await typeKeystrokes(rfb, textToKeystrokes("abc").strokes, {
    delayMs: 0,
    signal: controller.signal,
    onProgress: (n) => { if (n === 1) controller.abort(); },
  });
  expect(sent).toBe(1);

  const dropped = fakeRfb();
  dropped._rfbConnectionState = "disconnected";
  expect(await typeKeystrokes(dropped, textToKeystrokes("abc").strokes, { delayMs: 0 })).toBe(0);
});

/* 模擬隱藏分頁的計時器限速：不管要求等多久，至少等 minMs 才醒來 */
function throttleTimers(minMs) {
  const originalSetTimeout = globalThis.setTimeout;
  const spy = vi.spyOn(globalThis, "setTimeout").mockImplementation((callback, delay, ...args) =>
    originalSetTimeout(callback, Math.max(delay ?? 0, minMs), ...args));
  return () => spy.mockRestore();
}

test("catches up characters that fell due while a throttled timer slept, instead of one per wake", async () => {
  const rfb = fakeRfb();
  const progress = vi.fn();
  const restore = throttleTimers(60);
  const promise = typeKeystrokes(rfb, textToKeystrokes("abcdefghijklmnopqrst").strokes, {
    delayMs: 10,
    onProgress: progress,
  });
  await new Promise((resolve) => globalThis.setTimeout(resolve, 130));
  const sentSoFar = progress.mock.calls.at(-1)?.[0] ?? 0;
  restore();
  /* 每 60 ms 醒一次、每字 10 ms：醒來時約有 6 個字到期要補送，舊做法每次只多送一個 */
  expect(sentSoFar).toBeGreaterThanOrEqual(6);
  expect(await promise).toBe(20);
});

test("caps a catch-up burst so a long sleep does not dump the whole remainder at once", async () => {
  const rfb = fakeRfb();
  const progress = vi.fn();
  const restore = throttleTimers(200);
  const promise = typeKeystrokes(rfb, textToKeystrokes("abcdefghijklmnopqrstuvwxyz0123456789ABCD").strokes, {
    delayMs: 6,
    onProgress: progress,
  });
  await new Promise((resolve) => globalThis.setTimeout(resolve, 350));
  const sentSoFar = progress.mock.calls.at(-1)?.[0] ?? 0;
  restore();
  /* 睡了 200 ms 已經到期約 33 個字，但第一輪補送最多 16 個加最初一個，不一次送完 */
  expect(sentSoFar).toBe(17);
  expect(await promise).toBe(40);
});

test("does not keep chasing lag after timers recover, so any 100 ms window stays near the normal pace plus one burst", async () => {
  const rfb = fakeRfb();
  const sentAt = [];
  const restore = throttleTimers(200);
  const promise = typeKeystrokes(rfb, textToKeystrokes("a".repeat(150)).strokes, {
    delayMs: 10,
    onProgress: () => sentAt.push(Date.now()),
  });
  await new Promise((resolve) => globalThis.setTimeout(resolve, 350));
  const restoredAt = Date.now();
  restore();
  expect(await promise).toBe(150);
  const afterRestore = sentAt.filter((time) => time >= restoredAt);
  expect(afterRestore.length).toBeGreaterThan(0);
  /* 每字 10 ms 的正常節奏在 100 ms 內約 10 個字；恢復後最多再多一次補送上限（16 個），
     不可像舊做法一樣每 10 ms 再灌一輪 16 個字 */
  for (let i = 0; i < afterRestore.length; i += 1) {
    const inWindow = afterRestore.filter((time) => time >= afterRestore[i] && time - afterRestore[i] < 100).length;
    expect(inWindow).toBeLessThanOrEqual(30);
  }
});

test("releaseModifiers sends key-up for Ctrl, Shift, Alt and Meta", () => {
  const rfb = fakeRfb();
  releaseModifiers(rfb);
  expect(rfb.sendKey.mock.calls.every(([, , down]) => down === false)).toBe(true);
  expect(rfb.sendKey.mock.calls.map(([, code]) => code)).toEqual(
    expect.arrayContaining(["ControlLeft", "ShiftLeft", "AltLeft", "MetaLeft", "MetaRight"]),
  );
  expect(rfb.sendKey.mock.calls).toContainEqual([0xffeb, "MetaLeft", false]);
  expect(rfb.sendKey.mock.calls).toContainEqual([0xffec, "MetaRight", false]);
});

test("releaseModifiers with maskMeta taps Control before releasing Meta, so a lone Meta release does not open the start menu", () => {
  const rfb = fakeRfb();
  releaseModifiers(rfb, { maskMeta: true });
  const calls = rfb.sendKey.mock.calls;
  const controlDown = calls.findIndex(([keysym, code, down]) => keysym === 0xffe3 && code === "ControlLeft" && down);
  const controlUp = calls.findIndex(([keysym, code, down]) => keysym === 0xffe3 && code === "ControlLeft" && !down);
  const metaUp = calls.findIndex(([keysym, code, down]) => keysym === 0xffeb && code === "MetaLeft" && !down);
  expect(controlDown).toBeGreaterThanOrEqual(0);
  expect(controlUp).toBeGreaterThan(controlDown);
  expect(metaUp).toBeGreaterThan(controlUp);
});
