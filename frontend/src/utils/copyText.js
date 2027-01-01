/**
 * 複製文字到剪貼簿。
 *
 * Clipboard API 只在安全環境（https 或 localhost）可用，非安全環境（例如
 * http 加 IP）瀏覽器不提供 navigator.clipboard；writeText 存在但寫入失敗時
 * 也要能退路。兩種情況都改走舊式複製：隱藏 textarea 選取文字再用
 * execCommand("copy")，必須在使用者手勢的同步操作裡呼叫才不會被瀏覽器拒絕。
 *
 * 舊式複製會把焦點移到 textarea，呼叫前先記下原本有焦點的元素，複製完
 * （或失敗）移除 textarea 後把焦點還回去，避免按鈕失去焦點。
 */
export function legacyCopyText(value) {
  if (typeof document === "undefined" || typeof document.execCommand !== "function" || !document.body) {
    return false;
  }
  const previousActiveElement = document.activeElement;
  const textarea = document.createElement("textarea");
  textarea.value = value;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.opacity = "0";
  document.body.append(textarea);
  try {
    textarea.focus();
    textarea.select();
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    textarea.remove();
    if (
      previousActiveElement
      && previousActiveElement !== textarea
      && previousActiveElement !== document.body
      && document.contains(previousActiveElement)
      && typeof previousActiveElement.focus === "function"
    ) {
      previousActiveElement.focus({ preventScroll: true });
    }
  }
}

/**
 * 複製文字到剪貼簿並回傳是否成功：先用 Clipboard API，writeText 不存在或
 * 寫入失敗時改走舊式複製；兩種方式都失敗才回傳 false，呼叫端自己決定
 * 要怎麼提示使用者。
 */
export async function copyText(value) {
  const clipboard = globalThis.navigator?.clipboard;
  if (typeof clipboard?.writeText === "function") {
    try {
      await clipboard.writeText(value);
      return true;
    } catch {
      /* 寫入失敗時改走舊式複製 */
    }
  }
  return legacyCopyText(value);
}
