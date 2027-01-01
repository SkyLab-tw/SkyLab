/**
 * api.js
 * 統一的 API 請求入口。
 * - 自動帶入 Authorization header
 * - 401 時自動用 refresh token 續期並重試一次，只有憑證明確失效才強制登出
 * - 統一錯誤格式：失敗時 throw { status, message }
 *
 * 使用方式：
 *   import { apiGet, apiPost } from "@/services/api";
 *   const user = await apiGet("/api/v1/users/me");
 */

import { AuthStorage } from "./auth";
import i18n from "../i18n";
import {
  BLOB_REQUEST_TIMEOUT_MS,
  DEFAULT_REQUEST_TIMEOUT_MS,
  LOGIN_REQUEST_TIMEOUT_MS,
  fetchWithTimeout,
  networkError,
  readJsonBody,
  requestTimeoutError,
} from "./fetchWithTimeout";
import { readResponseError, readResponseMessage } from "./responseMessage";
import { EVENT_STREAM_IDLE_TIMEOUT_MS, readEventStream } from "./eventStream";

const BASE_URL = import.meta.env.VITE_API_URL ?? "";
const REFRESH_PATH = "/api/v1/login/refresh-token";
const MAX_AUTH_RETRIES = 1;
/** 讀錯誤 body 時至少保留的時間；總時間仍有上限（見 withErrorBodyTimeout） */
const ERROR_BODY_MIN_MS = 3_000;

/** 進行中的 refresh 請求；同一個 refresh token 的多個 401 共用一次請求。 */
let refreshPromise = null;

/**
 * 用 refresh token 換一組新的 access + refresh token。
 * 暫時性錯誤不會清除 token；呼叫端只有在 kind=invalid 時才可登出。
 * @returns {Promise<{kind: "refreshed"|"invalid"|"unavailable"|"superseded", [key: string]: any}>}
 */
export function refreshTokens() {
  const snapshot = AuthStorage.getSnapshot();
  if (!snapshot.refreshToken) {
    return Promise.resolve({ kind: "invalid", reason: "missing", snapshot });
  }

  if (
    refreshPromise?.sessionId === snapshot.sessionId
    && refreshPromise.refreshToken === snapshot.refreshToken
  ) {
    return refreshPromise.promise;
  }

  const promise = doRefresh(snapshot).finally(() => {
    if (refreshPromise?.promise === promise) refreshPromise = null;
  });
  refreshPromise = {
    sessionId: snapshot.sessionId,
    refreshToken: snapshot.refreshToken,
    promise,
  };
  return promise;
}

async function doRefresh(snapshot) {
  const timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS;
  const startedAt = Date.now();
  let res;
  try {
    res = await fetchWithTimeout(
      `${BASE_URL}${REFRESH_PATH}`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ refresh_token: snapshot.refreshToken }),
      },
      timeoutMs,
    );
  } catch (error) {
    if (!AuthStorage.matchesSnapshot(snapshot)) {
      return { kind: "superseded", snapshot };
    }
    return {
      kind: "unavailable",
      status: error?.status ?? 0,
      message: error?.message,
      error,
      snapshot,
    };
  }

  if (!AuthStorage.matchesSnapshot(snapshot)) {
    return { kind: "superseded", snapshot };
  }
  if (res.status === 401) {
    return { kind: "invalid", reason: "rejected", status: 401, snapshot };
  }
  if (!res.ok) {
    let message;
    try {
      message = await withErrorBodyTimeout(readResponseMessage(res), startedAt, timeoutMs);
    } catch (error) {
      if (error?.timeout) {
        return {
          kind: "unavailable",
          status: 408,
          message: error.message,
          error,
          snapshot,
        };
      }
      throw error;
    }
    return {
      kind: "unavailable",
      status: res.status,
      message,
      snapshot,
    };
  }

  let tokens;
  try {
    tokens = await withBodyTimeout(res.json(), startedAt, timeoutMs);
  } catch (error) {
    if (error?.timeout) {
      return {
        kind: "unavailable",
        status: 408,
        message: error.message,
        error,
        snapshot,
      };
    }
    return {
      kind: "unavailable",
      status: 502,
      message: "Refresh response was not valid JSON",
      error,
      snapshot,
    };
  }
  if (!tokens?.access_token || !tokens?.refresh_token) {
    return {
      kind: "unavailable",
      status: 502,
      message: "Refresh response did not contain a complete token pair",
      snapshot,
    };
  }

  try {
    if (!AuthStorage.setTokensIfCurrent(snapshot, tokens)) {
      return { kind: "superseded", snapshot };
    }
  } catch (error) {
    return { kind: "unavailable", status: 0, error, snapshot };
  }
  return { kind: "refreshed", snapshot };
}

