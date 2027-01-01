import { useCallback } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "sonner";
import { joinList } from "../utils/joinList";

/* 這兩種提示都是一段話、而且要使用者去做事：停得比一般通知（4 秒）久，夠讀完。
   滑鼠停在上面時 sonner 會暫停倒數；關閉鈕是全站通知本來就有的（AppToaster） */
const RESTORE_NOTICE_DURATION = 15000;
/* 一次還原多台時最多列出幾台的名稱 */
const NAME_PREVIEW = 5;

/**
 * 從資源回收桶還原成功、但還有事要處理時的提示（後端回應的 notice：機器已到期或快到期，
 * 不申請延期就會被永久刪除）。回收桶頁與刪除通知上的「復原」共用。
 *
 * 直接用 sonner：useToast 的 warning 只收訊息，帶不了顯示時間。
 *
 * - showNotice(notice)：還原一筆時，原樣顯示後端那句話（它自己就寫了「已還原」）。
 * - showSummary(names)：還原多筆時，說有幾台要申請延期、是哪幾台；空陣列不顯示。
 *   要在結果通知（成功或失敗）之前呼叫：通知疊在一起時只看得到最新的那則，結果 4 秒後
 *   收起，這則還會留著；反過來的話失敗原因會被這則蓋住、還沒看到就消失。
 */
export function useRestoreNoticeToast() {
  const { t } = useTranslation("common");

  const showNotice = useCallback((notice) => {
    toast.warning(notice, { duration: RESTORE_NOTICE_DURATION });
  }, []);

  const showSummary = useCallback((names) => {
    if (!names.length) return;
    const rest = names.length - NAME_PREVIEW;
    const shown = joinList(names.slice(0, NAME_PREVIEW));
    toast.warning(
      t("TrashToast.needsExtension", {
        count: names.length,
        names: rest > 0 ? `${shown} ${t("TrashToast.needsExtensionMore", { count: rest })}` : shown,
      }),
      { duration: RESTORE_NOTICE_DURATION },
    );
  }, [t]);

  return { showNotice, showSummary };
}
