import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { textToKeystrokes, typeKeystrokes } from "./vncTypeText";

/*
 * 另外照實體美式鍵盤寫一份「按哪個鍵、有沒有按 Shift 會打出什麼字」，當成機器那一端：
 * 待測程式只看得到 KeyboardEvent.code 與 Shift（QEMU 只認 scancode），打出來的字必須和原文一樣。
 */
const ROWS = [
  ["Backquote", "`~"], ["Digit1", "1!"], ["Digit2", "2@"], ["Digit3", "3#"], ["Digit4", "4$"],
  ["Digit5", "5%"], ["Digit6", "6^"], ["Digit7", "7&"], ["Digit8", "8*"], ["Digit9", "9("],
  ["Digit0", "0)"], ["Minus", "-_"], ["Equal", "=+"], ["BracketLeft", "[{"], ["BracketRight", "]}"],
  ["Backslash", "\\|"], ["Semicolon", ";:"], ["Quote", "'\""], ["Comma", ",<"], ["Period", ".>"], ["Slash", "/?"],
];
const US_LAYOUT = new Map(ROWS);
for (const letter of "ABCDEFGHIJKLMNOPQRSTUVWXYZ") US_LAYOUT.set(`Key${letter}`, `${letter.toLowerCase()}${letter}`);
const UNSHIFTABLE = { Space: " ", Enter: "\n", Tab: "\t" };
const TYPEABLE = new Set([...US_LAYOUT.values()].join("") + " \n\t");

/* 模擬機器：記住 Shift 有沒有按著、Caps Lock 開著沒，按下一般鍵就打出一個字 */
function fakeMachine(capsLock) {
  const machine = {
    typed: "",
    shiftDown: 0,
    _rfbConnectionState: "connected",
    _remoteCapsLock: capsLock,
    sendKey(keysym, code, down) {
      if (code === "ShiftLeft") {
        machine.shiftDown += down ? 1 : -1;
        return;
      }
      if (!down) return;
      if (code in UNSHIFTABLE) {
        machine.typed += UNSHIFTABLE[code];
        return;
      }
      const [plain, shifted] = US_LAYOUT.get(code);
      const letter = /^Key[A-Z]$/.test(code);
      const shift = (machine.shiftDown > 0) !== (letter && capsLock === true);
      machine.typed += shift ? shifted : plain;
    },
  };
  return machine;
}

/* 一般文字＋換行（三種寫法）＋打不出來的字（中文、全形、emoji） */
const textArb = fc.string({
  unit: fc.oneof(
    { weight: 6, arbitrary: fc.string({ minLength: 1, maxLength: 1 }) },
    { weight: 1, arbitrary: fc.constantFrom("\r\n", "\r", "\n", "\t") },
    { weight: 1, arbitrary: fc.constantFrom("中", "，", "😀", "é", "€", "\u00a0") },
  ),
  maxLength: 40,
});

const normalize = (text) => text.replace(/\r\n?/g, "\n");
const typeable = (text) => [...normalize(text)].filter((ch) => TYPEABLE.has(ch)).join("");

describe("textToKeystrokes properties", () => {
  it("keeps every typeable character, counts every other code point as skipped", async () => {
    await fc.assert(
      fc.property(fc.oneof(textArb, fc.string({ unit: "binary", maxLength: 30 })), (text) => {
        const { strokes, skipped } = textToKeystrokes(text);
        expect(strokes).toHaveLength(typeable(text).length);
        expect(strokes.length + skipped).toBe([...normalize(text)].length);
      }),
    );
  });

  it("is total for null, undefined and numbers", async () => {
    await fc.assert(
      fc.property(fc.oneof(fc.constant(null), fc.constant(undefined), fc.double()), (value) => {
        const { strokes, skipped } = textToKeystrokes(value);
        expect(skipped).toBe(0);
        expect(strokes).toHaveLength(value == null ? 0 : String(value).length);
      }),
    );
  });

  it("sends a keysym that is the character the US key with that Shift state produces", async () => {
    await fc.assert(
      fc.property(textArb, (text) => {
        for (const { keysym, code, shift } of textToKeystrokes(text).strokes) {
          if (code in UNSHIFTABLE) {
            expect(shift).toBe(false);
            continue;
          }
          const [plain, shifted] = US_LAYOUT.get(code);
          expect(String.fromCharCode(keysym)).toBe(shift ? shifted : plain);
        }
      }),
    );
  });
});

describe("typeKeystrokes properties", () => {
  it("types exactly the typeable text whatever the machine's Caps Lock state, and never leaves Shift held", async () => {
    await fc.assert(
      fc.asyncProperty(textArb, fc.constantFrom(true, false, null), async (text, capsLock) => {
        const machine = fakeMachine(capsLock);
        const { strokes } = textToKeystrokes(text);
        const sent = await typeKeystrokes(machine, strokes, { delayMs: 0 });
        expect(sent).toBe(strokes.length);
        /* Caps Lock 狀態不明（null）時照原樣送：機器其實沒開 Caps Lock 才會一致，上面的模擬就是沒開 */
        expect(machine.typed).toBe(typeable(text));
        expect(machine.shiftDown).toBe(0);
      }),
    );
  });

  it("stops after exactly the characters sent before an abort, with Shift released", async () => {
    await fc.assert(
      fc.asyncProperty(textArb, fc.nat(), fc.boolean(), async (text, stopAt, capsLock) => {
        const machine = fakeMachine(capsLock);
        const { strokes } = textToKeystrokes(text);
        const controller = new AbortController();
        const limit = strokes.length ? stopAt % (strokes.length + 1) : 0;
        if (limit === 0) controller.abort();
        const progress = [];
        const sent = await typeKeystrokes(machine, strokes, {
          delayMs: 0,
          signal: controller.signal,
          onProgress: (done, total) => {
            progress.push([done, total]);
            if (done === limit) controller.abort();
          },
        });
        expect(sent).toBe(limit);
        expect(machine.typed).toBe(typeable(text).slice(0, limit));
        expect(machine.shiftDown).toBe(0);
        expect(progress).toEqual(Array.from({ length: limit }, (_, i) => [i + 1, strokes.length]));
      }),
    );
  });
});