/** 建立共用 headers（每次重建，重試時才會帶到新 token） */
function buildHeaders(extra = {}, isFormData = false, accessToken = AuthStorage.getAccessToken()) {
  // FormData 由瀏覽器自動帶 multipart boundary，不能手動設 Content-Type
  const headers = isFormData
    ? { ...extra }
    : { "Content-Type": "application/json", ...extra };
  if (accessToken) headers["Authorization"] = `Bearer ${accessToken}`;
  // 讓後端依目前介面語言回傳對應語系的錯誤訊息
  headers["Accept-Language"] = i18n.language ?? "zh-TW";
  return headers;
}

function invalidateCurrentSession(snapshot) {
  if (!snapshot?.accessToken && !snapshot?.refreshToken) return false;
  if (!AuthStorage.clearTokensIfCurrent(snapshot)) return false;
  window.dispatchEvent(new Event("auth:unauthorized"));
  return true;
}

function authRecoveryError(outcome) {
  return {
    status: outcome.status ?? 0,
    message: outcome.message ?? i18n.t("api.authRecoveryMessage", { ns: "services" }),
    authUnavailable: true,
    retryable: true,
  };
}

function assertResponseSession(snapshot) {
  if (
    snapshot.accessToken
    && (!AuthStorage.isSameSession(snapshot) || !AuthStorage.isLoggedIn())
  ) {
    throw {
      status: 409,
      message: i18n.t("api.sessionChangedIgnored", { ns: "services" }),
      sessionChanged: true,
      unknownOutcome: true,
      retryable: false,
    };
  }
}

async function recoverUnauthorized({ requestSnapshot, authRetryCount, retry }) {
  // 只有發出請求的 session 仍登入時才重試；session generation 不同代表已登出
  // 或切換帳號，不可重播舊 POST/DELETE。
  const retryIfSameSession = async () => (
    AuthStorage.isSameSession(requestSnapshot) && AuthStorage.isLoggedIn()
      ? { recovered: true, value: await retry() }
      : { recovered: false, authExpired: false }
  );

  if (!AuthStorage.matchesSnapshot(requestSnapshot)) {
    // 同一 session 的另一請求可能剛完成 token 輪替；可安全用新 token 重試。
    if (authRetryCount < MAX_AUTH_RETRIES) return retryIfSameSession();
    return { recovered: false, authExpired: false };
  }

  if (authRetryCount < MAX_AUTH_RETRIES) {
    const outcome = await refreshTokens();
    if (outcome.kind === "refreshed" || outcome.kind === "superseded") {
      return retryIfSameSession();
    }
    if (outcome.kind === "unavailable") throw authRecoveryError(outcome);

    // invalid：refresh 已明確拒絕，token 失效。清掉時即使沒清到（已被並行
    // 請求清過、或別處已換上新 token），只要同一 session 還登入才重試；
    // 否則一定要回 authExpired，不能讓這個 401 失去失效資訊。
    if (!invalidateCurrentSession(outcome.snapshot)) {
      if (AuthStorage.isSameSession(requestSnapshot) && AuthStorage.isLoggedIn()) {
        return retryIfSameSession();
      }
      return { recovered: false, authExpired: true };
    }
    return { recovered: false, authExpired: true };
  }

  // 已重試過仍 401：失效的 token 要清掉；即使清不到（例如送出時就沒有
  // token），這個 401 仍是憑證失效，要帶 authExpired。
  invalidateCurrentSession(requestSnapshot);
  return { recovered: false, authExpired: true };
}

