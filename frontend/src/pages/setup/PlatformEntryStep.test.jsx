// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import PlatformEntryStep from "./PlatformEntryStep";
import { setupKeys } from "../../queries/setup";
import { createTestQueryClient, withQueryClient } from "../../queries/testing";

const mocks = vi.hoisted(() => ({
  getPlatformEntry: vi.fn(),
  savePlatformEntry: vi.fn(),
  testPlatformEntryUpstream: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../services/setup", () => ({
  SetupService: {
    getPlatformEntry: mocks.getPlatformEntry,
    savePlatformEntry: mocks.savePlatformEntry,
    testPlatformEntryUpstream: mocks.testPlatformEntryUpstream,
  },
}));
vi.mock("../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../components/LoadingState/LoadingState", () => ({
  LoadingSpinner: () => <div data-testid="spinner" />,
}));

const ENTRY = {
  enabled: false,
  domain: "",
  upstream_host: "",
  upstream_port: 8082,
  enable_https: false,
  dns_proxied: false,
  certificate_configured: false,
  gateway_host: "10.0.0.2",
};

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

let host;
let root;
let client;
let onSaved;

beforeEach(() => {
  vi.resetAllMocks();
  sessionStorage.clear();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  client = createTestQueryClient();
  onSaved = vi.fn();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
});

async function renderStep(gatewayReady) {
  await act(async () => {
    root.render(withQueryClient(
      <PlatformEntryStep gatewayReady={gatewayReady} onSaved={onSaved} onSkip={vi.fn()} onBack={vi.fn()} onNext={vi.fn()} />,
      client,
    ));
  });
  await flush();
}

const input = (placeholder) => host.querySelector(`input[placeholder='${placeholder}']`);

