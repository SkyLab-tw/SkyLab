// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import LoginPage from "./LoginPage";

const mocks = vi.hoisted(() => ({
  getLoginMethods: vi.fn(),
  useLoginMethodsQuery: vi.fn(),
  t: (key) => key,
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../contexts/AuthContext", () => ({
  useAuth: () => ({ user: null }),
}));
vi.mock("../../services/account", () => ({ AccountService: {} }));
vi.mock("../../services/auth", () => ({ getLoginMethods: mocks.getLoginMethods }));
vi.mock("../../queries/loginMethods", () => ({
  useLoginMethodsQuery: mocks.useLoginMethodsQuery,
}));
vi.mock("./PageShell", () => ({ default: ({ children }) => <>{children}</> }));
vi.mock("./views/LoginView", () => ({
  default: (props) => (
    <div
      data-testid="login-view"
      data-ldap={String(Boolean(props.ldapEnabled))}
      data-signup={String(Boolean(props.signupEnabled))}
      data-turnstile={props.turnstileSiteKey}
    />
  ),
}));
vi.mock("./views/TotpStepView", () => ({ default: () => null }));
vi.mock("./views/ForgotView", () => ({ default: () => null }));
vi.mock("./views/RegisterView", () => ({ default: () => null }));
vi.mock("./views/ResetView", () => ({ default: () => null }));
vi.mock("./views/DeviceApprovalView", () => ({ default: () => null }));

let host;
let root;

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

function renderPage(props) {
  act(() => {
    root.render(
      <MemoryRouter>
        <LoginPage {...props} />
      </MemoryRouter>,
    );
  });
}

describe("LoginPage login methods query", () => {
  test("uses useLoginMethodsQuery and shows the methods it returns, without calling getLoginMethods directly", () => {
    mocks.useLoginMethodsQuery.mockReturnValue({
      data: { ldap: true, signup_enabled: true, turnstile_site_key: "site-key" },
      error: null,
      errorUpdatedAt: 0,
      errorUpdateCount: 0,
      isPlaceholderData: false,
      refetch: vi.fn(),
    });
    renderPage();
    expect(mocks.useLoginMethodsQuery).toHaveBeenCalledWith({ enabled: true });
    expect(mocks.getLoginMethods).not.toHaveBeenCalled();
    const view = host.querySelector('[data-testid="login-view"]');
    expect(view.dataset.ldap).toBe("true");
    expect(view.dataset.signup).toBe("true");
    expect(view.dataset.turnstile).toBe("site-key");
  });

  test("disables the query in preview mode and uses the preview methods", () => {
    mocks.useLoginMethodsQuery.mockReturnValue({
      data: { ldap: false },
      error: null,
      errorUpdatedAt: 0,
      errorUpdateCount: 0,
      isPlaceholderData: false,
      refetch: vi.fn(),
    });
    renderPage({ preview: { methods: { ldap: true, signup_enabled: true, turnstile_site_key: "" } } });
    expect(mocks.useLoginMethodsQuery).toHaveBeenCalledWith({ enabled: false });
    expect(mocks.getLoginMethods).not.toHaveBeenCalled();
    const view = host.querySelector('[data-testid="login-view"]');
    expect(view.dataset.ldap).toBe("true");
    expect(view.dataset.signup).toBe("true");
  });
});