/** 一般 JSON 回應（204 No Content 不會有 body） */
const JSON_RESPONSE = {
  defaultTimeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
  bodyTimeout: true,
  readBody: (res) => (res.status === 204 ? null : readJsonBody(res)),
};

/** 檔案下載：回傳 Blob。等標頭用 timeoutMs；讀 body 改看閒置逾時（見 readBlobBody），
 * 匯出卡住時仍會拋 408，按鈕不會永遠停在「匯出中」 */
const BLOB_RESPONSE = {
  defaultTimeoutMs: BLOB_REQUEST_TIMEOUT_MS,
  idleBody: true,
  readBody: (res, _requestSnapshot, context) => readBlobBody(res, context),
};

/* fetchWithTimeout 只管到收到回應標頭為止；讀 body 還要剩下時間，
   否則標頭回來後網路無聲中斷，res.json() 會一直等下去。
   剩下的時間從請求開始算，逾時就丟 408；timeoutMs <= 0 表示不設上限。
   Blob 下載不走這裡：它逐塊讀取，用閒置逾時，見 readBlobBody。 */
function withBodyTimeout(promise, startedAt, timeoutMs) {
  if (!(timeoutMs > 0)) return promise;
  const remaining = timeoutMs - (Date.now() - startedAt);
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(requestTimeoutError()), Math.max(0, remaining));
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

/* 讀錯誤 body 時至少保留 ERROR_BODY_MIN_MS：標頭若接近逾時才回來，
   剩餘時間可能趨近 0，錯誤訊息就永遠讀不到。保留時間只會把總時間
   最多延長 ERROR_BODY_MIN_MS，仍有上限；timeoutMs <= 0（標頭不設
   上限）時錯誤 body 也只能等固定時間，不可無上限。 */
function withErrorBodyTimeout(promise, startedAt, timeoutMs) {
  const budget = timeoutMs > 0
    ? Math.max(timeoutMs - (Date.now() - startedAt), ERROR_BODY_MIN_MS)
    : ERROR_BODY_MIN_MS;
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(requestTimeoutError()), Math.max(0, budget));
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

/* 檔案下載的 body 用閒置逾時，不用總上限：匯出逐批查資料、或多人同時下載時
   檔案可能傳很久，但只要資料還在流就不該被切斷。每收到一塊就重新計時，
   連續閒置逾時完全沒有資料才丟 408，並取消讀取，不讓瀏覽器在背景把整個
   檔案下載完。閒置逾時沿用這次請求的 timeoutMs；timeoutMs <= 0 表示不設上限。
   呼叫端的 signal 在讀 body 期間中止時一樣停止讀取，
   丟 { status: 0, cancelled: true }。
   沒有串流 body 的回應（測試替身之類）退回 res.blob()，仍用總上限。 */
async function readBlobBody(res, { signal, timeoutMs, startedAt } = {}) {
  if (!res.body || typeof res.body.getReader !== "function") {
    return withBodyTimeout(res.blob(), startedAt ?? Date.now(), timeoutMs);
  }
  const idleTimeoutMs = timeoutMs > 0 ? timeoutMs : 0;
  const reader = res.body.getReader();
  const chunks = [];
  let timedOut = false;
  let cancelled = false;
  let timer = null;
  const cancelReader = () => {
    try {
      const result = reader.cancel();
      if (result && typeof result.catch === "function") result.catch(() => {});
    } catch {
      // 取消失敗時讀取迴圈仍會以逾時／取消旗標結束，不需再拋出
    }
  };
  const armTimer = () => {
    clearTimeout(timer);
    timer = idleTimeoutMs > 0
      ? setTimeout(() => {
          timedOut = true;
          cancelReader();
        }, idleTimeoutMs)
      : null;
  };
  const onAbort = () => {
    cancelled = true;
    cancelReader();
  };
  signal?.addEventListener("abort", onAbort, { once: true });
  try {
    if (signal?.aborted) {
      cancelReader();
      throw { status: 0, message: "Request cancelled", cancelled: true };
    }
    while (true) {
      armTimer();
      const { value, done } = await reader.read();
      clearTimeout(timer);
      if (timedOut) throw requestTimeoutError();
      if (cancelled || signal?.aborted) {
        throw { status: 0, message: "Request cancelled", cancelled: true };
      }
      if (done) break;
      if (value) chunks.push(value);
    }
    if (cancelled || signal?.aborted) {
      throw { status: 0, message: "Request cancelled", cancelled: true };
    }
    const contentType = typeof res.headers?.get === "function"
      ? res.headers.get("content-type")
      : null;
    return new Blob(chunks, contentType ? { type: contentType } : undefined);
  } catch (error) {
    if (timedOut) throw requestTimeoutError();
    if (cancelled || signal?.aborted) {
      throw { status: 0, message: "Request cancelled", cancelled: true };
    }
    /* 標頭回來後連線在串流中途斷掉時，瀏覽器拋出的 TypeError 要換成統一的網路錯誤文案 */
    throw networkError(error);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", onAbort);
  }
}

