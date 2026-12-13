import { toast } from "sonner";

/* 穩定的單例 — 避免在 hook return 新物件造成 useCallback/useEffect 依賴循環。
   success／error 原樣轉給 sonner：第二個參數可帶選項（例如「復原」鈕，見 useTrashedToast） */
const TOAST_API = Object.freeze({
  success: (...args) => toast.success(...args),
  error:   (...args) => toast.error(...args),
  warning: (message) => toast.warning(message),
  info:    (message) => toast.info(message),
});

export function useToast() {
  return TOAST_API;
}
