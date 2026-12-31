// @vitest-environment happy-dom
/**
 * 樣式對照頁的兩步驟驗證示範嵌在長頁面裡：取到金鑰後不應自動聚焦驗證碼欄，
 * 否則瀏覽器會把頁面捲到該區、搶走正在看其他區的使用者焦點。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const toastMock = vi.hoisted(() => ({ success: vi.fn(), info: vi.fn(), error: vi.fn() }));

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../../services/account", () => ({
  AccountService: { setupTotp: vi.fn(), confirmTotp: vi.fn() },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toastMock }));
vi.mock("qrcode", () => ({ default: { toDataURL: vi.fn(async () => "data:image/png;base64,AA==") } }));
vi.mock("../../../components/SegmentedControl/SegmentedControl", () => ({ default: () => null }));
vi.mock("../../not-found/NotFoundPage", () => ({ default: () => null }));
vi.mock("../../../components/ErrorState/CrashState", () => ({ default: () => null }));
vi.mock("../../../components/ErrorState/ConnectionLostState", () => ({ default: () => null }));
vi.mock("../fakeTotpService", () => {
  const setup = {
    secret: "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP",
    otpauth_uri: "otpauth://totp/SkyLab:demo%40skylab.local?secret=JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP&issuer=SkyLab",
    account: "demo@skylab.local",
    issuer: "SkyLab",
  };
  return {
    DEMO_CODE: "123456",
    fakeTotpService: {
      async setupTotp() {
        return { ...setup };
      },
      async confirmTotp() {
        return { ok: true };
      },
    },
    pendingTotpService: {
      setupTotp: () => new Promise(() => {}),
      confirmTotp: () => new Promise(() => {}),
    },
    failingTotpService: {
      async setupTotp() {
        throw new Error("HTTP 500");
      },
      async confirmTotp() {
        throw {};
      },
    },
  };
});

import { TotpSection } from "./FlowSections";

let host;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

test("取到金鑰後示範頁的驗證碼欄不自動聚焦", async () => {
  await act(async () => root.render(<TotpSection />));
  /* 金鑰已顯示才算取到，確保自動聚焦的時機已過 */
  expect(host.querySelector('button[aria-label="TotpEnrollment.copy"]')).not.toBeNull();
  const input = host.querySelector("input[autocomplete='one-time-code']");
  expect(input).not.toBeNull();
  expect(document.activeElement).not.toBe(input);
});