/**
 * 統一處理 response；401 時先嘗試續期再重試一次。
 * responseKind 決定預設逾時與成功時怎麼讀 body（JSON_RESPONSE／BLOB_RESPONSE）。
 */
async function send(path, init, responseKind, authRetryCount = 0) {
  const { timeoutMs = responseKind.defaultTimeoutMs, ...fetchInit } = init;
  const startedAt = Date.now();
  const requestSnapshot = AuthStorage.getSnapshot();
  const res = await fetchWithTimeout(
    `${BASE_URL}${path}`,
    {
      ...fetchInit,
      headers: buildHeaders(
        fetchInit.headers,
        fetchInit.body instanceof FormData,
        requestSnapshot.accessToken,
      ),
    },
    timeoutMs,
  );

  if (res.ok) {
    assertResponseSession(requestSnapshot);
    const body = responseKind.idleBody
      ? await responseKind.readBody(res, requestSnapshot, {
          signal: fetchInit.signal,
          timeoutMs,
          startedAt,
        })
      : responseKind.bodyTimeout
        ? await withBodyTimeout(responseKind.readBody(res, requestSnapshot), startedAt, timeoutMs)
        : await responseKind.readBody(res, requestSnapshot);
    assertResponseSession(requestSnapshot);
    return body;
  }

  let authExpired = false;
  if (res.status === 401) {
    const recovery = await recoverUnauthorized({
      requestSnapshot,
      authRetryCount,
      retry: () => send(path, init, responseKind, authRetryCount + 1),
    });
    if (recovery.recovered) return recovery.value;
    authExpired = recovery.authExpired;
  }

  let errorInfo;
  try {
    errorInfo = await withErrorBodyTimeout(readResponseError(res), startedAt, timeoutMs);
  } catch (error) {
    if (!error?.timeout) throw error;
    // 錯誤 body 讀不完時仍要回原始狀態（401 還要帶 authExpired），
    // 不能因為讀 body 逾時就把錯誤換成 408、把失效資訊弄丟。
    errorInfo = { message: `HTTP ${res.status}`, validationErrors: [] };
  }
  throw {
    status: res.status,
    message: errorInfo.message,
    /* 422 的逐欄位錯誤（loc 對應的欄位名稱）一併帶出，頁面才能指出是哪幾欄出錯 */
    ...(errorInfo.validationErrors.length ? { validationErrors: errorInfo.validationErrors } : {}),
    ...(authExpired ? { authExpired: true } : {}),
  };
}

function request(path, init) {
  return send(path, init, JSON_RESPONSE);
}

function requestBlob(path, init) {
  return send(path, init, BLOB_RESPONSE);
}

