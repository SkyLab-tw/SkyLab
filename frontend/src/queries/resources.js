import { useQuery, useQueryClient } from "@tanstack/react-query";

import { ResourcesService } from "../services/resources";
import { QuickPracticeService } from "../services/quickPractice";
import { LIST_REFRESH_INTERVAL } from "./queryClient";

/** 有機器開機中時追 5 秒一次（原 resourceRows.BOOTING_POLL_INTERVAL） */
export const BOOTING_POLL_INTERVAL = 5_000;
/** 有核准後還在開通中的申請（清單上的佔位列）時 10 秒一次：機器建好就會換成真的那一列 */
export const PROVISIONING_POLL_INTERVAL = 10_000;

export const resourceKeys = Object.freeze({
  all: ["resources"],
  mine: ["resources", "mine"],
  everyone: ["resources", "everyone"],
  lxcOsImages: ["resources", "lxcOsImages"],
  vmOsTemplates: ["resources", "vmOsTemplates"],
  mySessionStatuses: ["resources", "mySessionStatuses"],
});

/**
 * 機器清單與快速練習 session 分開處理失敗：session 端點失敗時不拖垮機器清單，
 * 但也不把失敗換成空陣列寫進快取。背景刷新時沿用上一次成功的 sessions，
 * 並標記 sessionsFailed、記錄錯誤，讓頁面知道這份 sessions 可能是舊的；
 * 首次載入還沒有舊資料時 sessions 為 []。
 */
async function fetchResourcesAndSessions({ signal, loadResources, loadSessions, previousSessions }) {
  const sessionOutcome = (async () => {
    try {
      return { sessions: (await loadSessions({ signal })) ?? [] };
    } catch (error) {
      if (signal?.aborted) throw error;
      console.error("Quick-practice sessions failed to load; keeping previous sessions", error);
      return { error };
    }
  })();
  const [resources, outcome] = await Promise.all([loadResources({ signal }), sessionOutcome]);
  if (outcome.error) {
    return { resources: resources ?? [], sessions: previousSessions ?? [], sessionsFailed: true };
  }
  return { resources: resources ?? [], sessions: outcome.sessions, sessionsFailed: false };
}

async function fetchMyResources({ signal, previousSessions }) {
  return fetchResourcesAndSessions({
    signal,
    loadResources: ({ signal: s }) => ResourcesService.list({ signal: s }),
    loadSessions: ({ signal: s }) => QuickPracticeService.listMySessions({ signal: s }),
    previousSessions,
  });
}

/** 機器清單的輪詢間隔：開機中最快，其次是開通中，平常 30 秒 */
export function resourcePollInterval(data) {
  const resources = data?.resources ?? [];
  if (resources.some((r) => r.status === "starting")) return BOOTING_POLL_INTERVAL;
  if (resources.some((r) => r.status === "provisioning")) return PROVISIONING_POLL_INTERVAL;
  return LIST_REFRESH_INTERVAL;
}

/**
 * 我的機器的 query 設定（key＋queryFn）。hook 與「事件處理裡要當下最新清單」的
 * `queryClient.fetchQuery(myResourcesQueryOptions())` 共用，快取格式只寫在這裡。
 * `getPreviousSessions` 傳回快取裡上一份成功的 sessions（session 端點失敗時沿用）；
 * 不給時（例如直接 `queryClient.fetchQuery`）沒有舊資料可沿用，失敗時 sessions 為 []。
 */
export function myResourcesQueryOptions(getPreviousSessions) {
  return {
    queryKey: resourceKeys.mine,
    queryFn: ({ signal }) =>
      fetchMyResources({ signal, previousSessions: getPreviousSessions?.() }),
  };
}

/** 我的機器＋我的快速練習 session（一次抓齊，背景 30 秒刷新、開機中 5 秒） */
export function useMyResourcesQuery({ enabled = true } = {}) {
  const queryClient = useQueryClient();
  return useQuery({
    ...myResourcesQueryOptions(() => queryClient.getQueryData(resourceKeys.mine)?.sessions),
    enabled,
    refetchInterval: (query) => resourcePollInterval(query.state.data),
  });
}

/** 管理員：全部機器＋全部快速練習 session（資源管理頁） */
async function fetchAllResources({ signal, previousSessions }) {
  return fetchResourcesAndSessions({
    signal,
    loadResources: ({ signal: s }) => ResourcesService.listAll({ signal: s }),
    loadSessions: ({ signal: s }) => QuickPracticeService.listAllSessions({ signal: s }),
    previousSessions,
  });
}

export function useAllResourcesQuery({ enabled = true } = {}) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: resourceKeys.everyone,
    queryFn: ({ signal }) =>
      fetchAllResources({
        signal,
        previousSessions: queryClient.getQueryData(resourceKeys.everyone)?.sessions,
      }),
    enabled,
    refetchInterval: (query) => resourcePollInterval(query.state.data),
  });
}

/** LXC 作業系統映像（申請表單、教學環境編輯器；很少變，不輪詢） */
export function useLxcOsImagesQuery({ enabled = true } = {}) {
  return useQuery({ queryKey: resourceKeys.lxcOsImages, queryFn: () => ResourcesService.listLxcOsImages(), enabled });
}

/** VM 作業系統範本 */
export function useVmOsTemplatesQuery({ enabled = true } = {}) {
  return useQuery({ queryKey: resourceKeys.vmOsTemplates, queryFn: () => ResourcesService.listVmOsTemplates(), enabled });
}

/** 我的機器的使用時段狀態（到期提醒） */
export function useMySessionStatusesQuery({ enabled = true, refetchInterval = LIST_REFRESH_INTERVAL } = {}) {
  return useQuery({
    queryKey: resourceKeys.mySessionStatuses,
    queryFn: () => ResourcesService.mySessionStatuses(),
    enabled,
    refetchInterval,
  });
}

/**
 * 單列操作（開關機、刪除）後就地更新快取。
 * 更新前先取消還在路上的背景刷新：清單經 PVE 要好幾秒，操作前送出的刷新可能比操作後才回來，
 * 舊快照不能蓋掉剛改好的那一列。首次載入還沒資料時不動（沒有東西可更新，也不能把首載取消掉）。
 */
export function useResourceCacheUpdater(queryKey = resourceKeys.mine) {
  const queryClient = useQueryClient();
  /* cancelQueries 要等它完成再寫：取消會把 query 還原成「這次 fetch 開始前」的狀態，
     沒等就先 setQueryData 的話，還原會把剛寫進去的那一列蓋掉 */
  const patch = async (mapper) => {
    if (queryClient.getQueryData(queryKey) === undefined) return;
    await queryClient.cancelQueries({ queryKey });
    queryClient.setQueryData(queryKey, (prev) => (prev ? { ...prev, resources: mapper(prev.resources) } : prev));
  };
  return {
    update(updated) {
      return patch((list) => list.map((r) => (r.vmid === updated.vmid ? updated : r)));
    },
    remove(vmid) {
      return patch((list) => list.filter((r) => r.vmid !== vmid));
    },
    invalidate() {
      return queryClient.invalidateQueries({ queryKey });
    },
  };
}
