// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { focusManager } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createQueryClient } from "./queryClient";
import { loginMethodsKeys, useLoginMethodsQuery } from "./loginMethods";
import { withQueryClient } from "./testing";

const mocks = vi.hoisted(() => ({ getLoginMethods: vi.fn() }));
vi.mock("../services/auth", () => ({ getLoginMethods: mocks.getLoginMethods }));

let host;
let root;
let client;
let seen;

function Probe(props) {
  const query = useLoginMethodsQuery(props);
  seen = { data: query.data, isError: query.isError, isPending: query.isPending };
  return null;
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  /* 不套測試用的全域預設（retry: false、refetchOnWindowFocus: false），
     否則 hook 自己的 retry 與切回分頁重抓設定被拿掉也照樣通過 */
  client = createQueryClient({ queries: { staleTime: 0, gcTime: 0 } });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
  focusManager.setFocused(undefined);
  vi.useRealTimers();
});

async function advance(ms) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

async function render(props) {
  await act(async () => { root.render(withQueryClient(<Probe {...props} />, client)); });
  await advance(0);
}

describe("useLoginMethodsQuery", () => {
  test("keys are frozen and the loaded methods are stored under the methods key", async () => {
    expect(Object.isFrozen(loginMethodsKeys)).toBe(true);
    expect(loginMethodsKeys.all).toEqual(["login"]);
    expect(loginMethodsKeys.methods).toEqual(["login", "methods"]);

    mocks.getLoginMethods.mockResolvedValue({ ldap: true, signup_enabled: true, turnstile_site_key: "" });
    await render();
    expect(seen.data).toEqual({ ldap: true, signup_enabled: true, turnstile_site_key: "" });
    expect(client.getQueryData(loginMethodsKeys.methods)).toEqual({
      ldap: true,
      signup_enabled: true,
      turnstile_site_key: "",
    });
  });

  test("enabled: false does not fetch, enabling later fetches", async () => {
    mocks.getLoginMethods.mockResolvedValue({ ldap: false });
    await render({ enabled: false });
    expect(mocks.getLoginMethods).not.toHaveBeenCalled();

    await render({ enabled: true });
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(1);
    expect(seen.data).toEqual({ ldap: false });
  });

  test("a failed load retries twice before reporting an error", async () => {
    mocks.getLoginMethods.mockRejectedValue({ status: 500, message: "boom" });
    await render();
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(1);
    expect(seen.isError).toBe(false);

    await advance(1000);
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(2);
    expect(seen.isError).toBe(false);

    await advance(2000);
    await advance(100);
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(3);
    expect(seen.isError).toBe(true);
  });

  test("refetches when the window regains focus once the data is stale", async () => {
    mocks.getLoginMethods.mockResolvedValue({ ldap: true });
    await render();
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(1);

    /* 60 秒內資料還新鮮，切回分頁不重抓 */
    act(() => { focusManager.setFocused(false); });
    act(() => { focusManager.setFocused(true); });
    await advance(0);
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(1);

    await advance(61_000);
    act(() => { focusManager.setFocused(false); });
    act(() => { focusManager.setFocused(true); });
    await advance(0);
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(2);
  });

  test("does not refetch within the 60 second stale time", async () => {
    /* 快取要留得住，重新掛載才看得到 staleTime 的效果 */
    client = createQueryClient({ queries: { staleTime: 0, gcTime: 300_000 } });
    mocks.getLoginMethods.mockResolvedValue({ ldap: true });
    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await advance(0);
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(1);
    expect(seen.data).toEqual({ ldap: true });

    act(() => root.unmount());
    root = createRoot(host);
    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await advance(0);
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(1);
    expect(seen.data).toEqual({ ldap: true });
  });
});
