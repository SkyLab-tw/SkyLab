// @vitest-environment happy-dom
/*
 * 轉移擁有者對話框的「保留開關機權限」：擁有者轉移時預設保留自己的權限；
 * 管理員代為轉移時保留的對象是原擁有者，預設不勾選，文案也要寫原擁有者。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const { service, toastApi, navigate } = vi.hoisted(() => ({
  service: {
    addShare: vi.fn(),
    removeShare: vi.fn(),
    transferOwnership: vi.fn(),
  },
  toastApi: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  navigate: vi.fn(),
}));

vi.mock("react-i18next", async (original) => ({
  ...await original(),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));
vi.mock("react-router-dom", () => ({ useNavigate: () => navigate }));
vi.mock("../../../../../services/resources", () => ({ ResourcesService: service }));
vi.mock("../../../../../hooks/useToast", () => ({ useToast: () => toastApi }));
vi.mock("../../../../../hooks/useDialogPresence", () => ({
  default: (value) => ({ open: Boolean(value), item: value || null, closing: false }),
}));
vi.mock("../../../../../components/ConfirmDialog/ConfirmProvider", () => ({
  useConfirm: () => async () => false,
}));
vi.mock("../../../../../components/MIcon", () => ({ default: () => null }));
vi.mock("../../../../../components/LoadingState/LoadingState", () => ({ default: () => null }));
vi.mock("../../../../../components/Modal/Modal", () => ({
  default: ({ as: Tag = "div", onSubmit, title, description, children, actions }) => (
    <Tag role="dialog" onSubmit={onSubmit}>
      <h2>{title}</h2>
      {description && <p>{description}</p>}
      {children}
      <div>{actions}</div>
    </Tag>
  ),
}));
vi.mock("../../../../../queries/resourceDetail", () => ({
  useQueryErrorEffect: () => {},
  useResourceDetailCacheUpdater: () => ({ invalidateShares: vi.fn() }),
  useSharesQuery: () => ({ data: [], isPending: false, isFetching: false }),
}));
vi.mock("../../../../../queries/resources", () => ({
  resourceKeys: Object.freeze({ mine: ["resources", "mine"], everyone: ["resources", "everyone"] }),
  useResourceCacheUpdater: () => ({ remove: vi.fn(), invalidate: vi.fn() }),
}));

import SharingCard from "./SharingCard";

let host;
let root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderCard(accessRole) {
  await act(async () => {
    root.render(
      <SharingCard
        vmid={105}
        resource={{ vmid: 105, name: "lab-01", access_role: accessRole }}
        backTo="/my-resources"
      />,
    );
  });
  await flush();
}

const button = (text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
const dialog = () => host.querySelector('form[role="dialog"]');
const checkbox = () => dialog()?.querySelector('input[type="checkbox"]');
const keepAccessLabel = () => checkbox()?.closest("label")?.textContent.trim();

async function openTransfer() {
  await act(async () => { button("SharingCard.transferButton").click(); });
  await flush();
}

async function setInput(id, value) {
  const input = host.querySelector(`#${id}`);
  const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  await act(async () => {
    setValue.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function submitTransfer() {
  await act(async () => {
    dialog().dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();
}

async function fillAndSubmit() {
  await setInput("xfer-email", "new@example.edu");
  await setInput("xfer-confirm", "lab-01");
  await submitTransfer();
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  service.transferOwnership.mockResolvedValue({ message: "ok" });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

test("owner: transfer keeps the owner's own access by default", async () => {
  await renderCard("owner");

  expect(host.textContent).toMatch(/SharingCard\.transferZoneDesc(?!Admin)/);
  expect(host.textContent).not.toContain("SharingCard.transferZoneDescAdmin");

  await openTransfer();
  expect(dialog().textContent).toMatch(/SharingCard\.transferDesc(?!Admin)/);
  expect(dialog().textContent).not.toContain("SharingCard.transferDescAdmin");
  expect(checkbox().checked).toBe(true);
  expect(keepAccessLabel()).toBe("SharingCard.keepAccess");

  await fillAndSubmit();
  expect(service.transferOwnership).toHaveBeenCalledWith(105, "new@example.edu", true);
});

test("admin: transfer does not keep the previous owner's access by default", async () => {
  await renderCard("admin");

  expect(host.textContent).toContain("SharingCard.transferZoneDescAdmin");
  expect(host.textContent).not.toMatch(/SharingCard\.transferZoneDesc(?!Admin)/);

  await openTransfer();
  expect(dialog().textContent).toContain("SharingCard.transferDescAdmin");
  expect(dialog().textContent).not.toMatch(/SharingCard\.transferDesc(?!Admin)/);
  expect(checkbox().checked).toBe(false);
  expect(keepAccessLabel()).toBe("SharingCard.keepAccessPreviousOwner");

  await fillAndSubmit();
  expect(service.transferOwnership).toHaveBeenCalledWith(105, "new@example.edu", false);
});
