import { useEffect, useRef } from "react";

/* 目前開著的對話框類元件（依開啟順序）；疊了好幾層時 Esc 只關最上面那層 */
const openStack = [];

export const FOCUSABLE = [
  "a[href]",
  "button:not([disabled])",
  "input:not([disabled]):not([type='hidden'])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "[tabindex]:not([tabindex='-1'])",
].join(",");

/**
 * 對話框類元件共用的鍵盤與焦點行為（Modal、覆蓋模式的 AI 助手）：
 * - Esc 關閉：監聽掛在 window，焦點不在框裡也關得掉；疊了好幾層只關最上面那層。
 *   框裡的元件（下拉選單等）先處理了 Esc 並 preventDefault，就不關。
 * - Tab 鎖在框內，不會跑到被遮住的頁面；焦點跑到框外時，下一次 Tab 拉回框內。
 * - 開啟時把焦點移進框內（裡面已經有元素拿到焦點就尊重它），關閉後還給原本的元素。
 *
 * 用法：
 *   const handleKeyDown = useDialogKeyboard(dialogRef, { onEscape: close });
 *   <div ref={dialogRef} tabIndex={-1} onKeyDown={handleKeyDown}>…</div>
 *
 * @param ref 框本體；要能拿到焦點（tabIndex={-1}）
 * @param {object} options
 * @param {boolean} [options.active=true] false 時整組不作用（例如並排停靠的助手不是對話框）
 * @param {() => void} [options.onEscape] 按 Esc 時呼叫；busy 等不能關的情況由呼叫端自己擋
 * @param {boolean} [options.trapTab=true] Tab 是否鎖在框內（終端機這類畫面傳 false，Tab 要留給補全）
 * @param {boolean} [options.manageFocus=true] 開啟時移入焦點、關閉後還原；焦點自己管的元件傳 false
 * @returns {(event: KeyboardEvent) => void} 掛在框本體的 onKeyDown，處理 Tab
 */
export default function useDialogKeyboard(ref, { active = true, onEscape, trapTab = true, manageFocus = true } = {}) {
  const latest = useRef({ onEscape });
  useEffect(() => {
    latest.current = { onEscape };
  });

  useEffect(() => {
    if (!active) return undefined;
    const token = {};
    openStack.push(token);
    const handleKey = (event) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (openStack[openStack.length - 1] !== token) return;
      latest.current.onEscape?.();
    };
    window.addEventListener("keydown", handleKey);
    return () => {
      window.removeEventListener("keydown", handleKey);
      openStack.splice(openStack.indexOf(token), 1);
    };
  }, [active]);

  useEffect(() => {
    if (!active || !manageFocus) return undefined;
    const node = ref.current;
    const previous = document.activeElement;
    if (node && !node.contains(document.activeElement)) node.focus({ preventScroll: true });
    return () => {
      if (previous instanceof HTMLElement && previous.isConnected) previous.focus({ preventScroll: true });
    };
    /* ref 是穩定的物件，只在開關時處理 */
  }, [active, manageFocus]);

  return (event) => {
    if (!active || !trapTab || event.key !== "Tab" || event.defaultPrevented) return;
    const node = ref.current;
    if (!node) return;
    const items = [...node.querySelectorAll(FOCUSABLE)].filter((el) => el.getClientRects().length > 0);
    if (items.length === 0) {
      event.preventDefault();
      return;
    }
    const first = items[0];
    const last = items[items.length - 1];
    const current = document.activeElement;
    if (!node.contains(current)) {
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    } else if (event.shiftKey && (current === first || current === node)) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && current === last) {
      event.preventDefault();
      first.focus();
    }
  };
}
