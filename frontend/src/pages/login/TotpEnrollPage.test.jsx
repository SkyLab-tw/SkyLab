// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  setupTotp: vi.fn(),
  confirmTotp: vi.fn(),
  retrySession: vi.fn(),
  updateUser: vi.fn(),
  logout: vi.fn(),
  toastSuccess: vi.fn(),
  capturedService: null,
}));

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../contexts/AuthContext", () => ({
  useAuth: () => ({
    user: { email: "user@example.org" },
    updateUser: mocks.updateUser,
    logout: mocks.logout,
    retrySession: mocks.retrySession,
  }),
}));
vi.mock("../../hooks/useToast", () => ({ useToast: () => ({ success: mocks.toastSuccess }) }));
vi.mock("../../services/account", () => ({
  AccountService: { setupTotp: mocks.setupTotp, confirmTotp: mocks.confirmTotp },
}));
vi.mock("../../components/MIcon", () => ({ default: () => null }));
vi.mock("./PageShell", () => ({
  default: ({ children }) => <div>{children}</div>,
}));
vi.mock("./views/BackButton", () => ({
  default: ({ children, onClick }) => (
    <button type="button" onClick={onClick}>{children}</button>
  ),
}));
vi.mock("../../components/TotpEnrollment/TotpEnrollment", () => ({
  default: (props) => {
    mocks.capturedService = props.service;
    return <div data-testid="enroll" />;
  },
}));

import TotpEnrollPage from "./TotpEnrollPage";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  mocks.capturedService = null;
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function renderPage() {
  await act(async () => root.render(<TotpEnrollPage />));
  expect(mocks.capturedService).not.toBeNull();
}

test("setup failure after another tab finished enrollment clears the gate", async () => {
  mocks.setupTotp.mockRejectedValue({ status: 400, message: "already enabled" });
  mocks.retrySession.mockResolvedValue({
    status: "authenticated",
    user: { totp_enabled: true, totp_setup_required: false },
  });
  await renderPage();

  await act(async () => {
    await expect(mocks.capturedService.setupTotp()).rejects.toEqual({
      status: 400,
      message: "already enabled",
    });
  });

  expect(mocks.retrySession).toHaveBeenCalledTimes(1);
  expect(mocks.updateUser).toHaveBeenCalledWith({
    totp_enabled: true,
    totp_setup_required: false,
  });
});

test("setup failure while enrollment is still required keeps the original error", async () => {
  mocks.setupTotp.mockRejectedValue({ status: 500, message: "server error" });
  mocks.retrySession.mockResolvedValue({
    status: "authenticated",
    user: { totp_setup_required: true },
  });
  await renderPage();

  await act(async () => {
    await expect(mocks.capturedService.setupTotp()).rejects.toEqual({
      status: 500,
      message: "server error",
    });
  });

  expect(mocks.updateUser).not.toHaveBeenCalled();
});

test("confirm failure after another tab finished enrollment clears the gate", async () => {
  mocks.confirmTotp.mockRejectedValue({ status: 400, message: "already enabled" });
  mocks.retrySession.mockResolvedValue({
    status: "authenticated",
    user: { totp_enabled: true, totp_setup_required: false },
  });
  await renderPage();

  await act(async () => {
    await expect(mocks.capturedService.confirmTotp("123456")).rejects.toEqual({
      status: 400,
      message: "already enabled",
    });
  });

  expect(mocks.updateUser).toHaveBeenCalledWith({
    totp_enabled: true,
    totp_setup_required: false,
  });
});

test("confirm failure while enrollment is still required does not clear the gate", async () => {
  mocks.confirmTotp.mockRejectedValue({ status: 400, message: "invalid code" });
  mocks.retrySession.mockResolvedValue({
    status: "authenticated",
    user: { totp_setup_required: true },
  });
  await renderPage();

  await act(async () => {
    await expect(mocks.capturedService.confirmTotp("123456")).rejects.toEqual({
      status: 400,
      message: "invalid code",
    });
  });

  expect(mocks.updateUser).not.toHaveBeenCalled();
});

test("becoming visible resyncs the session", async () => {
  mocks.retrySession.mockResolvedValue({ status: "authenticated", user: {} });
  await renderPage();
  mocks.retrySession.mockClear();

  Object.defineProperty(document, "visibilityState", {
    configurable: true,
    value: "visible",
  });
  await act(async () => {
    document.dispatchEvent(new Event("visibilitychange"));
  });

  expect(mocks.retrySession).toHaveBeenCalledTimes(1);
});

test("TotpEnrollPage 可被 React Compiler 編譯，不被整個略過", async () => {
  const fs = await import("node:fs");
  const path = await import("node:path");
  const { fileURLToPath } = await import("node:url");
  const babelModule = await import("@babel/core");
  const compilerModule = await import("babel-plugin-react-compiler");
  const transformSync = babelModule.transformSync ?? babelModule.default?.transformSync;
  const reactCompiler = compilerModule.default ?? compilerModule;
  const sourcePath = path.join(path.dirname(fileURLToPath(import.meta.url)), "TotpEnrollPage.jsx");
  const events = [];
  const logger = { logEvent: (_filename, event) => { events.push(event); } };
  transformSync(fs.readFileSync(sourcePath, "utf8"), {
    filename: "TotpEnrollPage.jsx",
    plugins: [[reactCompiler, { logger }]],
    parserOpts: { plugins: ["jsx"] },
    configFile: false,
    babelrc: false,
  });
  expect(events.some((event) => event.kind === "CompileSuccess" && event.fnName === "TotpEnrollPage")).toBe(true);
}, 30_000);
