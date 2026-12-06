// @vitest-environment happy-dom
/* 資源頁的「WireGuard 設定檔」按鈕：按了才掛上對話框（沒按之前不會去問後端），關掉就卸載 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import ResourcesPage from "./ResourcesPage";
import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listMySessions: vi.fn(),
  listRequests: vi.fn(),
  t: (key) => key,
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
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../hooks/useDialogPresence", () => ({
  default: (value) => ({ open: Boolean(value), item: value || null, closing: false }),
}));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <div>{children}</div> }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));
vi.mock("./WireGuardConfigDialog", () => ({
  default: ({ onClose }) => (
    <div role="dialog" data-testid="wireguard-dialog">
      <button type="button" onClick={onClose}>close-dialog</button>
    </div>
  ),
}));

let root;
let host;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const dialog = () => host.querySelector("[data-testid='wireguard-dialog']");
const button = (label) => [...host.querySelectorAll("button")].find((el) => el.textContent.includes(label));

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue([]);
  mocks.listMySessions.mockResolvedValue([]);
  mocks.listRequests.mockResolvedValue({ data: [] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

test("the WireGuard config button opens the dialog and closing unmounts it", async () => {
  await act(async () => { root.render(withQueryClient(<ResourcesPage />)); });
  await flush();
  expect(dialog()).toBeNull();

  await act(async () => { button("ResourcesPage.wireGuardConfig").click(); });
  expect(dialog()).not.toBeNull();

  await act(async () => { button("close-dialog").click(); });
  expect(dialog()).toBeNull();
});
