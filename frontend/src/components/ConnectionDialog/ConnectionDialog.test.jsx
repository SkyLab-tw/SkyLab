// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { createTestQueryClient, withQueryClient } from "../../queries/testing";
import ConnectionDialog from "./ConnectionDialog";

const mocks = vi.hoisted(() => ({
  getTopology: vi.fn(),
  setupContext: vi.fn(),
  checkDomainAvailability: vi.fn(),
  onSubmit: vi.fn(),
  replacePublishedService: vi.fn(),
  onChanged: vi.fn(),
}));

vi.mock("../../services/firewall", () => ({
  getTopology: mocks.getTopology,
  replacePublishedService: mocks.replacePublishedService,
}));
vi.mock("../../services/reverseProxy", () => ({
  ReverseProxyService: {
    setupContext: mocks.setupContext,
    checkDomainAvailability: mocks.checkDomainAvailability,
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

const node = (vmid, name) => ({ key: String(vmid), vmid, name });
const NODES = [node(101, "web-01"), node(102, "db-01"), node(201, "other-01")];

let host;
let root;
let client;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  HTMLElement.prototype.scrollIntoView = () => {};
  vi.clearAllMocks();
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  client = createTestQueryClient();
  mocks.getTopology.mockResolvedValue({ nodes: [] });
  mocks.setupContext.mockResolvedValue({ enabled: false, zones: [] });
  mocks.checkDomainAvailability.mockResolvedValue({ available: true });
  mocks.onSubmit.mockResolvedValue({ ok: true });
  mocks.replacePublishedService.mockResolvedValue({});
  mocks.onChanged.mockReset();
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  document.body.innerHTML = "";
});

/* TanStack Query 的通知走 setTimeout(0)：先等一個 timer tick 再清 microtask */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function mount(props) {
  await act(async () => {
    root.render(withQueryClient(
      <ConnectionDialog
        onClose={vi.fn()}
        onDone={vi.fn()}
        onSubmit={mocks.onSubmit}
        {...props}
      />,
      client,
    ));
  });
  await flush();
}

/* 不帶 onSubmit：走預設送出（編輯走 replacePublishedService） */
async function mountWithoutSubmit(props) {
  await act(async () => {
    root.render(withQueryClient(
      <ConnectionDialog
        onClose={vi.fn()}
        onDone={vi.fn()}
        onChanged={mocks.onChanged}
        {...props}
      />,
      client,
    ));
  });
  await flush();
}

function setInputValue(input, value) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

function setSelectValue(select, value) {
  Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(select, value);
  select.dispatchEvent(new Event("change", { bubbles: true }));
}

function clickButton(text) {
  const button = [...document.querySelectorAll("button")].find((b) => b.textContent.includes(text));
  expect(button, `找不到按鈕 ${text}`).toBeTruthy();
  return button;
}

async function click(text) {
  await act(async () => { clickButton(text).click(); });
  await flush();
}

const dialog = () => document.querySelector("[data-guide='connection-dialog']");
const submitButton = () => dialog().querySelector("button[type='submit']");
const portInputs = () => [...dialog().querySelectorAll("[data-port-input]")];

test("拓撲讀取失敗時顯示載入失敗與重試，不說成沒有機器", async () => {
  mocks.getTopology.mockRejectedValue(new Error("topology down"));
  await mount({});
  await click("ConnectionDialog.intentPublish");
  expect(document.body.textContent).toContain("ConnectionDialog.nodesLoadFailed");
  expect(document.body.textContent).not.toContain("ConnectionDialog.noNodes");
  expect(document.body.textContent).not.toContain("ConnectionDialog.loadingNodes");
  expect(clickButton("ConnectionDialog.retry")).toBeTruthy();

  mocks.getTopology.mockResolvedValue({
    nodes: [{ node_type: "vm", vmid: 101, name: "web-01", can_manage: true }],
  });
  await click("ConnectionDialog.retry");
  const select = document.querySelector("#cd-vm");
  expect([...select.options].map((o) => o.value)).toContain("101");
});

test("已選的機器暫時不在清單裡時保留選擇，不換成清單第一台", async () => {
  await mount({ nodes: NODES, initialSource: "101", initialTarget: "102" });
  expect(document.querySelector("#cd-peer-source").value).toBe("101");
  expect(document.querySelector("#cd-peer-target").value).toBe("102");

  /* 某條 PVE 連線短暫列不出機器：清單只剩另一條連線的第一台 */
  await mount({ nodes: [node(201, "other-01")], initialSource: "101", initialTarget: "102" });
  expect(document.querySelector("#cd-peer-source").value).toBe("101");
  expect(document.querySelector("#cd-peer-target").value).toBe("102");
  expect(document.body.textContent).toContain("ConnectionDialog.machineUnavailable");
  expect(submitButton().disabled).toBe(true);

  await mount({ nodes: NODES, initialSource: "101", initialTarget: "102" });
  expect(document.querySelector("#cd-peer-source").value).toBe("101");
  expect(document.querySelector("#cd-peer-target").value).toBe("102");
  expect(document.body.textContent).not.toContain("ConnectionDialog.machineUnavailable");
  expect(submitButton().disabled).toBe(false);
});

test("入站選的機器暫時不在清單裡時保留 value，改選現有機器後送出用新機器", async () => {
  await mount({ nodes: NODES, initialSource: "internet", initialTarget: "102" });
  expect(document.querySelector("#cd-vm").value).toBe("102");

  await mount({ nodes: [node(201, "other-01")], initialSource: "internet", initialTarget: "102" });
  const select = document.querySelector("#cd-vm");
  expect(select.value).toBe("102");
  expect([...select.options].some((o) => o.value === "102" && o.disabled)).toBe(true);
  expect(document.body.textContent).toContain("ConnectionDialog.machineUnavailable");
  expect(submitButton().disabled).toBe(true);

  await act(async () => { setSelectValue(select, "201"); });
  await flush();
  expect(document.querySelector("#cd-vm").value).toBe("201");
  expect(document.body.textContent).not.toContain("ConnectionDialog.machineUnavailable");

  await act(async () => {
    setInputValue(portInputs()[0], "30022");
    setInputValue(portInputs()[1], "22");
  });
  await act(async () => { submitButton().click(); });
  await flush();
  expect(mocks.onSubmit).toHaveBeenCalledWith(expect.objectContaining({
    kind: "inbound",
    vmKey: "201",
    vmid: 201,
    publish: [{ port: 22, protocol: "tcp", mode: "port_forward", external_port: 30022 }],
  }));
});

test("網域環境還在載入時不先顯示對外 port 表單，載入完成後才用網址模式", async () => {
  let resolveSetup;
  mocks.setupContext.mockImplementation(() => new Promise((resolve) => { resolveSetup = resolve; }));
  await mount({ nodes: NODES, initialSource: "internet", initialTarget: "101" });
  expect(portInputs()).toHaveLength(0);
  expect(document.body.textContent).toContain("ConnectionDialog.loadingPublishMethods");
  expect(submitButton().disabled).toBe(true);

  await act(async () => {
    resolveSetup({ enabled: true, zones: [{ id: "z1", name: "example.edu" }] });
  });
  await flush();
  expect(document.querySelector("#cd-prefix")).toBeTruthy();
  expect(document.querySelector("#cd-domain-port").value).toBe("80");
  expect(portInputs()).toHaveLength(1);
});

test("切換發布方式時清掉上一種方式的錯誤與紅框", async () => {
  await mount({ nodes: NODES, initialSource: "internet", initialTarget: "101" });
  await act(async () => { submitButton().click(); });
  await flush();
  expect(document.body.textContent).toContain("ConnectionDialog.portsRequired");
  expect(portInputs()[0].getAttribute("aria-invalid")).toBe("true");

  await click("ConnectionDialog.modeFirewallOnly");
  expect(document.body.textContent).not.toContain("ConnectionDialog.portsRequired");
  expect(portInputs().every((input) => input.getAttribute("aria-invalid") !== "true")).toBe(true);
});

test("port 超出範圍時只標示有問題的那一列並把游標移到它", async () => {
  await mount({ nodes: NODES, initialSource: "101", initialTarget: "102" });
  await click("ConnectionDialog.addPort");
  await click("ConnectionDialog.addPort");
  expect(portInputs()).toHaveLength(3);
  await act(async () => {
    setInputValue(portInputs()[0], "80");
    setInputValue(portInputs()[1], "443");
    setInputValue(portInputs()[2], "70000");
  });
  await act(async () => { submitButton().click(); });
  await flush();
  expect(document.body.textContent).toContain("ConnectionDialog.portRangeError");
  expect(portInputs()[0].getAttribute("aria-invalid")).not.toBe("true");
  expect(portInputs()[1].getAttribute("aria-invalid")).not.toBe("true");
  expect(portInputs()[2].getAttribute("aria-invalid")).toBe("true");
  expect(document.activeElement).toBe(portInputs()[2]);
});

test("編輯對外 port 服務時預填原值，送出走替換端點而不是重新發布", async () => {
  await mountWithoutSubmit({
    nodes: NODES,
    fixedVmid: 101,
    fixedName: "web-01",
    service: { port: 22, protocol: "tcp", external_port: 30022 },
  });
  const inputs = portInputs();
  expect(inputs).toHaveLength(2);
  expect(inputs[0].value).toBe("30022");
  expect(inputs[1].value).toBe("22");

  await act(async () => { submitButton().click(); });
  await flush();
  expect(mocks.replacePublishedService).toHaveBeenCalledWith(
    101,
    { port: 22, protocol: "tcp" },
    { port: 22, protocol: "tcp", mode: "port_forward", external_port: 30022 },
  );
});

test("編輯網址服務時把完整網域拆回開頭與 zone，網址沒變不擋送出", async () => {
  mocks.setupContext.mockResolvedValue({ enabled: true, zones: [{ id: "z1", name: "example.edu" }] });
  await mountWithoutSubmit({
    nodes: NODES,
    fixedVmid: 101,
    fixedName: "web-01",
    service: { port: 80, protocol: "tcp", domain: "app.example.edu", enable_https: true },
  });
  expect(document.querySelector("#cd-domain-port").value).toBe("80");
  expect(document.querySelector("#cd-prefix").value).toBe("app");
  expect(document.querySelector("#cd-zone").value).toBe("z1");
  expect(submitButton().disabled).toBe(false);

  await act(async () => { submitButton().click(); });
  await flush();
  expect(mocks.replacePublishedService).toHaveBeenCalledWith(
    101,
    { port: 80, protocol: "tcp" },
    expect.objectContaining({ port: 80, mode: "domain", domain: "app.example.edu" }),
  );
});

test("編輯網址時同時有短與長結尾的 zone，拆開頭要取名稱最長的結尾", async () => {
  mocks.setupContext.mockResolvedValue({
    enabled: true,
    zones: [
      { id: "z1", name: "example.edu" },
      { id: "z2", name: "lab.example.edu" },
    ],
  });
  await mountWithoutSubmit({
    nodes: NODES,
    fixedVmid: 101,
    fixedName: "web-01",
    service: { port: 80, protocol: "tcp", domain: "app.lab.example.edu", enable_https: true },
  });
  expect(document.querySelector("#cd-prefix").value).toBe("app");
  expect(document.querySelector("#cd-zone").value).toBe("z2");
  expect(submitButton().disabled).toBe(false);
});

test("編輯網址時原網域的結尾不在清單裡，提示原本的網域已不在清單裡", async () => {
  mocks.setupContext.mockResolvedValue({ enabled: true, zones: [{ id: "z1", name: "example.edu" }] });
  await mountWithoutSubmit({
    nodes: NODES,
    fixedVmid: 101,
    fixedName: "web-01",
    service: { port: 80, protocol: "tcp", domain: "app.old.example", enable_https: true },
  });
  expect(document.body.textContent).toContain("ConnectionDialog.domainZoneMissing");
  expect(document.querySelector("#cd-zone").value).toBe("z1");
  expect(document.querySelector("#cd-prefix").value).toBe("");
});

test("送出逾時時提示可能仍在處理並通知重抓，不當成確定失敗", async () => {
  mocks.onSubmit.mockResolvedValue({
    ok: false,
    error: { key: "ConnectionDialog.createFailed", text: "api.requestTimeout", timeout: true },
  });
  await mount({
    nodes: NODES,
    initialSource: "internet",
    initialTarget: "101",
    onChanged: mocks.onChanged,
  });
  await act(async () => {
    setInputValue(portInputs()[0], "30022");
    setInputValue(portInputs()[1], "22");
  });
  await act(async () => { submitButton().click(); });
  await flush();
  expect(document.body.textContent).toContain("ConnectionDialog.timeoutMayStillApply");
  expect(mocks.onChanged).toHaveBeenCalled();
});

test("部分發布成功後逾時時，先移除已成功的列並顯示逾時提示，只通知重抓一次", async () => {
  mocks.onSubmit.mockResolvedValue({
    ok: false,
    partialDone: 1,
    published: ["22/tcp"],
    error: {
      key: "ConnectionDialog.partialFailed",
      timeout: true,
      params: { done: 1, port: "80/tcp" },
    },
  });
  await mount({
    nodes: NODES,
    initialSource: "internet",
    initialTarget: "101",
    onChanged: mocks.onChanged,
  });
  await click("ConnectionDialog.addMapping");
  await act(async () => {
    setInputValue(portInputs()[0], "30022");
    setInputValue(portInputs()[1], "22");
    setInputValue(portInputs()[2], "30080");
    setInputValue(portInputs()[3], "80");
  });
  await act(async () => { submitButton().click(); });
  await flush();

  expect(portInputs()).toHaveLength(2);
  expect(portInputs()[0].value).toBe("30080");
  expect(portInputs()[1].value).toBe("80");
  expect(document.body.textContent).toContain("ConnectionDialog.timeoutMayStillApply");
  expect(mocks.onChanged).toHaveBeenCalledTimes(1);
});

test("編輯對外服務替換逾時時提示可能仍在處理並通知重抓", async () => {
  await mountWithoutSubmit({
    nodes: NODES,
    fixedVmid: 101,
    fixedName: "web-01",
    service: { port: 22, protocol: "tcp", external_port: 30022 },
  });
  mocks.replacePublishedService.mockRejectedValue({
    status: 408,
    timeout: true,
    message: "api.requestTimeout",
  });
  await act(async () => { submitButton().click(); });
  await flush();
  expect(mocks.replacePublishedService).toHaveBeenCalledWith(
    101,
    { port: 22, protocol: "tcp" },
    { port: 22, protocol: "tcp", mode: "port_forward", external_port: 30022 },
  );
  expect(document.body.textContent).toContain("ConnectionDialog.timeoutMayStillApply");
  expect(mocks.onChanged).toHaveBeenCalled();
});
