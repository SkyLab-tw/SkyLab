// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  configureSubnet: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock("../../services/setup", () => ({
  SetupService: { configureSubnet: mocks.configureSubnet },
}));
vi.mock("../../hooks/useToast", () => ({ useToast: () => mocks.toast }));

import { SubnetStep } from "./SetupPage";

let container;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.configureSubnet.mockReset();
  mocks.configureSubnet.mockResolvedValue({ total_ips: 253 });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

function inputByPlaceholder(key) {
  return container.querySelector(`input[placeholder="${key}"]`);
}

function typeInto(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  act(() => {
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function fillAndSubmit(platformIp) {
  typeInto(inputByPlaceholder("SetupPage.cidrPlaceholder"), "10.10.0.0/24");
  typeInto(inputByPlaceholder("SetupPage.gatewayPlaceholder"), "10.10.0.1");
  typeInto(inputByPlaceholder("SetupPage.gatewayVmIpPlaceholder"), "10.10.0.2");
  typeInto(inputByPlaceholder("SetupPage.platformIpPlaceholder"), platformIp);
  await act(async () => {
    container.querySelector("form").dispatchEvent(
      new Event("submit", { bubbles: true, cancelable: true }),
    );
  });
}

describe("SubnetStep 主系統 IP", () => {
  test("欄位為選填，填了就隨 payload 送出", async () => {
    const onSaved = vi.fn();
    act(() => root.render(<SubnetStep alreadyDone={false} onSaved={onSaved} />));

    const input = inputByPlaceholder("SetupPage.platformIpPlaceholder");
    expect(input).not.toBeNull();
    expect(input.required).toBe(false);
    expect(container.textContent).toContain("SetupPage.platformIpLabel");

    await fillAndSubmit(" 10.10.0.3 ");

    expect(mocks.configureSubnet).toHaveBeenCalledWith(
      expect.objectContaining({ gateway_vm_ip: "10.10.0.2", platform_ip: "10.10.0.3" }),
    );
    expect(onSaved).toHaveBeenCalledWith({ total_ips: 253 });
  });

  test("留空時送 null", async () => {
    act(() => root.render(<SubnetStep alreadyDone={false} onSaved={vi.fn()} />));

    await fillAndSubmit("");

    expect(mocks.configureSubnet).toHaveBeenCalledWith(
      expect.objectContaining({ platform_ip: null }),
    );
  });

  test("VLAN 欄輸入不成數字的內容時：送出時顯示錯誤而不呼叫後端", async () => {
    act(() => root.render(<SubnetStep alreadyDone={false} onSaved={vi.fn()} />));

    typeInto(inputByPlaceholder("SetupPage.cidrPlaceholder"), "10.10.0.0/24");
    typeInto(inputByPlaceholder("SetupPage.gatewayPlaceholder"), "10.10.0.1");
    typeInto(inputByPlaceholder("SetupPage.gatewayVmIpPlaceholder"), "10.10.0.2");
    /* 瀏覽器把不成數字的輸入（例如 1e）視為 badInput 且 value 為空字串，
       模擬這個狀態：狀態值仍是空字串，但 validity 標記壞輸入 */
    const vlanInput = inputByPlaceholder("SetupPage.vlanPlaceholder");
    Object.defineProperty(vlanInput, "validity", {
      value: { badInput: true },
      configurable: true,
    });
    await act(async () => {
      container.querySelector("form").dispatchEvent(
        new Event("submit", { bubbles: true, cancelable: true }),
      );
    });

    expect(mocks.configureSubnet).not.toHaveBeenCalled();
    expect(container.textContent).toContain("SetupPage.subnetInvalidVlan");
  });

  test("收合的進階設定填了不合法的起始埠：送出時顯示錯誤而不呼叫後端", async () => {
    act(() => root.render(<SubnetStep alreadyDone={false} onSaved={vi.fn()} />));

    const startInput = container.querySelector('input[aria-label="SetupPage.forwardPortPoolStart"]');
    typeInto(startInput, "80");
    typeInto(inputByPlaceholder("SetupPage.cidrPlaceholder"), "10.10.0.0/24");
    typeInto(inputByPlaceholder("SetupPage.gatewayPlaceholder"), "10.10.0.1");
    typeInto(inputByPlaceholder("SetupPage.gatewayVmIpPlaceholder"), "10.10.0.2");
    await act(async () => {
      container.querySelector("form").dispatchEvent(
        new Event("submit", { bubbles: true, cancelable: true }),
      );
    });

    expect(mocks.configureSubnet).not.toHaveBeenCalled();
    expect(container.textContent).toContain("SetupPage.subnetPortRangeInvalid");
  });
});
