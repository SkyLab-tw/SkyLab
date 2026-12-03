import { useTranslation } from "react-i18next";
import { Toaster } from "sonner";
import { useTheme } from "../contexts/ThemeContext";

/**
 * 全站 sonner Toaster 的包裝：
 * - theme 跟著 ThemeContext 走（sonner 感知不到 body.dark，深色模式下會維持白底）
 * - 帶按鈕的 toast（如桌面通知詢問）的按鈕樣式在 global.scss 對齊全站
 *   按鈕 mixin（action = primary、cancel = ghost），這裡不用 inline style，
 *   否則會壓過 CSS 讓 mixin 失效
 * - 每則通知右上角有關閉鈕（2026-11-29 使用者要求）：4 秒內想先收掉、或滑鼠停在上面
 *   暫停倒數時都關得掉。樣式（放在通知內側右上、跟著通知顏色）在 global.scss；
 *   自己帶「允許／稍後再說」的詢問型通知不放（JobsProvider 以 closeButton: false 關掉），
 *   那一則要使用者明確選一邊
 */
export default function AppToaster() {
  const { theme } = useTheme();
  const { t } = useTranslation("common");

  return (
    <Toaster
      position="top-right"
      richColors
      closeButton
      /* 關閉鈕在右邊佔了 28px（global.scss 的 padding-right 44px，原本 16px）：
         通知跟著從 sonner 預設的 356px 加寬，文字可用的寬度不變，訊息不會因此多折一行。
         600px 以下 sonner 改成左右撐滿，不看這個值 */
      style={{ "--width": "384px" }}
      theme={theme}
      toastOptions={{ duration: 4000, closeButtonAriaLabel: t("Toast.close") }}
    />
  );
}
