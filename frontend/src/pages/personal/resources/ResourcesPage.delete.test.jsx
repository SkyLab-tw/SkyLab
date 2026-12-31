// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import ResourcesPage from "./ResourcesPage";
import { withQueryClient } from "../../../queries/testing";

/**
 * 刪除機器改成移到資源回收桶：後端回 trashed=true 時提示「已移到資源回收桶」，
 * 機器立刻從清單消失；trashed=false（孤兒紀錄清理）照舊是排進刪除佇列的提示。
 */

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  remove: vi.fn(),
  listMySessions: vi.fn(),
  listRequests: vi.fn(),
  confirm: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
  t: (key) => key,
}));

vi.mock("../../../services/resources", () => ({ ResourcesService: { list: mocks.list, delete: mocks.remove } }));
vi.mock("../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: mocks.listMySessions } }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: { list: mocks.listRequests } }));
vi.mock("react-router-dom", () => ({ useNavigate: () => vi.fn() }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "student" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));
vi.mock("../../../components/PowerMenu/PowerMenu", () => ({
  default: ({ onDeleteClick }) => (
    onDeleteClick ? <button type="button" data-action="delete-row" onClick={onDeleteClick}>delete</button> : null
  ),
}));

const machine = {
  vmid: 132,
  name: "web-lab-01",
  status: "stopped",
  node: "pve-01",
  type: "qemu",
  can_control: true,
  can_delete: true,
  machine_kind: "personal",
};

let root;
let host;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const rowOf = (name) => [...host.querySelectorAll("tbody tr")].find((tr) => tr.textContent.includes(name));

async function deleteRow(name) {
  const menuButton = rowOf(name).querySelector('button[aria-label="ResourceRow.moreActions"]');
  await act(async () => { menuButton.click(); });
  await act(async () => { host.querySelector('button[data-action="delete-row"]').click(); });
  await flush();
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue([machine]);
  mocks.listMySessions.mockResolvedValue([]);
  mocks.listRequests.mockResolvedValue({ data: [] });
  mocks.confirm.mockResolvedValue(true);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("ResourcesPage delete", () => {
  test("the confirmation explains the recycle bin; a trashed machine leaves the list with a recycle-bin toast", async () => {
    mocks.remove.mockResolvedValue({ trashed: true, status: "completed" });
    await act(async () => { root.render(withQueryClient(<ResourcesPage />)); });
    await flush();

    await deleteRow("web-lab-01");

    /* 學生看不到 VMID，用不帶 VMID 的那句 */
    expect(mocks.confirm).toHaveBeenCalledWith(expect.objectContaining({
      message: "ResourceRow.confirmDeleteDescNoVmid",
      danger: true,
    }));
    expect(mocks.remove).toHaveBeenCalledWith(132);
    expect(mocks.toast.success).toHaveBeenCalledWith("TrashToast.moved", expect.objectContaining({ action: expect.objectContaining({ label: "TrashToast.undo" }) }));
    expect(rowOf("web-lab-01")).toBeUndefined();
  });

  test("a delete that is not trashed (orphan clean-up) keeps the queued toast", async () => {
    mocks.remove.mockResolvedValue({ trashed: false, status: "pending" });
    await act(async () => { root.render(withQueryClient(<ResourcesPage />)); });
    await flush();

    await deleteRow("web-lab-01");

    expect(mocks.toast.success).toHaveBeenCalledWith("ResourceRow.deleteQueued");
    expect(mocks.toast.success).not.toHaveBeenCalledWith("TrashToast.moved", expect.anything());
    expect(mocks.toast.success).toHaveBeenCalledTimes(1);
  });
});
