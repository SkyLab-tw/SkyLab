// @vitest-environment happy-dom
/*
 * ISO 清單讀取失敗時不能誤報「儲存區裡沒有映像」：卡片要顯示錯誤並提供重試，
 * 成功取得空清單時才顯示沒有 ISO。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const { service, toastApi, i18n } = vi.hoisted(() => ({
  i18n: { t: (key) => key, i18n: { language: "zh-TW" } },
  service: {
    getBootOptions: vi.fn(),
    updateBootOptions: vi.fn(),
    listIsoImages: vi.fn(),
  },
  toastApi: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("../../../../../services/resources", () => ({ ResourcesService: service }));
vi.mock("../../../../../hooks/useToast", () => ({ useToast: () => toastApi }));
vi.mock("../../../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => async () => false }));

import BootOptionsCard from "./BootOptionsCard";
import { withQueryClient } from "../../../../../queries/testing";

let host;
let root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const INITIAL = {
  vmid: 7,
  supports_boot_order: true,
  supports_cdrom: true,
  boot_order: ["scsi0", "net0"],
  boot_devices: [
    { key: "scsi0", kind: "disk", description: "disk" },
    { key: "net0", kind: "network", description: "net" },
    { key: "ide2", kind: "cdrom", description: "cdrom" },
  ],
  cdrom_iso: "",
  cdrom_slot: "ide2",
  iso_storage: "local",
};

async function renderCard() {
  service.getBootOptions.mockResolvedValue(INITIAL);
  await act(async () => root.render(withQueryClient(<BootOptionsCard vmid={7} canManage />)));
  await flush();
  await flush();
}

const buttonWith = (text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

test("a failed ISO list shows an error with retry, not noIsoImages, and retry recovers", async () => {
  service.listIsoImages
    .mockRejectedValueOnce(new Error("storage offline"))
    .mockResolvedValue([{ volid: "local:iso/a.iso", name: "a.iso", size: 1024 ** 3 }]);
  await renderCard();

  /* 卡片不卡在載入中，也不能誤報儲存區裡沒有映像 */
  expect(host.textContent).not.toContain("BootOptionsCard.loading");
  expect(host.textContent).toContain("BootOptionsCard.isoListFailed");
  expect(host.textContent).not.toContain("BootOptionsCard.noIsoImages");
  expect(toastApi.error).toHaveBeenCalledWith("storage offline");

  const retry = buttonWith("Error.retry");
  expect(retry).toBeTruthy();
  await act(async () => retry.click());
  await flush();
  await flush();

  expect(service.listIsoImages).toHaveBeenCalledTimes(2);
  expect(host.textContent).not.toContain("BootOptionsCard.isoListFailed");
  expect(host.textContent).not.toContain("BootOptionsCard.noIsoImages");
  expect([...host.querySelectorAll("option")].some((el) => el.value === "local:iso/a.iso")).toBe(true);
});

test("a successful empty ISO list shows noIsoImages", async () => {
  service.listIsoImages.mockResolvedValue([]);
  await renderCard();

  expect(host.textContent).toContain("BootOptionsCard.noIsoImages");
  expect(host.textContent).not.toContain("BootOptionsCard.isoListFailed");
});
