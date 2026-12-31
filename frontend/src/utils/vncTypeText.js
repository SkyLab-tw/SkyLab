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

const nowMs = () => (typeof performance !== "undefined" && typeof performance.now === "function"
  ? performance.now()
  : Date.now());

/* 隱藏分頁的計時器會被瀏覽器限速（至少約一秒才醒一次），醒來時要依實際經過時間
   補送已經到期的字，否則長文字會退化成每秒一個字；但一次補太多會灌爆機器，
   所以不等待連續送出的字數設上限，送滿上限就放棄其餘落後量、重置節奏再等一拍，
   回到每字 delayMs 的正常速度，不繼續追趕落後。 */
const MAX_CATCH_UP_BURST = 16;

/**
 * 依序送出按鍵。每個字之間稍停一下，機器（尤其開機畫面、慢的 VM）才不會掉字；
 * signal 取消或連線斷掉就停。回傳實際送出的字數。
 *
 * 節奏以開始時刻加每字間隔算出的截止時間為準，而不是每個字都等固定時間：
 * 分頁隱藏時計時器被瀏覽器限速、醒來晚了，就把已經到期的字一次補送
 * （每輪上限 MAX_CATCH_UP_BURST 個），不然長文字會退化成每秒一個字；
 * 補送達到上限時放棄其餘落後量，把截止時間重置為現在加一個間隔再等待，
 * 避免切回可見後為了追趕落後而以每拍一輪上限的速度一直灌送。
 *
 * 機器開著 Caps Lock 時，字母的 Shift 反過來按，打出來的大小寫才會跟原文一樣。
 * 狀態來自 QEMU 的 LED 事件（noVNC 存在 _remoteCapsLock）；不知道（null）就照原樣送。
 * 每個字都重讀一次，打到一半狀態變了也跟得上。
 */
export async function typeKeystrokes(rfb, strokes, { signal, delayMs = 6, onProgress } = {}) {
  let sent = 0;
  let nextDueAt = nowMs();
  let burst = 0;
  const stopped = () => signal?.aborted || !rfb || rfb._rfbConnectionState !== "connected";
  for (const { keysym, code, shift, letter } of strokes) {
    if (stopped()) break;
    if (delayMs > 0) {
      while (!stopped() && (nowMs() < nextDueAt || burst >= MAX_CATCH_UP_BURST)) {
        if (burst >= MAX_CATCH_UP_BURST) {
          /* 落後量沒有上限：送滿一輪上限就放棄其餘落後，重置截止時間再等一拍，
             讓後面回到每字 delayMs 的正常節奏，而不是每拍再灌一輪上限的字 */
          nextDueAt = nowMs() + delayMs;
        }
        await wait(nextDueAt - nowMs());
        burst = 0;
      }
    }
    if (stopped()) break;
    const withShift = letter && rfb._remoteCapsLock === true ? !shift : shift;
    if (withShift) rfb.sendKey(SHIFT.keysym, SHIFT.code, true);
    rfb.sendKey(keysym, code, true);
    rfb.sendKey(keysym, code, false);
    if (withShift) rfb.sendKey(SHIFT.keysym, SHIFT.code, false);
    sent += 1;
    burst += 1;
    onProgress?.(sent, strokes.length);
    nextDueAt += delayMs;
  }
  return sent;
}

/** 放開機器裡可能還按著的修飾鍵（使用者按 Ctrl+Shift+V 時 noVNC 已把 Ctrl、Shift 的按下送進去） */
export function releaseModifiers(rfb, options = {}) {
  if (!rfb) return;
  const maskMeta = typeof options === "boolean" ? options : Boolean(options?.maskMeta);
  /* Mac 上按 Cmd 時 noVNC 已把 Meta（Win／Super）送進機器：只看到 Meta 按下又放開、沒有別的鍵時，
     Windows 會打開開始功能表、GNOME 會打開總覽，後面打的字就進了搜尋框。所以在 Mac 路徑先送一次
     ControlLeft 的按下與放開當遮蔽鍵，讓機器看到的是 Meta+Control，而不是單獨的 Meta */
  if (maskMeta) {
    rfb.sendKey(0xffe3, "ControlLeft", true);
    rfb.sendKey(0xffe3, "ControlLeft", false);
  }
  for (const [keysym, code] of [
    [0xffe3, "ControlLeft"], [0xffe4, "ControlRight"],
    [0xffe1, "ShiftLeft"], [0xffe2, "ShiftRight"],
    [0xffe9, "AltLeft"], [0xffea, "AltRight"],
    /* noVNC 在 Mac 上送的 MetaLeft keysym 是 Alt_L（0xffe9），不支援擴充事件時由上面的 AltLeft 放開涵蓋；
       MetaRight 在 Mac 上送的是 Super_L（0xffeb），由下面這顆涵蓋 */
    [0xffeb, "MetaLeft"], [0xffec, "MetaRight"],
  ]) {
    rfb.sendKey(keysym, code, false);
  }
}
