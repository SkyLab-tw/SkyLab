import { useQuery } from "@tanstack/react-query";

import { AiAssistantService } from "../services/aiAssistant";

/* 畫面清單跟身分有關、標題依語言翻譯、長時間不變：key 帶使用者 id 與語言，
   換帳號或切換介面語言都不會看到上一筆。第一次失敗後切回視窗或重新掛載會
   再試（service 失敗時會清掉自己的快取，查詢函式才會真的重打） */
export const assistantSurfaceKeys = Object.freeze({
  all: ["aiAssistant", "surfaces"],
  list: (userId, language) => ["aiAssistant", "surfaces", userId ?? null, language ?? null],
});

export function useAssistantSurfacesQuery(userId, language) {
  return useQuery({
    queryKey: assistantSurfaceKeys.list(userId, language),
    queryFn: () => AiAssistantService.surfaces(language),
    enabled: userId != null,
    staleTime: 10 * 60_000,
    retry: false,
  });
}
