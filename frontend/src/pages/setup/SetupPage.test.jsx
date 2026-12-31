// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import SetupPage from "./SetupPage";
import { createTestQueryClient, withQueryClient } from "../../queries/testing";

const mocks = vi.hoisted(() => ({
  status: null,
  user: { id: 1, email: "admin@example.edu", is_superuser: true },
  login: vi.fn(),
  navigate: vi.fn(),
  getPlatformEntry: vi.fn(),
  savePlatformEntry: vi.fn(),
  testPlatformEntryUpstream: vi.fn(),
  getGateway: vi.fn(),
  getGatewayInstallStatus: vi.fn(),
  saveGateway: vi.fn(),
  testGateway: vi.fn(),
  startGatewayInstall: vi.fn(),
  complete: vi.fn(),
  fetchSetupStatus: vi.fn(),
  markSetupCompleted: vi.fn(),
  getLoginMethods: vi.fn(),
  loginTotp: vi.fn(),
  setTokens: vi.fn(),
  getAccessToken: vi.fn(),
  apiPostForm: vi.fn(),
  toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn() },
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({
    t: (key) => key,
    i18n: {
      language: "zh-TW",
      getFixedT: () => (key) => key,
      hasResourceBundle: () => true,
      loadLanguages: async () => {},
    },
  }),
}));
vi.mock("react-router-dom", () => ({ useNavigate: () => mocks.navigate }));
vi.mock("../../services/setup", () => ({
  SetupService: {
    getPlatformEntry: mocks.getPlatformEntry,
    savePlatformEntry: mocks.savePlatformEntry,
    testPlatformEntryUpstream: mocks.testPlatformEntryUpstream,
    getGateway: mocks.getGateway,
    getGatewayInstallStatus: mocks.getGatewayInstallStatus,
    saveGateway: mocks.saveGateway,
    testGateway: mocks.testGateway,
    startGatewayInstall: mocks.startGatewayInstall,
    complete: mocks.complete,
  },
}));
vi.mock("../../services/api", () => ({ apiPostForm: mocks.apiPostForm }));
vi.mock("../../services/auth", () => ({
  AuthStorage: { setTokens: mocks.setTokens, getAccessToken: mocks.getAccessToken },
  getLoginMethods: mocks.getLoginMethods,
  loginTotp: mocks.loginTotp,
  turnstileHeaders: (token) => (token ? { "X-Turnstile-Token": token } : {}),
}));
vi.mock("../../contexts/AuthContext", () => ({
  useAuth: () => ({ user: mocks.user, login: mocks.login }),
}));
vi.mock("../../contexts/ThemeContext", () => ({
  useTheme: () => ({ theme: "light", setMode: vi.fn() }),
}));
vi.mock("../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../components/LoadingState/LoadingState", () => ({
  LoadingSpinner: () => <div data-testid="spinner" />,
}));
vi.mock("../../components/Turnstile/Turnstile", () => ({ default: () => null }));
vi.mock("../../components/RotatingWelcome/RotatingWelcome", () => ({
  default: () => <h1>SetupPage.welcomeTitle</h1>,
}));
vi.mock("./useSetupStatus", () => ({
  useSetupStatus: () => ({ status: mocks.status, loading: false, error: null, refresh: vi.fn() }),
  fetchSetupStatus: mocks.fetchSetupStatus,
  markSetupCompleted: mocks.markSetupCompleted,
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

const GATEWAY_CONFIG = {
  host: "10.0.0.2",
  ssh_port: 22,
  ssh_user: "root",
  public_key: "ssh-ed25519 AAAA skylab",
  is_configured: true,
};

const INSTALL_SUCCEEDED = {
  state: "succeeded",
  exit_code: null,
  components: { nginx: true, wireguard: true, ufw: true },
  root_access: true,
  interfaces: [
    { name: "eth0", addresses: ["192.168.100.5"] },
    { name: "eth1", addresses: ["10.0.0.2"] },
  ],
  defaults: {
    ingress_interface: "eth0",
    vm_interface: "eth1",
    snat_address: "10.0.0.2",
    listen_port: 51821,
    forward_port_start: 30000,
    forward_port_end: 39999,
    monitoring_allow_from: [],
  },
  log: "",
};

let host;
let root;
let client;

beforeEach(() => {
  vi.resetAllMocks();
  sessionStorage.clear();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.status = {
    completed: false,
    steps: { admin: true, proxmox: true, subnet: true, gateway: true, platform_entry: false },
  };
  mocks.user = { id: 1, email: "admin@example.edu", is_superuser: true };
  mocks.getAccessToken.mockReturnValue("access");
  mocks.getLoginMethods.mockResolvedValue({ turnstile_site_key: "" });
  mocks.getGateway.mockResolvedValue(GATEWAY_CONFIG);
  mocks.getGatewayInstallStatus.mockResolvedValue(INSTALL_SUCCEEDED);
  mocks.getPlatformEntry.mockResolvedValue(ENTRY);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  client = createTestQueryClient();
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
});

/* Gateway 步驟要等連線設定與安裝狀態兩段請求都回來，多等幾輪 */
async function flush() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}

async function renderPage() {
  await act(async () => {
    root.render(withQueryClient(<SetupPage />, client));
  });
  await flush();
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((button) => button.textContent.includes(text));
}

function stepButton(key) {
  return host.querySelector(`button[data-step-label="${key}"]`);
}

async function click(el) {
  await act(async () => {
    el.dispatchEvent(new MouseEvent("click", { bubbles: true }));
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
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

async function submitForm() {
  await act(async () => {
    host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();
}

describe("SetupPage 平台入口存檔途中換步驟", () => {
  test("leaving to the subnet step while saving stays there, and the finish summary shows the saved entry", async () => {
    await renderPage();

    await click(buttonByText("SetupPage.continue"));
    expect(host.textContent).toContain("SetupPage.adminDoneNotice");
    await click(buttonByText("SetupPage.next"));
    expect(host.textContent).toContain("SetupPage.proxmoxDoneNotice");
    await click(buttonByText("SetupPage.next"));
    expect(host.textContent).toContain("SetupPage.subnetDoneNotice");
    await click(buttonByText("SetupPage.next"));
    expect(input("SetupPage.gatewayHostPlaceholder")).not.toBeNull();
    await click(buttonByText("SetupPage.next"));
    expect(input("skylab.example.com")).not.toBeNull();

    const save = deferred();
    mocks.savePlatformEntry.mockReturnValue(save.promise);
    const saved = {
      ...ENTRY,
      enabled: true,
      domain: "skylab.example.com",
      upstream_host: "192.168.100.20",
      gateway_host: "10.0.0.2",
    };
    typeInto(input("skylab.example.com"), "skylab.example.com");
    typeInto(input("192.168.100.20"), "192.168.100.20");
    await submitForm();
    expect(mocks.savePlatformEntry).toHaveBeenCalledTimes(1);

    await click(stepButton("SetupPage.stepSubnet"));
    expect(host.textContent).toContain("SetupPage.subnetTitle");
    expect(host.textContent).toContain("SetupPage.subnetDoneNotice");

    await act(async () => {
      save.resolve(saved);
    });
    await flush();

    expect(host.textContent).toContain("SetupPage.subnetTitle");
    expect(host.textContent).not.toContain("SetupPage.finishTitle");
    expect(mocks.toast.success).toHaveBeenCalledWith("SetupPage.platformSaved");

    mocks.getPlatformEntry.mockResolvedValue(saved);
    await click(buttonByText("SetupPage.next"));
    expect(input("SetupPage.gatewayHostPlaceholder")).not.toBeNull();
    await click(buttonByText("SetupPage.next"));
    expect(host.textContent).toContain("SetupPage.platformDoneNotice");
    await click(buttonByText("SetupPage.next"));

    expect(host.textContent).toContain("SetupPage.finishTitle");
    expect(host.textContent).toContain("http://skylab.example.com");
    expect(host.textContent).not.toContain("SetupPage.summarySkipped");
  });
});
