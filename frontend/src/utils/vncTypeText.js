/**
 * 把一段文字變成 VNC 按鍵，逐字「打」進機器（控制台的貼上文字）。
 *
 * 不走 VNC 剪貼簿：那條路要 PVE Display 開 clipboard=vnc、機器裡裝 spice-vdagent，
 * 多數機器沒有。改成模擬鍵盤輸入，任何系統、BIOS 畫面都收得到；代價是只能打得出
 * 美式鍵盤上有的字（中文等要輸入法的字會略過），長文字較慢。
 *
 * QEMU 支援 Extended Key Event 時只認實體按鍵的 scancode、不看 keysym，
 * 所以每個字都要給對應的 KeyboardEvent.code，大寫與符號另外按住 Shift。
 */

const SHIFT = { keysym: 0xffe1, code: "ShiftLeft" };

const SPECIAL = {
  " ": { keysym: 0x20, code: "Space" },
  "\n": { keysym: 0xff0d, code: "Enter" },
  "\t": { keysym: 0xff09, code: "Tab" },
};

/* 美式鍵盤：[不按 Shift 的字, 按 Shift 的字, code] */
const SYMBOL_KEYS = [
  ["`", "~", "Backquote"],
  ["1", "!", "Digit1"],
  ["2", "@", "Digit2"],
  ["3", "#", "Digit3"],
  ["4", "$", "Digit4"],
  ["5", "%", "Digit5"],
  ["6", "^", "Digit6"],
  ["7", "&", "Digit7"],
  ["8", "*", "Digit8"],
  ["9", "(", "Digit9"],
  ["0", ")", "Digit0"],
  ["-", "_", "Minus"],
  ["=", "+", "Equal"],
  ["[", "{", "BracketLeft"],
  ["]", "}", "BracketRight"],
  ["\\", "|", "Backslash"],
  [";", ":", "Semicolon"],
  ["'", "\"", "Quote"],
  [",", "<", "Comma"],
  [".", ">", "Period"],
  ["/", "?", "Slash"],
];

const KEY_MAP = new Map();
for (const [plain, shifted, code] of SYMBOL_KEYS) {
  KEY_MAP.set(plain, { keysym: plain.charCodeAt(0), code, shift: false });
  KEY_MAP.set(shifted, { keysym: shifted.charCodeAt(0), code, shift: true });
}
/* 字母另外標 letter：機器開著 Caps Lock 時只有字母的 Shift 要反過來，數字與符號不受影響 */
for (let i = 0; i < 26; i += 1) {
  const lower = String.fromCharCode(97 + i);
  const upper = String.fromCharCode(65 + i);
  const code = `Key${upper}`;
  KEY_MAP.set(lower, { keysym: lower.charCodeAt(0), code, shift: false, letter: true });
  KEY_MAP.set(upper, { keysym: upper.charCodeAt(0), code, shift: true, letter: true });
}
for (const [char, key] of Object.entries(SPECIAL)) KEY_MAP.set(char, { ...key, shift: false });

/** 文字 → 按鍵序列；換行統一成 Enter，打不出來的字（中文、全形、emoji…）計入 skipped */
export function textToKeystrokes(text) {
  const strokes = [];
  let skipped = 0;
  for (const char of String(text ?? "").replace(/\r\n?/g, "\n")) {
    const key = KEY_MAP.get(char);
    if (key) strokes.push(key);
    else skipped += 1;
  }
  return { strokes, skipped };
}

const wait = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });

/**
 * 依序送出按鍵。每個字之間稍停一下，機器（尤其開機畫面、慢的 VM）才不會掉字；
 * signal 取消或連線斷掉就停。回傳實際送出的字數。
 *
 * 機器開著 Caps Lock 時，字母的 Shift 反過來按，打出來的大小寫才會跟原文一樣。
 * 狀態來自 QEMU 的 LED 事件（noVNC 存在 _remoteCapsLock）；不知道（null）就照原樣送。
 * 每個字都重讀一次，打到一半狀態變了也跟得上。
 */
export async function typeKeystrokes(rfb, strokes, { signal, delayMs = 6, onProgress } = {}) {
  let sent = 0;
  for (const { keysym, code, shift, letter } of strokes) {
    if (signal?.aborted || !rfb || rfb._rfbConnectionState !== "connected") break;
    const withShift = letter && rfb._remoteCapsLock === true ? !shift : shift;
    if (withShift) rfb.sendKey(SHIFT.keysym, SHIFT.code, true);
    rfb.sendKey(keysym, code, true);
    rfb.sendKey(keysym, code, false);
    if (withShift) rfb.sendKey(SHIFT.keysym, SHIFT.code, false);
    sent += 1;
    onProgress?.(sent, strokes.length);
    if (delayMs > 0) await wait(delayMs);
  }
  return sent;
}

/** 放開機器裡可能還按著的修飾鍵（使用者按 Ctrl+Shift+V 時 noVNC 已把 Ctrl、Shift 的按下送進去） */
export function releaseModifiers(rfb) {
  if (!rfb) return;
  for (const [keysym, code] of [
    [0xffe3, "ControlLeft"], [0xffe4, "ControlRight"],
    [0xffe1, "ShiftLeft"], [0xffe2, "ShiftRight"],
    [0xffe9, "AltLeft"], [0xffea, "AltRight"],
  ]) {
    rfb.sendKey(keysym, code, false);
  }
}