/** GET */
export function apiGet(path, options = {}) {
  return request(path, {
    method: "GET",
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
}

/** GET（回傳 Blob，檔案下載用；同樣支援 401 續期重試） */
export function apiGetBlob(path, options = {}) {
  return requestBlob(path, {
    method: "GET",
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
}

/** 觸發瀏覽器下載 Blob */
export function downloadBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  URL.revokeObjectURL(url);
}

/** POST（JSON body）；options.headers 可加額外標頭（例如註冊的機器人驗證 token） */
export function apiPost(path, body, options = {}) {
  return request(path, {
    method: "POST",
    body: JSON.stringify(body),
    headers: options.headers,
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
}

/**
 * POST 後以 Server-Sent Events 讀回應：每收到一則事件呼叫 onEvent({ event, data })，
 * 串流結束時 resolve。認證、401 續期與錯誤格式同 apiPost——串流開始前的失敗照樣丟
 * { status, message }。
 *
 * timeoutMs 管到回應標頭回來為止；之後改看 idleTimeoutMs：伺服器閒著時會定期送
 * keep-alive，超過這段時間完全沒有資料就當成斷線（丟 408）。登出或換帳號之後，
 * 還沒處理的事件不會再交給 onEvent。
 */
export function apiPostEventStream(path, body, options = {}) {
  const { onEvent, idleTimeoutMs = EVENT_STREAM_IDLE_TIMEOUT_MS } = options;
  return send(
    path,
    {
      method: "POST",
      body: JSON.stringify(body),
      headers: { Accept: "text/event-stream", ...options.headers },
      timeoutMs: options.timeoutMs,
    },
    {
      defaultTimeoutMs: DEFAULT_REQUEST_TIMEOUT_MS,
      readBody: (res, requestSnapshot) => readEventStream(res, {
        onEvent,
        idleTimeoutMs,
        beforeEvent: () => assertResponseSession(requestSnapshot),
      }),
    },
  );
}

/** POST（form-urlencoded，登入用，不帶 Authorization 也不重試）
 *  走 fetchWithTimeout：後端沒回應時登入按鈕會收到 408，不會一直轉圈。 */
export async function apiPostForm(path, params, options = {}) {
  const timeoutMs = options.timeoutMs ?? LOGIN_REQUEST_TIMEOUT_MS;
  const startedAt = Date.now();
  const res = await fetchWithTimeout(
    `${BASE_URL}${path}`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept-Language": i18n.language ?? "zh-TW",
        ...options.headers,
      },
      body: new URLSearchParams(params).toString(),
      signal: options.signal,
    },
    timeoutMs,
  );
  if (res.ok) {
    return res.status === 204 ? null : await withBodyTimeout(readJsonBody(res), startedAt, timeoutMs);
  }
  const errorInfo = await withErrorBodyTimeout(readResponseError(res), startedAt, timeoutMs);
  throw {
    status: res.status,
    message: errorInfo.message,
    ...(errorInfo.validationErrors.length ? { validationErrors: errorInfo.validationErrors } : {}),
  };
}

/** API 錯誤是否為 404（資源不存在）：頁面據此顯示「找不到」而非一般錯誤 */
export const isNotFound = (err) => err?.status === 404;

/** POST（multipart/form-data，檔案上傳用；formData 為 FormData 實例） */
export function apiPostMultipart(path, formData, options = {}) {
  return request(path, {
    method: "POST",
    body: formData,
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
}

/** PATCH；options.timeoutMs 給會等外部系統的請求放寬逾時 */
export function apiPatch(path, body, options = {}) {
  return request(path, {
    method: "PATCH",
    body: JSON.stringify(body),
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
}

/** DELETE（無 body） */
export function apiDelete(path, options = {}) {
  return request(path, { method: "DELETE", timeoutMs: options.timeoutMs });
}

/** DELETE（帶 JSON body，用於需要傳送條件的刪除）；options.timeoutMs 給會等外部系統的請求放寬逾時 */
export function apiDeleteJson(path, body, options = {}) {
  return request(path, {
    method: "DELETE",
    body: JSON.stringify(body),
    signal: options.signal,
    timeoutMs: options.timeoutMs,
  });
}

/** PUT；options.timeoutMs 給會等外部系統的請求放寬逾時 */
export function apiPut(path, body, options = {}) {
  return request(path, {
    method: "PUT",
    body: JSON.stringify(body),
    timeoutMs: options.timeoutMs,
  });
}
