// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import App from "../../App";
import { AuthSessionStatus } from "../../services/authSession";
import { createTestQueryClient, withQueryClient } from "../../queries/testing";

const auth = vi.hoisted(() => ({ value: null }));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => auth.value }));
vi.mock("../setup/useSetupStatus", () => ({
  useSetupStatus: () => ({ status: { completed: true }, loading: false, setupRequired: false }),
}));
vi.mock("../../services/auth", () => ({ getLoginMethods: async () => ({}) }));
vi.mock("../../services/account", () => ({ AccountService: {} }));
vi.mock("./PageShell", () => ({ default: ({ children }) => <>{children}</> }));
vi.mock("./views/ResetView", () => ({
  default: ({ token, onDone }) => (
    <button type="button" data-testid="reset-done" data-token={token} onClick={onDone}>
      done
    </button>
  ),
}));
vi.mock("./views/LoginView", () => ({ default: () => <p data-testid="login-view">login</p> }));
vi.mock("../../layout/DashboardLayout", () => ({ default: () => null }));

function CurrentPath() {
  return <output data-testid="path">{useLocation().pathname}</output>;
}

function setAnonymous() {
  auth.value = {
    user: null,
    loading: false,
    authStatus: AuthSessionStatus.ANONYMOUS,
    authError: null,
    retrySession: () => {},
    loginPreflightPending: false,
  };
}

function setAuthenticated() {
  auth.value = {
    ...auth.value,
    user: { id: 1, role: "student", email: "student@example.edu" },
    authStatus: AuthSessionStatus.AUTHENTICATED,
  };
}

let host;
let root;
let client;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  setAnonymous();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  client = createTestQueryClient();
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  client.clear();
  window.history.replaceState(null, "", "/");
});

async function renderApp() {
  await act(async () => {
    root.render(
      withQueryClient(
        <BrowserRouter>
          <App />
          <CurrentPath />
        </BrowserRouter>,
        client,
      ),
    );
  });
}

async function finishResetFrom(initialUrl) {
  window.history.replaceState(null, "", initialUrl);
  await renderApp();
  const reset = host.querySelector('[data-testid="reset-done"]');
  expect(reset).not.toBeNull();
  expect(reset.dataset.token).toBe("abc");
  await act(async () => {
    reset.click();
  });
}

test("未登入者用 #token= 重設完後登入會進 /dashboard", async () => {
  await finishResetFrom("/reset-password#token=abc");
  expect(host.querySelector('[data-testid="login-view"]')).not.toBeNull();

  setAuthenticated();
  await renderApp();
  expect(host.querySelector('[data-testid="path"]').textContent).toBe("/dashboard");
});

test("未登入者用舊信件的 ?token= 重設完後登入會進 /dashboard", async () => {
  await finishResetFrom("/reset-password?token=abc");
  expect(host.querySelector('[data-testid="login-view"]')).not.toBeNull();

  setAuthenticated();
  await renderApp();
  expect(host.querySelector('[data-testid="path"]').textContent).toBe("/dashboard");
});

test("已登入者用 #token= 重設完按前往登入會進 /dashboard", async () => {
  setAuthenticated();
  await finishResetFrom("/reset-password#token=abc");
  expect(host.querySelector('[data-testid="path"]').textContent).toBe("/dashboard");
});
