// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import GatewayCertificateTab from "./GatewayCertificateTab";
import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  getCertificate: vi.fn(),
  getCertificateStatus: vi.fn(),
  updateCertificate: vi.fn(),
  confirm: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/gateway", () => ({
  GatewayService: {
    getCertificate: mocks.getCertificate,
    getCertificateStatus: mocks.getCertificateStatus,
    updateCertificate: mocks.updateCertificate,
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));

let root;
let host;

/* TanStack Query 以 macrotask 批次通知，先等一個 timer tick 再看畫面 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 8; i += 1) await Promise.resolve();
  });
}

function deferred() {
  let resolve;
  const promise = new Promise((res) => { resolve = res; });
  return { promise, resolve };
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

const config = {
  configured: true,
  ssl_certificate_path: "/etc/ssl/skylab/fullchain.pem",
  ssl_certificate_key_path: "/etc/ssl/skylab/privkey.pem",
};
const healthyStatus = {
  configured: true,
  cert_readable: true,
  key_readable: true,
  cert_valid: true,
  key_valid: true,
  key_matches: true,
  expires_at: "2099-01-01T00:00:00Z",
  dns_names: ["lab.example.edu"],
  covered_domains: ["lab.example.edu"],
  uncovered_domains: [],
};

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("GatewayCertificateTab expiry wording", () => {
  async function renderStatus(expiresAt) {
    mocks.getCertificate.mockResolvedValue(config);
    mocks.getCertificateStatus.mockResolvedValue({ ...healthyStatus, expires_at: expiresAt });
    await act(async () => { root.render(withQueryClient(<GatewayCertificateTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();
  }

  test("a certificate with less than a day left is not described as 0 days left", async () => {
    await renderStatus(new Date(Date.now() + 5 * 3_600_000).toISOString());

    expect(host.textContent).toContain("GatewayPage.certWarnLessThanDay");
    expect(host.textContent).toContain("GatewayPage.certStatusLessThanDay");
    expect(host.textContent).not.toContain("GatewayPage.certWarnExpiring");
    expect(host.textContent).not.toContain("GatewayPage.certStatusExpiresValue");
  });

  test("an expired certificate is shown as expired, not as 0 days left", async () => {
    await renderStatus(new Date(Date.now() - 2 * 86_400_000).toISOString());

    expect(host.textContent).toContain("GatewayPage.certWarnExpired");
    expect(host.textContent).toContain("GatewayPage.certStatusExpiredValue");
    expect(host.textContent).not.toContain("GatewayPage.certStatusExpiresValue");
  });
});

describe("GatewayCertificateTab expiry date", () => {
  test("the expiry date follows the interface language with zero-padded fields", async () => {
    /* 全域 t mock 只回傳 key、吃掉參數：這組測試要用插值版的 t，把日期參數放進畫面 */
    const previousT = mocks.t;
    mocks.t = (key, params) => (key === "GatewayPage.certStatusExpiresValue" && params ? String(params.date) : key);
    try {
      mocks.getCertificate.mockResolvedValue(config);
      mocks.getCertificateStatus.mockResolvedValue({ ...healthyStatus, expires_at: "2099-01-02" });

      await act(async () => { root.render(withQueryClient(<GatewayCertificateTab gatewayReady onGoToConnection={() => {}} />)); });
      await flush();

      expect(host.textContent).toContain("2099/01/02");
      expect(host.textContent).not.toContain("1/2/2099");
    } finally {
      mocks.t = previousT;
    }
  });

  test("an unparsable expiry date falls back to the dash instead of a locale date", async () => {
    mocks.getCertificate.mockResolvedValue(config);
    mocks.getCertificateStatus.mockResolvedValue({ ...healthyStatus, expires_at: "not-a-date" });

    await act(async () => { root.render(withQueryClient(<GatewayCertificateTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();

    expect(host.textContent).toContain("—");
  });
});

describe("GatewayCertificateTab status check", () => {
  test("a refresh requested while a check is running is queued, so the post-save status shows", async () => {
    const preSave = deferred();
    mocks.getCertificate.mockResolvedValue(config);
    mocks.updateCertificate.mockResolvedValue(config);
    mocks.getCertificateStatus
      .mockReturnValueOnce(preSave.promise)
      .mockResolvedValueOnce(healthyStatus);

    await act(async () => { root.render(withQueryClient(<GatewayCertificateTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();
    expect(mocks.getCertificateStatus).toHaveBeenCalledTimes(1);

    // 檢查還在跑時按「重新套用」：儲存後的刷新不能被丟掉
    await act(async () => { buttonByText("GatewayPage.certReapply").click(); });
    await flush();
    expect(mocks.updateCertificate).toHaveBeenCalledTimes(1);

    await act(async () => { preSave.resolve({ configured: false }); });
    await flush();

    expect(mocks.getCertificateStatus).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("GatewayPage.certStatusAllGood");
    expect(host.textContent).not.toContain("GatewayPage.certWarnNotConfigured");
  });

  test("several refreshes during one check collapse into a single re-run", async () => {
    const first = deferred();
    mocks.getCertificate.mockResolvedValue(config);
    mocks.getCertificateStatus
      .mockReturnValueOnce(first.promise)
      .mockResolvedValue(healthyStatus);

    await act(async () => { root.render(withQueryClient(<GatewayCertificateTab gatewayReady onGoToConnection={() => {}} />)); });
    await flush();

    const refreshButton = buttonByText("GatewayPage.installRefresh");
    expect(refreshButton.disabled).toBe(true);
    // 檢查中重新整理鈕會停用；改按兩次「重新套用」，在同一次檢查裡要求兩次刷新
    mocks.updateCertificate.mockResolvedValue(config);
    await act(async () => { buttonByText("GatewayPage.certReapply").click(); });
    await flush();
    await act(async () => { buttonByText("GatewayPage.certReapply").click(); });
    await flush();

    await act(async () => { first.resolve({ configured: false }); });
    await flush();

    expect(mocks.getCertificateStatus).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("GatewayPage.certStatusAllGood");
  });
});
