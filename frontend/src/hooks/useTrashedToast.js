import { useCallback } from "react";
import { useTranslation } from "react-i18next";
import { useQueryClient } from "@tanstack/react-query";
import { RecycleBinService } from "../services/recycleBin";
import { runBatch } from "../utils/runBatch";
import { useRestoreNoticeToast } from "./useRestoreNoticeToast";
import { useToast } from "./useToast";

/* 帶「復原」鈕的提示停久一點：使用者要讀完再決定，滑鼠停在上面時 sonner 會暫停倒數 */
const UNDO_TOAST_DURATION = 8000;

/**
 * 「移到資源回收桶」之後的提示：各功能刪除後一律用這個，文字統一成
 * 「已將「X」移到資源回收桶」（批量：「已將 N 筆移到資源回收桶」），旁邊一顆「復原」。
 *
 * 按「復原」直接從回收桶還原（不必自己去側欄找回收桶），成功後全站查詢一起失效，
 * 東西會回到原本的清單；畫面自己存了一份資料（編輯器、對話框裡的清單）的，用 onRestored 重抓。
 *
 * @returns {(options: {
 *   items: Array<{ kind: string, id: string | number }>,  回收桶的來源與 id（見 RecycleBinService）
 *   name?: string,            單筆時的名稱；沒給就寫筆數
 *   onRestored?: () => void,  還原成功（至少一筆）之後呼叫
 * }) => void}
 */
export function useTrashedToast() {
  const { t } = useTranslation("common");
  const queryClient = useQueryClient();
  const toast = useToast();
  const { showNotice, showSummary } = useRestoreNoticeToast();

  return useCallback(({ items, name, onRestored }) => {
    const count = items.length;
    if (!count) return;
    const single = count === 1 && name;

    async function undo() {
      /* 逐筆依序還原（回收桶沒有批量 API）；一筆失敗不影響其他筆 */
      const res = await runBatch(items, (item) => RecycleBinService.restore(item.kind, item.id), { concurrency: 1 });
      /* 還原的機器已到期或快到期（回應帶 notice）：不申請延期會被永久刪除，一定要說。
         只有一筆時那句話取代「已還原」；多筆時另外說是哪幾台，先跳這則、結果疊在上面。
         批量沒有名稱，用 VMID 指出是哪台（只有機器會帶 notice，它的 id 就是 VMID） */
      const noticed = res.results.filter((result) => result.ok && result.value?.notice);
      if (count > 1) showSummary(noticed.map(({ item }) => `VMID ${item.id}`));
      if (count === 1 && noticed.length) {
        showNotice(noticed[0].value.notice);
      } else if (res.failed === 0) {
        toast.success(single ? t("TrashToast.restored", { name }) : t("TrashToast.restoredCount", { count }));
      } else {
        const reason = res.results.find((result) => !result.ok)?.error?.message ?? t("Error.generic");
        toast.error(res.succeeded > 0
          ? t("TrashToast.restorePartial", { succeeded: res.succeeded, failed: res.failed, reason })
          : reason);
      }
      if (res.succeeded > 0) {
        await queryClient.invalidateQueries();
        onRestored?.();
      }
    }

    toast.success(single ? t("TrashToast.moved", { name }) : t("TrashToast.movedCount", { count }), {
      duration: UNDO_TOAST_DURATION,
      action: { label: t("TrashToast.undo"), onClick: () => { undo(); } },
    });
  }, [t, queryClient, toast, showNotice, showSummary]);
}
