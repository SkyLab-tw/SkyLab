/**
 * responseMessage.js
 * 從失敗的 fetch Response 讀出可直接顯示給使用者的錯誤訊息。
 *
 * api.js 與 auth.js 共用；獨立成檔是為了不讓 auth.js 反向 import api.js（兩者會循環相依）。
 */

/** FastAPI 422 detail 陣列的 loc 開頭是請求來源（body／query…），不是欄位 */
const LOC_SOURCE_SEGMENTS = new Set(["body", "query", "path", "header", "cookie"]);

function fieldFromLoc(loc) {
  if (!Array.isArray(loc)) return "";
  const segments = loc
    .filter((segment) => typeof segment === "string" || typeof segment === "number")
    .map(String);
  if (segments.length === 0) return "";
  const last = segments.at(-1);
  return segments.length === 1 && LOC_SOURCE_SEGMENTS.has(last) ? "" : last;
}

function validationErrorsFromDetail(detail) {
  if (!Array.isArray(detail)) return [];
  const errors = [];
  for (const item of detail) {
    if (!item || typeof item.msg !== "string") continue;
    errors.push({
      field: fieldFromLoc(item.loc),
      msg: item.msg,
      ...(typeof item.type === "string" ? { type: item.type } : {}),
    });
  }
  return errors;
}

function messageFromBody(body, status) {
  const rawMessage = body?.detail ?? body?.message;
  if (typeof rawMessage === "string") return rawMessage;
  if (Array.isArray(rawMessage)) {
    if (typeof rawMessage[0]?.msg === "string") return rawMessage[0].msg;
  } else if (rawMessage && typeof rawMessage.message === "string") {
    return rawMessage.message;
  }
  return `HTTP ${status}`;
}

/**
 * 讀出可直接顯示的錯誤訊息與 422 的逐欄位錯誤。
 * message 仍只取第一筆（既有呼叫端的呈現不變）；validationErrors 保留
 * detail 陣列每一筆的欄位（loc 最後一段）與 msg，讓頁面能指出是哪幾欄出錯，
 * 不必只看第一筆訊息。
 */
export async function readResponseError(res) {
  let message = `HTTP ${res.status}`;
  let validationErrors = [];
  try {
    const body = await res.json();
    message = messageFromBody(body, res.status);
    validationErrors = validationErrorsFromDetail(body?.detail);
  } catch {
    // 若 body 不是 JSON 就用預設訊息
  }
  return { message, validationErrors };
}

/**
 * 依序接受：字串 detail／message、FastAPI 422 的 detail 陣列（取第一筆 msg）、
 * { message } 物件；其餘（含 body 不是 JSON）一律回 `HTTP <status>`。
 * 保證回傳字串，頁面可以直接 toast 或 render。
 */
export async function readResponseMessage(res) {
  return (await readResponseError(res)).message;
}
