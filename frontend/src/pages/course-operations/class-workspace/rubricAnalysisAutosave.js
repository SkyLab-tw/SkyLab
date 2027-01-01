/** 非 409 儲存失敗後自動重試的間隔（毫秒）；用完就等使用者按「重試」或繼續編輯 */
export const RUBRIC_AUTOSAVE_RETRY_DELAYS = [2_000, 5_000, 15_000];

/**
 * 檢查表分析的自動儲存：輸入 debounce 後串行保存最新內容。
 *
 * 儲存失敗時：
 * - 409（版本衝突）：丟掉排隊中的內容，由呼叫端重新載入伺服器版本。
 *   例外是先前有失敗屬於結果不明（逾時、無 status、5xx）且提供了 recoverConflict：
 *   那幾次可能其實已經存到伺服器，重試帶舊版號撞 409 未必是別人改過。
 *   這時先交給 recoverConflict 判斷（見下），確認伺服器上已有其中一份
 *   送出的內容、版號已更新後，就改存目前排隊中的內容，不當成衝突。
 * - 其他錯誤：保留最新一份沒存成的內容並標成「未儲存」，依退避自動重試幾次，
 *   之後等 retry()、下一次 flush() 或使用者繼續編輯再試。這段期間 isPending() 維持 true，
 *   背景重抓的清單就不會把畫面上的修改蓋回伺服器上的舊版本。
 *
 * 結果不明的送出會記在 ambiguousValues 清單裡（自上次確認儲存成功以來
 * 所有結果不明的送出內容，內容相同的只記一份），直到儲存成功、真正的
 * 409 衝突或 dispose 時才清空。明確被拒絕（例如 422）不會清空先前的
 * 紀錄：先前那次仍可能已經提交，只是這次的內容被拒絕。
 *
 * recoverConflict({ error, value, ambiguousValues })：只在先前有結果不明
 *   失敗、之後重試收到 409 時呼叫一次。value 是這次撞 409 的內容，
 *   ambiguousValues 是自上次確認成功以來所有結果不明失敗送出的內容。
 *   呼叫端要重讀伺服器版本，伺服器內容等於其中任何一份時採用新的版號
 *   並回傳 true（autosave 接著重存目前排隊中的內容）；都不相等、重讀
 *   失敗或拋錯時回傳 false，就按真正的衝突處理（丟掉排隊內容並呼叫
 *   onError）。沒提供時 409 照舊處理。
 * onError(error, { conflict, announce })：announce 為 false 時呼叫端不必再跳通知
 * （自動重試、已經是未儲存狀態下的再次失敗，或呼叫端用 flush({ quiet: true }) 自己說明）。
 * onStatusChange({ unsaved, saving, error, autoRetryScheduled })：狀態有變才呼叫。
 */
/** 逾時、連不上伺服器（status 0）或 5xx：請求可能已經送達並提交，結果不能當成「沒存成」確定。 */
function isAmbiguousFailure(error) {
  if (error?.timeout) return true;
  const status = error?.status;
  if (error?.networkError || !status) return true;
  return status === 408 || status >= 500;
}

