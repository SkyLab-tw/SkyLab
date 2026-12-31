// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import ResourcesPage from "./ResourcesPage";
import { resourceKeys } from "../../../queries/resources";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

/** session 端點失敗時機器清單仍顯示，但要提示練習機器可能未正確分組，且持續失敗不重複跳 */

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listMySessions: vi.fn(),
  listRequests: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock("../../../services/resources", () => ({ ResourcesService: { list: mocks.list } }));
vi.mock("../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: mocks.listMySessions } }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: { list: mocks.listRequests } }));
vi.mock("react-router-dom", () => ({ useNavigate: () => vi.fn() }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "student" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));

let root;
let host;
let client;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<ResourcesPage />, client)); });
  await flush();
}

async function refreshList() {
  await act(async () => { await client.refetchQueries({ queryKey: resourceKeys.mine }); });
  await flush();
}

const RESOURCE = {
  vmid: 101, name: "db-old", type: "qemu", status: "stopped", request_id: "r101",
  environment_type: "PostgreSQL", os_info: "Debian 12",
};

beforeEach(() => {
  vi.resetAllMocks();
  window.localStorage.clear();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue([RESOURCE]);
  mocks.listRequests.mockResolvedValue({ data: [] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  window.localStorage.clear();
});

describe("ResourcesPage sessions failure", () => {
  test("a first-load session failure still lists the machine but announces the grouping may be incomplete", async () => {
    mocks.listMySessions.mockRejectedValue(new Error("503"));
    await renderPage();

    expect(host.textContent).toContain("db-old");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error).toHaveBeenCalledWith("ResourcesPage.sessionsLoadFailed");
  });

  test("repeated session failures stay silent until a success, then announce again", async () => {
    mocks.listMySessions
      .mockRejectedValueOnce(new Error("503"))
      .mockRejectedValueOnce(new Error("503"))
      .mockResolvedValueOnce([])
      .mockRejectedValueOnce(new Error("503"));
    await renderPage();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);

    await refreshList();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);

    await refreshList();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);

    await refreshList();
    expect(mocks.toast.error).toHaveBeenCalledTimes(2);
  });

  test("a successful session load does not announce anything", async () => {
    mocks.listMySessions.mockResolvedValue([]);
    await renderPage();

    expect(mocks.toast.error).not.toHaveBeenCalled();
  });
});
