// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { withQueryClient } from "./testing";
import { useMySpecChangeRequestsQuery } from "./specChangeRequests";

const mocks = vi.hoisted(() => ({ listMy: vi.fn() }));
vi.mock("../services/specChangeRequests", () => ({ SpecChangeRequestsService: { listMy: mocks.listMy } }));

let host;
let root;
let seen;

function Probe() {
  const query = useMySpecChangeRequestsQuery();
  seen = { data: query.data, isError: query.isError };
  return null;
}

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("useMySpecChangeRequestsQuery", () => {
  test("取自己的規格調整申請並把 query 的 signal 往下傳給 service", async () => {
    mocks.listMy.mockResolvedValue({ data: [{ id: "s1", status: "pending" }], count: 1 });

    await act(async () => { root.render(withQueryClient(<Probe />)); });
    await flush();

    expect(mocks.listMy).toHaveBeenCalledTimes(1);
    expect(mocks.listMy.mock.calls[0][0]).toHaveProperty("signal");
    expect(mocks.listMy.mock.calls[0][0].signal).toBeInstanceOf(AbortSignal);
    expect(seen.data).toEqual([{ id: "s1", status: "pending" }]);
  });

  test("service 回傳沒有 data 時回空陣列", async () => {
    mocks.listMy.mockResolvedValue({});

    await act(async () => { root.render(withQueryClient(<Probe />)); });
    await flush();

    expect(seen.data).toEqual([]);
  });
});
