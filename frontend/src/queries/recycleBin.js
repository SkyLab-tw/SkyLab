import { useQuery, useQueryClient } from "@tanstack/react-query";

import { RecycleBinService } from "../services/recycleBin";
import { LIST_REFRESH_INTERVAL } from "./queryClient";

export const recycleBinKeys = Object.freeze({
  all: ["recycleBin"],
  list: ["recycleBin", "list"],
});

/**
 * 資源回收桶的清單（{ items, retention_days, can_see_all }）：項目後端已依刪除時間由新到舊排好。
 * 別的分頁或別的人（管理員看全部）刪了東西、或到期被清掉，背景 30 秒刷新一次。
 * select 由頁面給（模組層級的函式，結果才會被快取）。
 */
export function useRecycleBinQuery({ enabled = true, refetchInterval = LIST_REFRESH_INTERVAL, select } = {}) {
  return useQuery({
    queryKey: recycleBinKeys.list,
    queryFn: () => RecycleBinService.list(),
    enabled,
    refetchInterval,
    select,
  });
}

/**
 * 還原或永久刪除之後：
 * - invalidate()：只重抓回收桶
 * - invalidateEverything()：全站查詢一起失效。還原會讓東西回到原本的功能頁（機器、範本、群組…），
 *   永久刪除會釋放配額與 IP，不逐一對應各功能的 key，全部標成過期，用到時自然重抓
 */
export function useRecycleBinCacheUpdater() {
  const queryClient = useQueryClient();
  return {
    invalidate() {
      return queryClient.invalidateQueries({ queryKey: recycleBinKeys.all });
    },
    invalidateEverything() {
      return queryClient.invalidateQueries();
    },
  };
}