function typeInto(el, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  act(() => {
    setter.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((button) => button.textContent.includes(text));
}

async function submitForm() {
  await act(async () => {
    host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();
}

async function unmountStep() {
  await act(async () => {
    root.render(null);
  });
}

describe("PlatformEntryStep", () => {
  test("載入中時 spinner 旁邊有讀屏可讀的狀態", async () => {
    mocks.getPlatformEntry.mockReturnValue(new Promise(() => {}));
    await renderStep(true);
    const status = host.querySelector('[role="status"]');
    expect(status).not.toBeNull();
    expect(status.getAttribute("aria-label")).toBe("GatewayPage.platformLoading");
    expect(status.querySelector("[data-testid='spinner']")).not.toBeNull();
  });

  test("does not read the settings before the Gateway step is done", async () => {
    await renderStep(false);
    expect(mocks.getPlatformEntry).not.toHaveBeenCalled();
    expect(host.textContent).toContain("SetupPage.platformNeedsGateway");
  });

  test("a failed read shows its error with back / skip", async () => {
    mocks.getPlatformEntry.mockRejectedValue(new Error("gateway unreachable"));
    await renderStep(true);
    expect(host.querySelector("[data-testid='spinner']")).toBeNull();
    expect(host.textContent).toContain("gateway unreachable");
    expect(host.querySelector("form")).toBeNull();
  });

  test("saving keeps what was submitted and treats the step as done", async () => {
    mocks.getPlatformEntry.mockResolvedValue(ENTRY);
    const saved = { ...ENTRY, enabled: true, domain: "skylab.example.com", upstream_host: "192.168.100.20" };
    mocks.savePlatformEntry.mockResolvedValue(saved);
    await renderStep(true);

    typeInto(input("skylab.example.com"), "skylab.example.com");
    typeInto(input("192.168.100.20"), "192.168.100.20");
    await act(async () => {
      host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();

    expect(mocks.savePlatformEntry).toHaveBeenCalledWith({
      enabled: true,
      domain: "skylab.example.com",
      upstream_host: "192.168.100.20",
      upstream_port: 8082,
      enable_https: false,
      dns_proxied: false,
    });
    expect(onSaved).toHaveBeenCalledWith(saved);
    expect(client.getQueryData(setupKeys.platformEntry)).toEqual(saved);
    expect(input("skylab.example.com").value).toBe("skylab.example.com");
    expect(host.textContent).toContain("SetupPage.platformDoneNotice");
    expect(mocks.getPlatformEntry).toHaveBeenCalledTimes(1);
  });

  test("leaving the step while saving does not advance, but the result still lands in the cache", async () => {
    mocks.getPlatformEntry.mockResolvedValue(ENTRY);
    const save = deferred();
    mocks.savePlatformEntry.mockReturnValue(save.promise);
    const saved = { ...ENTRY, enabled: true, domain: "skylab.example.com", upstream_host: "192.168.100.20" };
    await renderStep(true);

    typeInto(input("skylab.example.com"), "skylab.example.com");
    typeInto(input("192.168.100.20"), "192.168.100.20");
    await submitForm();
    expect(mocks.savePlatformEntry).toHaveBeenCalledTimes(1);

    await unmountStep();
    await act(async () => {
      save.resolve(saved);
    });
    await flush();

    expect(onSaved).toHaveBeenCalledWith(saved);
    expect(mocks.toast.success).toHaveBeenCalledWith("SetupPage.platformSaved");
  });

  test("a save that fails after leaving the step is reported by toast", async () => {
    mocks.getPlatformEntry.mockResolvedValue(ENTRY);
    const save = deferred();
    mocks.savePlatformEntry.mockReturnValue(save.promise);
    await renderStep(true);

    typeInto(input("skylab.example.com"), "skylab.example.com");
    typeInto(input("192.168.100.20"), "192.168.100.20");
    await submitForm();
    expect(mocks.savePlatformEntry).toHaveBeenCalledTimes(1);

    await unmountStep();
    await act(async () => {
      save.reject(new Error("upstream unreachable"));
    });
    await flush();

    expect(onSaved).not.toHaveBeenCalled();
    expect(mocks.toast.error).toHaveBeenCalledWith("upstream unreachable");
  });

  test("an already-configured certificate can be changed from this step", async () => {
    const entry = { ...ENTRY, enable_https: true, certificate_configured: true };
    mocks.getPlatformEntry.mockResolvedValue(entry);
    const saved = { ...entry, enabled: true, domain: "skylab.example.com", upstream_host: "192.168.100.20" };
    mocks.savePlatformEntry.mockResolvedValue(saved);
    await renderStep(true);

    expect(input("/etc/ssl/skylab/fullchain.pem")).toBeNull();
    expect(buttonByText("SetupPage.platformChangeCertificate")).not.toBeNull();
    act(() => {
      buttonByText("SetupPage.platformChangeCertificate").click();
    });
    expect(input("/etc/ssl/skylab/fullchain.pem")).not.toBeNull();

    typeInto(input("skylab.example.com"), "skylab.example.com");
    typeInto(input("192.168.100.20"), "192.168.100.20");
    typeInto(input("/etc/ssl/skylab/fullchain.pem"), "/etc/ssl/skylab/fullchain.pem");
    typeInto(input("/etc/ssl/skylab/privkey.pem"), "/etc/ssl/skylab/privkey.pem");
    await submitForm();

    expect(mocks.savePlatformEntry).toHaveBeenCalledWith({
      enabled: true,
      domain: "skylab.example.com",
      upstream_host: "192.168.100.20",
      upstream_port: 8082,
      enable_https: true,
      dns_proxied: false,
      ssl_certificate_path: "/etc/ssl/skylab/fullchain.pem",
      ssl_certificate_key_path: "/etc/ssl/skylab/privkey.pem",
    });
    expect(onSaved).toHaveBeenCalledWith(saved);
  });

  test("cancelling a certificate change restores the next button and clears the draft paths", async () => {
    const entry = {
      ...ENTRY,
      enabled: true,
      domain: "skylab.example.com",
      upstream_host: "192.168.100.20",
      enable_https: true,
      certificate_configured: true,
    };
    mocks.getPlatformEntry.mockResolvedValue(entry);
    await renderStep(true);

    expect(host.querySelector('button[type="submit"]')).toBeNull();
    act(() => {
      buttonByText("SetupPage.platformChangeCertificate").click();
    });
    expect(input("/etc/ssl/skylab/fullchain.pem")).not.toBeNull();
    expect(host.querySelector('button[type="submit"]')).not.toBeNull();
    typeInto(input("/etc/ssl/skylab/fullchain.pem"), "/etc/ssl/other/fullchain.pem");

    act(() => {
      buttonByText("SetupPage.platformCancelCertificateChange").click();
    });

    expect(input("/etc/ssl/skylab/fullchain.pem")).toBeNull();
    expect(buttonByText("SetupPage.platformChangeCertificate")).not.toBeNull();
    expect(buttonByText("SetupPage.platformCancelCertificateChange")).toBeUndefined();
    expect(host.querySelector('button[type="submit"]')).toBeNull();
    expect(host.textContent).toContain("SetupPage.platformDoneNotice");
  });

  test("saving with an already-configured certificate sends no certificate paths", async () => {
    const entry = { ...ENTRY, enable_https: true, certificate_configured: true };
    mocks.getPlatformEntry.mockResolvedValue(entry);
    mocks.savePlatformEntry.mockResolvedValue({ ...entry, enabled: true });
    await renderStep(true);

    typeInto(input("skylab.example.com"), "skylab.example.com");
    typeInto(input("192.168.100.20"), "192.168.100.20");
    await submitForm();

    expect(mocks.savePlatformEntry).toHaveBeenCalledWith({
      enabled: true,
      domain: "skylab.example.com",
      upstream_host: "192.168.100.20",
      upstream_port: 8082,
      enable_https: true,
      dns_proxied: false,
    });
  });

  test("changing the Gateway host after applying makes the step ask for a re-save", async () => {
    const applied = {
      ...ENTRY,
      enabled: true,
      domain: "skylab.example.com",
      upstream_host: "192.168.100.20",
      gateway_host: "10.0.0.2",
    };
    mocks.getPlatformEntry.mockResolvedValue(applied);
    await renderStep(true);
    expect(host.textContent).toContain("SetupPage.platformDoneNotice");
    expect(host.querySelector('button[type="submit"]')).toBeNull();

    await unmountStep();
    const moved = { ...applied, gateway_host: "10.0.0.3" };
    mocks.getPlatformEntry.mockResolvedValue(moved);
    await renderStep(true);

    expect(host.textContent).not.toContain("SetupPage.platformDoneNotice");
    expect(host.textContent).toContain("SetupPage.platformGatewayChangedNotice");
    expect(host.querySelector('button[type="submit"]')).not.toBeNull();

    mocks.savePlatformEntry.mockResolvedValue(moved);
    await submitForm();

    expect(mocks.savePlatformEntry).toHaveBeenCalledWith({
      enabled: true,
      domain: "skylab.example.com",
      upstream_host: "192.168.100.20",
      upstream_port: 8082,
      enable_https: false,
      dns_proxied: false,
    });
    expect(onSaved).toHaveBeenCalledWith(moved);
    expect(host.textContent).toContain("SetupPage.platformDoneNotice");
  });

  test("a save on one Gateway host survives a reload and flags a later host change", async () => {
    const savedOnA = {
      ...ENTRY,
      enabled: true,
      domain: "skylab.example.com",
      upstream_host: "192.168.100.20",
      gateway_host: "10.0.0.2",
    };
    mocks.getPlatformEntry.mockResolvedValue(ENTRY);
    mocks.savePlatformEntry.mockResolvedValue(savedOnA);

    const { default: Step } = await import("./PlatformEntryStep");
    await act(async () => {
      root.render(withQueryClient(
        <Step gatewayReady onSaved={onSaved} onSkip={vi.fn()} onBack={vi.fn()} onNext={vi.fn()} />,
        client,
      ));
    });
    await flush();

    typeInto(input("skylab.example.com"), "skylab.example.com");
    typeInto(input("192.168.100.20"), "192.168.100.20");
    await submitForm();

    expect(onSaved).toHaveBeenCalledWith(savedOnA);
    expect(sessionStorage.getItem("skylab:setup:platform-entry:applied-gateway-host")).toBe("10.0.0.2");
    await unmountStep();

    /* 重新載入元件模組模擬重新整理頁面：基準要從 sessionStorage 還原 */
    vi.resetModules();
    const moved = { ...savedOnA, gateway_host: "10.0.0.3" };
    mocks.getPlatformEntry.mockResolvedValue(moved);
    const { default: ReloadedStep } = await import("./PlatformEntryStep");
    await act(async () => {
      root.render(withQueryClient(
        <ReloadedStep gatewayReady onSaved={onSaved} onSkip={vi.fn()} onBack={vi.fn()} onNext={vi.fn()} />,
        client,
      ));
    });
    await flush();

    expect(host.textContent).not.toContain("SetupPage.platformDoneNotice");
    expect(host.textContent).toContain("SetupPage.platformGatewayChangedNotice");
    expect(host.querySelector('button[type="submit"]')).not.toBeNull();
  });
});
