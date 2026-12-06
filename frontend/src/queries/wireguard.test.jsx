// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { createQueryClient } from "./queryClient";
import { withQueryClient } from "./testing";
import { useManualWireGuardConfigQuery, useWireGuardCacheUpdater } from "./wireguard";

const mocks = vi.hoisted(() => ({ getManualConfig: vi.fn() }));
vi.mock("../services/wireguard", () => ({ WireGuardService: mocks }));

const ACTIVE = { configured: true, active: true, interface_address: "10.250.0.2/32" };
const IDLE = { configured: true, active: false, interface_address: "10.250.0.2/32" };

let host;
let root;
let client;
let seen;

/* useQuery 的結果是存取追蹤的：欄位要在 render 期間讀過，資料變了才會重繪 */
function Probe({ enabled }) {
  const query = useManualWireGuardConfigQuery({ enabled });
  seen = { status: query.data, cache: useWireGuardCacheUpdater() };
  return null;
}

async function render(ui) {
  await act(async () => { root.render(withQueryClient(ui, client)); });
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  client = createQueryClient({ queries: { staleTime: 0, gcTime: 0, refetchOnWindowFocus: false } });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
  vi.useRealTimers();
});

describe("manual WireGuard config queries", () => {
  test("the status is not read until the dialog asks for it", async () => {
    mocks.getManualConfig.mockResolvedValue(IDLE);

    await render(<Probe enabled={false} />);
    expect(mocks.getManualConfig).not.toHaveBeenCalled();

    await render(<Probe enabled />);
    expect(seen.status).toEqual(IDLE);
  });

  test("an active lease is re-read every 30 seconds until it lapses", async () => {
    mocks.getManualConfig
      .mockResolvedValueOnce(ACTIVE)
      .mockResolvedValueOnce(ACTIVE)
      .mockResolvedValue(IDLE);

    await render(<Probe enabled />);
    expect(mocks.getManualConfig).toHaveBeenCalledTimes(1);

    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(mocks.getManualConfig).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(mocks.getManualConfig).toHaveBeenCalledTimes(3);
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });
    expect(seen.status).toEqual(IDLE);

    /* 沒在啟用中就沒有會變的東西，不必輪詢 */
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
    expect(mocks.getManualConfig).toHaveBeenCalledTimes(3);
  });

  test("setManualConfig swaps in the status a write returned, without refetching", async () => {
    mocks.getManualConfig.mockResolvedValue(ACTIVE);
    await render(<Probe enabled />);

    await act(async () => { await seen.cache.setManualConfig(IDLE); });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });

    expect(seen.status).toEqual(IDLE);
    expect(mocks.getManualConfig).toHaveBeenCalledTimes(1);
  });

  test("refreshManualConfig reads the status again after activating", async () => {
    mocks.getManualConfig.mockResolvedValueOnce(IDLE).mockResolvedValue(ACTIVE);
    await render(<Probe enabled />);

    await act(async () => { await seen.cache.refreshManualConfig(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(10); });

    expect(seen.status).toEqual(ACTIVE);
    expect(mocks.getManualConfig).toHaveBeenCalledTimes(2);
  });
});
