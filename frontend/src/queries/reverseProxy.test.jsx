// @vitest-environment happy-dom
import { act } from "react";
import { beforeEach, describe, expect, test, vi } from "vitest";

import { withQueryClient } from "./testing";
import { usableZones, useReverseProxySetupContextQuery } from "./reverseProxy";
import { flush, root, setupRoot } from "../testUtils";

const mocks = vi.hoisted(() => ({ setupContext: vi.fn() }));
vi.mock("../services/reverseProxy", () => ({ ReverseProxyService: { setupContext: mocks.setupContext } }));

let seen;

function Probe({ enabled }) {
  const query = useReverseProxySetupContextQuery({ enabled });
  seen = { data: query.data, isError: query.isError };
  return null;
}

beforeEach(() => {
  vi.resetAllMocks();
});

setupRoot();

describe("usableZones", () => {
  test("only an enabled context exposes its zones", () => {
    expect(usableZones({ enabled: true, zones: [{ id: "z1" }] })).toEqual([{ id: "z1" }]);
    expect(usableZones({ enabled: false, zones: [{ id: "z1" }] })).toEqual([]);
    expect(usableZones({ enabled: true })).toEqual([]);
    expect(usableZones(undefined)).toEqual([]);
  });
});

describe("useReverseProxySetupContextQuery", () => {
  test("loads the setup context", async () => {
    mocks.setupContext.mockResolvedValue({ enabled: true, zones: [] });
    await act(async () => { root.render(withQueryClient(<Probe />)); });
    await flush();
    expect(seen.data).toEqual({ enabled: true, zones: [] });
  });
});
