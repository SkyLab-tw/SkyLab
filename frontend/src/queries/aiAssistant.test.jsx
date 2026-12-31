// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { createQueryClient } from "./queryClient";
import { withQueryClient } from "./testing";
import { assistantSurfaceKeys, useAssistantSurfacesQuery } from "./aiAssistant";
import { AiAssistantService } from "../services/aiAssistant";

vi.mock("../services/aiAssistant", async (importOriginal) => ({
  ...(await importOriginal()),
  AiAssistantService: { surfaces: vi.fn(), resetSurfaces: vi.fn() },
}));

let host;
let root;
let client;
let seen;

function Probe({ userId, language }) {
  const query = useAssistantSurfacesQuery(userId, language);
  seen = { data: query.data, isError: query.isError, isPending: query.isPending };
  return null;
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  client = createQueryClient({ queries: { retry: false, gcTime: 0, refetchInterval: false, refetchOnWindowFocus: false } });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  client.clear();
});

async function flush() {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
}

async function render(userId, language = "zh-TW") {
  await act(async () => { root.render(withQueryClient(<Probe userId={userId} language={language} />, client)); });
  await flush();
}

describe("助手畫面清單查詢", () => {
  test("第一次載入失敗不會卡住之後的嘗試：重新掛載會再打一次", async () => {
    AiAssistantService.surfaces.mockRejectedValueOnce({ status: 502 });
    await render("student");
    expect(seen.isError).toBe(true);
    expect(AiAssistantService.surfaces).toHaveBeenCalledTimes(1);

    AiAssistantService.surfaces.mockResolvedValue([{ id: "my-resources", path: "/my-resources", title: "我的資源" }]);
    await act(async () => { root.render(withQueryClient(<></>, client)); });
    await render("student");
    expect(AiAssistantService.surfaces).toHaveBeenCalledTimes(2);
    expect(seen.data).toEqual([{ id: "my-resources", path: "/my-resources", title: "我的資源" }]);
  });

  test("查詢 key 帶使用者 id 與語言，換帳號或換語言不會看到上一筆", async () => {
    AiAssistantService.surfaces.mockResolvedValueOnce([{ id: "a-page", path: "/a", title: "A" }]);
    await render("user-a", "zh-TW");
    expect(seen.data).toEqual([{ id: "a-page", path: "/a", title: "A" }]);
    expect(AiAssistantService.surfaces).toHaveBeenCalledWith("zh-TW");
    expect(client.getQueryData(assistantSurfaceKeys.list("user-a", "zh-TW"))).toEqual([{ id: "a-page", path: "/a", title: "A" }]);

    AiAssistantService.surfaces.mockResolvedValueOnce([{ id: "b-page", path: "/b", title: "B" }]);
    await render("user-b", "zh-TW");
    expect(seen.data).toEqual([{ id: "b-page", path: "/b", title: "B" }]);
    expect(AiAssistantService.surfaces).toHaveBeenCalledTimes(2);
  });

  test("同一個使用者切換介面語言會再向後端要一次，拿到該語言的標題", async () => {
    AiAssistantService.surfaces.mockResolvedValueOnce([{ id: "my-resources", path: "/my-resources", title: "我的資源" }]);
    await render("student", "zh-TW");
    expect(seen.data).toEqual([{ id: "my-resources", path: "/my-resources", title: "我的資源" }]);

    AiAssistantService.surfaces.mockResolvedValueOnce([{ id: "my-resources", path: "/my-resources", title: "My Resources" }]);
    await render("student", "en");
    expect(AiAssistantService.surfaces).toHaveBeenCalledTimes(2);
    expect(AiAssistantService.surfaces).toHaveBeenLastCalledWith("en");
    expect(seen.data).toEqual([{ id: "my-resources", path: "/my-resources", title: "My Resources" }]);
    expect(client.getQueryData(assistantSurfaceKeys.list("student", "en"))).toEqual([
      { id: "my-resources", path: "/my-resources", title: "My Resources" },
    ]);
  });
});
