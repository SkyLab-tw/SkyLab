// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { deferred, flush } from "../../testUtils";

const mocks = vi.hoisted(() => ({ getStatus: vi.fn() }));
vi.mock("../../services/setup", () => ({ SetupService: { getStatus: mocks.getStatus } }));

const INCOMPLETE = { completed: false, steps: { admin: false, proxmox: false, subnet: false } };
const COMPLETED = { completed: true, steps: { admin: true, proxmox: true, subnet: true } };

/* fetchSetupStatus／markSetupCompleted 用的是 App 唯一的 queryClient：每個測試重新載入模組拿一個新的 */
let mod;
let queryClient;
let withQueryClient;
let host;
let root;
let seen;

function Probe({ name }) {
  const value = mod.useSetupStatus();
  seen[name] = value;
  return null;
}

async function mount(ui) {
  await act(async () => { root.render(withQueryClient(ui, queryClient)); });
}

beforeEach(async () => {
  vi.resetAllMocks();
  vi.resetModules();
  mod = await import("./useSetupStatus");
  ({ queryClient } = await import("../../queries/queryClient"));
  ({ withQueryClient } = await import("../../queries/testing"));
  seen = {};
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  queryClient.clear();
});

describe("useSetupStatus", () => {
  test("backend unreachable: not loading, no status, setup not required; refresh asks again", async () => {
    mocks.getStatus.mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(COMPLETED);
    await mount(<Probe name="setup" />);
    await flush();
    expect(seen.setup.loading).toBe(false);
    expect(seen.setup.status).toBeNull();
    expect(seen.setup.setupRequired).toBe(false);
    expect(seen.setup.error).toMatchObject({ message: "offline" });

    let refreshed;
    await act(async () => { refreshed = seen.setup.refresh(); });
    await flush();
    await expect(refreshed).resolves.toEqual(COMPLETED);
    expect(seen.setup).toMatchObject({ status: COMPLETED, loading: false, error: null, setupRequired: false });
    expect(mocks.getStatus).toHaveBeenCalledTimes(2);
  });

  test("refresh resolves null when the retry fails as well", async () => {
    mocks.getStatus.mockRejectedValue(new Error("offline"));
    await mount(<Probe name="setup" />);
    await flush();

    let refreshed;
    await act(async () => { refreshed = seen.setup.refresh(); });
    await flush();
    await expect(refreshed).resolves.toBeNull();
    expect(seen.setup.error).toMatchObject({ message: "offline" });
  });

  test("markSetupCompleted updates mounted hooks without calling the API", async () => {
    mocks.getStatus.mockResolvedValue(INCOMPLETE);
    await mount(<><Probe name="login" /><Probe name="setup" /></>);
    await flush();
    expect(seen.login.setupRequired).toBe(true);

    act(() => { mod.markSetupCompleted(); });
    await flush();
    expect(seen.login.status).toEqual({ ...INCOMPLETE, completed: true });
    expect(seen.login.setupRequired).toBe(false);
    expect(seen.setup.setupRequired).toBe(false);
    expect(mocks.getStatus).toHaveBeenCalledTimes(1);
  });

  test("markSetupCompleted before any status was fetched still marks it completed", async () => {
    act(() => { mod.markSetupCompleted(); });
    await mount(<Probe name="login" />);
    await flush();
    expect(seen.login.status).toEqual({ steps: { admin: true, proxmox: false, subnet: false }, completed: true });
    expect(seen.login.loading).toBe(false);
    expect(mocks.getStatus).not.toHaveBeenCalled();
  });

  test("markSetupCompleted survives the clear() that the wizard's auto-login triggers", async () => {
    mocks.getStatus.mockResolvedValue(INCOMPLETE);
    await mount(<Probe name="setup" />);
    await flush();

    act(() => { mod.markSetupCompleted(); });
    act(() => root.render(withQueryClient(<></>, queryClient)));
    queryClient.clear();
    await mount(<Probe name="login" />);
    expect(seen.login).toMatchObject({ status: { ...INCOMPLETE, completed: true }, setupRequired: false });
    await flush();
    expect(mocks.getStatus).toHaveBeenCalledTimes(1);
  });
});

describe("fetchSetupStatus", () => {
  test("shares one request, returns the cached status afterwards, and force asks again", async () => {
    const first = deferred();
    mocks.getStatus.mockReturnValueOnce(first.promise).mockResolvedValueOnce(COMPLETED);

    const a = mod.fetchSetupStatus();
    const b = mod.fetchSetupStatus();
    first.resolve(INCOMPLETE);
    await expect(a).resolves.toEqual(INCOMPLETE);
    await expect(b).resolves.toEqual(INCOMPLETE);
    expect(mocks.getStatus).toHaveBeenCalledTimes(1);

    await expect(mod.fetchSetupStatus()).resolves.toEqual(INCOMPLETE);
    expect(mocks.getStatus).toHaveBeenCalledTimes(1);

    await expect(mod.fetchSetupStatus({ force: true })).resolves.toEqual(COMPLETED);
    expect(mocks.getStatus).toHaveBeenCalledTimes(2);
  });
});
