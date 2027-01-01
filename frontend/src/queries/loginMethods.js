import { useQuery } from "@tanstack/react-query";

import { getLoginMethods } from "../services/auth";

export const loginMethodsKeys = Object.freeze({
  all: ["login"],
  methods: ["login", "methods"],
});

/**
 * 後端啟用的登入方式（決定是否顯示「校園帳號」分頁與註冊連結）。
 * 登入方式不會常變：失敗自動重試幾次、切回分頁時重抓，60 秒內不重覆打。
 */
export function useLoginMethodsQuery({ enabled } = {}) {
  return useQuery({
    queryKey: loginMethodsKeys.methods,
    queryFn: getLoginMethods,
    enabled: enabled ?? true,
    retry: 2,
    refetchOnWindowFocus: true,
    staleTime: 60_000,
  });
}
