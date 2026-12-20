/**
 * 密碼規則裡要和後端（Python）算法一致的兩件事，各密碼規則檔共用。
 *
 * 長度：後端的 len() 與 pydantic 的 min_length／max_length 數的是字（code point）；
 * String.length 數的是 UTF-16 單元，表情符號這類字一個算兩個，前端說夠長、送出後
 * 卻被後端退回（或前端說太長、後端其實收）。
 *
 * 空白：後端是 str.isspace()。和 JS 的 \s 差在 U+001C–U+001F、U+0085（Python 算空白、
 * JS 不算）與 U+FEFF（JS 算、Python 不算），所以不用 \s，直接列出 Python 的清單。
 */

/** 以字（code point）計的長度，與 Python 的 len() 相同 */
export function codePointLength(text) {
  return [...text].length;
}

/* Python 3 的 str.isspace() 為真的全部字元，寫成字元類別的內容 */
export const PYTHON_WHITESPACE_CLASS = String.raw`\t-\r\x1c-\x20\x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000`;

const PYTHON_WHITESPACE = new RegExp(`[${PYTHON_WHITESPACE_CLASS}]`);

/** 含有後端視為空白的字元 */
export function hasWhitespace(text) {
  return PYTHON_WHITESPACE.test(text);
}
