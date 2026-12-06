import { useQuery, useQueryClient } from "@tanstack/react-query";

import { WireGuardService } from "../services/wireguard";
import { LIST_REFRESH_INTERVAL } from "./queryClient";

export const wireguardKeys = Object.freeze({
  all: ["wireguard"],
  manualConfig: ["wireguard", "manualConfig"],
});

/**
 * 手動匯入的 WireGuard 設定檔狀態。對話框開著才讀；啟用中每 30 秒更新一次
 * （到期時間會到、可連線的機器會跟著開關機變），沒啟用就沒有會變的東西。
 */
export function useManualWireGuardConfigQuery({ enabled } = {}) {
  return useQuery({
    queryKey: wireguardKeys.manualConfig,
    queryFn: ({ signal }) => WireGuardService.getManualConfig({ signal }),
    enabled: enabled ?? true,
    refetchInterval: (query) => (query.state.data?.active ? LIST_REFRESH_INTERVAL : false),
  });
}

export function useWireGuardCacheUpdater() {
  const queryClient = useQueryClient();
  return {
    /** 中斷、撤銷的回應就是新狀態，直接換上（先取消進行中的讀取，免得舊結果蓋回來） */
    async setManualConfig(status) {
      await queryClient.cancelQueries({ queryKey: wireguardKeys.manualConfig });
      queryClient.setQueryData(wireguardKeys.manualConfig, status);
    },
    /** 註冊或啟用之後重讀狀態 */
    refreshManualConfig() {
      return queryClient.invalidateQueries({ queryKey: wireguardKeys.manualConfig });
    },
  };
}