export function createRubricAnalysisAutosave({
  save,
  onError,
  onStatusChange,
  delay = 650,
  retryDelays = RUBRIC_AUTOSAVE_RETRY_DELAYS,
  isConflict = (error) => error?.status === 409,
  recoverConflict,
}) {
  let timer = null;
  let retryTimer = null;
  let retryCount = 0;
  let pending = null;
  let inFlightValue = null;
  let inFlight = null;
  /* 自上次確認儲存成功以來所有結果不明失敗送出的內容；下一次收到 409
     時據此判斷是不是自己剛存的那份。連續兩次結果不明都可能各自已提交，
     只記最後一份會漏掉較早已提交的那份。 */
  let ambiguousValues = [];
  let unsaved = false;
  let lastError = null;
  let disposed = false;
  let lastStatus = null;

  function getStatus() {
    return {
      unsaved,
      saving: inFlight !== null,
      error: unsaved ? lastError : null,
      autoRetryScheduled: retryTimer !== null,
    };
  }

  function notify() {
    if (disposed) return;
    const next = getStatus();
    if (lastStatus
      && lastStatus.unsaved === next.unsaved
      && lastStatus.saving === next.saving
      && lastStatus.error === next.error
      && lastStatus.autoRetryScheduled === next.autoRetryScheduled) return;
    lastStatus = next;
    onStatusChange?.(next);
  }

  function clearTimer() {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  }

  function clearRetryTimer() {
    if (retryTimer !== null) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
  }

  /* 內容相同的送出只記一份：重試同一份內容再失敗時不重複累積。 */
  function rememberAmbiguousValue(value) {
    const duplicate = ambiguousValues.some((existing) => {
      if (existing === value) return true;
      try {
        return JSON.stringify(existing) === JSON.stringify(value);
      } catch {
        return false;
      }
    });
    if (!duplicate) ambiguousValues = [...ambiguousValues, value];
  }

  function scheduleRetry() {
    if (disposed || retryTimer !== null || retryCount >= retryDelays.length) return;
    const wait = retryDelays[retryCount];
    retryCount += 1;
    retryTimer = setTimeout(() => {
      retryTimer = null;
      void runFlush("auto");
    }, wait);
  }

  /** mode：explicit（呼叫端 flush／retry）、debounce、auto（自動重試）、quiet */
  async function attempt(value, mode) {
    let current = value;
    let recoveryAttempted = false;
    try {
      while (true) {
        try {
          await Promise.resolve().then(() => save(current));
          ambiguousValues = [];
          unsaved = false;
          lastError = null;
          retryCount = 0;
          return true;
        } catch (error) {
          /* 先前有失敗結果不明、這次撞 409：先讓呼叫端重讀伺服器確認是不是
             自己剛存的其中一份；確認後以新版號重存目前排隊中的內容，不丟掉。 */
          if (isConflict(error) && ambiguousValues.length > 0 && recoverConflict && !recoveryAttempted) {
            recoveryAttempted = true;
            const candidates = [...ambiguousValues];
            ambiguousValues = [];
            let recovered = false;
            if (!disposed) {
              try {
                recovered = Boolean(await recoverConflict({ error, value: current, ambiguousValues: candidates }));
              } catch {
                recovered = false;
              }
            }
            if (recovered && !disposed) {
              if (pending !== null) {
                current = pending;
                pending = null;
              }
              inFlightValue = current;
              continue;
            }
          }
          if (isConflict(error)) {
            ambiguousValues = [];
            pending = null;
            unsaved = false;
            lastError = null;
            retryCount = 0;
            clearRetryTimer();
            onError?.(error, { conflict: true, announce: mode !== "quiet" });
            return false;
          }
          /* 結果不明的失敗加進清單；明確被拒絕時不清掉先前的紀錄，
             先前那次仍可能已經提交。 */
          if (isAmbiguousFailure(error)) rememberAmbiguousValue(current);
          const wasUnsaved = unsaved;
          // 失敗期間又有新輸入就保留較新的那份（內容是累積的）；否則把這次沒存成的放回去
          if (pending === null) pending = current;
          unsaved = true;
          lastError = error;
          scheduleRetry();
          const announce = mode === "explicit" || (mode === "debounce" && !wasUnsaved);
          onError?.(error, { conflict: false, announce });
          return false;
        }
      }
    } finally {
      inFlight = null;
      inFlightValue = null;
      notify();
    }
  }

  async function runFlush(mode) {
    clearTimer();
    clearRetryTimer();

    while (!disposed && (pending !== null || inFlight !== null)) {
      if (inFlight !== null) {
        if (!(await inFlight)) return false;
        continue;
      }

      const value = pending;
      pending = null;
      inFlightValue = value;
      inFlight = attempt(value, mode);
      notify();
      if (!(await inFlight)) return false;
    }

    return true;
  }

  /** 立刻保存排隊中的內容；quiet 時一般失敗不跳通知，由呼叫端自己說明為什麼停下來 */
  function flush({ quiet = false } = {}) {
    return runFlush(quiet ? "quiet" : "explicit");
  }

  /** 使用者按「重試」：重新給自動重試的次數，馬上再存一次 */
  function retry() {
    retryCount = 0;
    return runFlush("explicit");
  }

  function schedule(value) {
    if (disposed) return;
    pending = value;
    retryCount = 0;
    clearTimer();
    timer = setTimeout(() => {
      timer = null;
      void runFlush("debounce");
    }, delay);
  }

  function dispose() {
    disposed = true;
    pending = null;
    ambiguousValues = [];
    unsaved = false;
    clearTimer();
    clearRetryTimer();
  }

  return {
    schedule,
    flush,
    retry,
    dispose,
    isPending: () => pending !== null || inFlight !== null || timer !== null,
    /** 最近一次儲存失敗、修改還沒存到伺服器（409 除外） */
    hasUnsaved: () => unsaved,
    getStatus,
    /** 排程中或正在保存的最新內容；供待更新判定以即將保存的版本為基準。 */
    pendingValue: () => pending ?? inFlightValue,
  };
}
