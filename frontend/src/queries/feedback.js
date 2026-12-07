import { keepPreviousData, useQuery, useQueryClient } from "@tanstack/react-query";

import { FeedbackService } from "../services/feedback";
import { LIST_REFRESH_INTERVAL } from "./queryClient";

export const feedbackKeys = Object.freeze({
  all: ["feedback"],
  lists: ["feedback", "list"],
  list: (params) => ["feedback", "list", params ?? {}],
  attachment: (feedbackId, attachmentId) => ["feedback", "attachment", feedbackId, attachmentId],
});

/**
 * 管理員的回饋清單；params 與 FeedbackService.listAll 相同（篩選、分頁），每組篩選一份快取。
 * 換篩選／翻頁時保留上一組畫面直到新資料回來，不閃空白。
 */
export function useFeedbackListQuery(params, { enabled = true, refetchInterval = LIST_REFRESH_INTERVAL } = {}) {
  return useQuery({
    queryKey: feedbackKeys.list(params),
    queryFn: () => FeedbackService.listAll(params),
    enabled,
    refetchInterval,
    placeholderData: keepPreviousData,
  });
}

/**
 * 一張附圖的內容（Blob）。送出後不會再變，所以不重抓（切回視窗、清單輪詢都不動它）；
 * 離開頁面五分鐘後才從快取清掉，來回翻頁不必重新下載。
 */
export function useFeedbackAttachmentQuery(feedbackId, attachmentId, { enabled } = {}) {
  return useQuery({
    queryKey: feedbackKeys.attachment(feedbackId, attachmentId),
    queryFn: () => FeedbackService.attachment(feedbackId, attachmentId),
    enabled: enabled ?? (feedbackId != null && attachmentId != null),
    staleTime: Infinity,
  });
}

/** 標記／刪除之後讓所有清單快取失效，靜默重抓（附圖內容不變，不跟著重抓） */
export function useFeedbackCacheUpdater() {
  const queryClient = useQueryClient();
  return {
    invalidate() {
      return queryClient.invalidateQueries({ queryKey: feedbackKeys.lists });
    },
  };
}
