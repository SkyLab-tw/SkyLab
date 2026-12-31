// @vitest-environment happy-dom
/*
 * 開機順序與 ISO 是兩個各自儲存的區塊：掛載 ISO 成功後，
 * 還沒儲存的開機順序草稿不能被清掉；反過來存順序也不該清掉選好的 ISO。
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
  service.listIsoImages.mockResolvedValue([{ volid: "local:iso/a.iso", name: "a.iso", size: 1024 ** 3 }]);
  service.updateBootOptions.mockImplementation(async (_vmid, body) => ({ ...INITIAL, ...body }));
  await act(async () => root.render(withQueryClient(<BootOptionsCard vmid={7} canManage />)));
  await flush();
  await flush();
}

const buttonWith = (text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
const saveButton = () => buttonWith("BootOptionsCard.saveBootOrder");
/* 順序清單是畫面上唯一用 <code> 的地方 */
const orderCodes = () => [...host.querySelectorAll("code")].map((el) => el.textContent);

async function click(element) {
  await act(async () => element.click());
  await flush();
}

async function chooseIso(volid) {
  const select = host.querySelector("select");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(select, volid);
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await flush();
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

test("mounting an ISO keeps an unsaved boot order draft", async () => {
  await renderCard();
  expect(saveButton().disabled).toBe(true);

  /* 把第一個裝置往下移：順序變成 net0, scsi0，儲存鈕亮起 */
  await click(host.querySelectorAll('button[title="BootOptionsCard.moveDown"]')[0]);
  expect(saveButton().disabled).toBe(false);
  expect(orderCodes()).toEqual(["net0", "scsi0"]);

  await chooseIso("local:iso/a.iso");
  await click(buttonWith("BootOptionsCard.mount"));

  expect(service.updateBootOptions).toHaveBeenCalledWith(7, { cdrom_iso: "local:iso/a.iso" });
  /* 掛載成功後順序草稿還在：順序沒跳回舊值，儲存鈕還亮著 */
  expect(orderCodes()).toEqual(["net0", "scsi0"]);
  expect(saveButton().disabled).toBe(false);
  expect(host.textContent).toContain("BootOptionsCard.isoMounted");
});

test("saving the boot order keeps the chosen ISO selection", async () => {
  await renderCard();

  await chooseIso("local:iso/a.iso");
  await click(host.querySelectorAll('button[title="BootOptionsCard.moveDown"]')[0]);

  await click(saveButton());
  expect(service.updateBootOptions).toHaveBeenCalledWith(7, { boot_order: ["net0", "scsi0"] });

  /* 順序存完後選好的 ISO 還在，掛載鈕還能按 */
  expect(host.querySelector("select").value).toBe("local:iso/a.iso");
  expect(buttonWith("BootOptionsCard.mount").disabled).toBe(false);
});
