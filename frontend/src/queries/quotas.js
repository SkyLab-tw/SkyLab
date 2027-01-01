import { useQuery, useQueryClient } from "@tanstack/react-query";

import { QuotasService } from "../services/quotas";
import { LIST_REFRESH_INTERVAL } from "./queryClient";

export const quotaKeys = Object.freeze({
  all: ["quotas"],
  myUsage: ["quotas", "myUsage"],
  list: ["quotas", "list"],
  global: ["quotas", "global"],
  aiModelLimits: ["quotas", "aiModelLimits"],
});

/** 我的配額用量（配額卡、申請表單上限、規格調整上限共用） */
export function useMyQuotaUsageQuery({ enabled = true, refetchInterval = LIST_REFRESH_INTERVAL } = {}) {
  return useQuery({
    queryKey: quotaKeys.myUsage,
    queryFn: ({ signal }) => QuotasService.getMyUsage({ signal }),
    enabled,
    refetchInterval,
  });
}

/** 管理員：個人配額清單 */
export function useQuotasQuery({ enabled = true } = {}) {
  return useQuery({ queryKey: quotaKeys.list, queryFn: () => QuotasService.list(), enabled });
}

/** 管理員：全站預設配額（表單型：切回分頁不重抓，免得別處改過的數值把正在編輯的欄位洗掉） */
export function useGlobalQuotaQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: quotaKeys.global,
    queryFn: () => QuotasService.getGlobal(),
    enabled,
    refetchOnWindowFocus: false,
  });
}

/** 管理員：AI 模型每人上限（表單型，同全域預設：切回分頁不重抓） */
export function useAiModelLimitsQuery({ enabled = true } = {}) {
  return useQuery({
    queryKey: quotaKeys.aiModelLimits,
    queryFn: () => QuotasService.getAiModelLimits(),
    enabled,
    refetchOnWindowFocus: false,
  });
}

export function useQuotaCacheUpdater() {
  const queryClient = useQueryClient();
  return {
    /* 寫入前先取消還在路上的重抓：存檔前送出的舊回應不能晚到而把剛存的數值蓋回去，
       否則表單會跟著基準值跳回舊值 */
    /** 全域預設存檔後直接換成回應，不必重抓 */
    async setGlobal(config) {
      await queryClient.cancelQueries({ queryKey: quotaKeys.global });
      queryClient.setQueryData(quotaKeys.global, config);
    },
    /** 模型上限存檔後直接換成回應 */
    async setAiModelLimits(rows) {
      await queryClient.cancelQueries({ queryKey: quotaKeys.aiModelLimits });
      queryClient.setQueryData(quotaKeys.aiModelLimits, rows);
    },
    /** 配額改了，用量與清單都重抓 */
    invalidate() {
      return queryClient.invalidateQueries({ queryKey: quotaKeys.all });
    },
    invalidateMyUsage() {
      return queryClient.invalidateQueries({ queryKey: quotaKeys.myUsage });
    },
  };
}
