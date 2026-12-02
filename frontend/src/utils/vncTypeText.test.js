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

test("releaseModifiers sends key-up for Ctrl, Shift and Alt", () => {
  const rfb = fakeRfb();
  releaseModifiers(rfb);
  expect(rfb.sendKey.mock.calls.every(([, , down]) => down === false)).toBe(true);
  expect(rfb.sendKey.mock.calls.map(([, code]) => code)).toEqual(
    expect.arrayContaining(["ControlLeft", "ShiftLeft", "AltLeft"]),
  );
});
