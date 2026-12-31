// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import LoginPage from "./LoginPage";
import { createTestQueryClient, withQueryClient } from "../../queries/testing";

const mocks = vi.hoisted(() => ({
  getLoginMethods: vi.fn(),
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
vi.mock("./PageShell", () => ({ default: ({ children }) => <>{children}</> }));
vi.mock("./views/LoginView", () => ({
  default: (props) => (
    <div
      data-testid="login-view"
      data-ldap={String(Boolean(props.ldapEnabled))}
      data-signup={String(Boolean(props.signupEnabled))}
    />
  ),
}));
vi.mock("./views/TotpStepView", () => ({ default: () => null }));
vi.mock("./views/ForgotView", () => ({ default: () => null }));
vi.mock("./views/RegisterView", () => ({ default: () => null }));
vi.mock("./views/ResetView", () => ({
  default: ({ token }) => <div data-testid="reset-view" data-token={token} />,
}));
vi.mock("./views/DeviceApprovalView", () => ({ default: () => null }));

let host;
let root;
let client;

beforeEach(() => {
  vi.resetAllMocks();
  vi.useFakeTimers();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
  vi.useRealTimers();
});

async function advance(ms) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

async function renderPage() {
  await act(async () => {
    root.render(
      withQueryClient(
        <MemoryRouter>
          <LoginPage />
        </MemoryRouter>,
        client,
      ),
    );
  });
  await advance(0);
}

const button = (text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));

describe("LoginPage login methods", () => {
  test("a failed methods load shows a retry notice and keeps the email form", async () => {
    mocks.getLoginMethods.mockRejectedValue({ status: 500, message: "boom" });
    await renderPage();
    /* 第一次失敗後自動重試兩次（退避 1 秒、2 秒），期間不顯示提示 */
    expect(host.textContent).not.toContain("LoginPage.methodsLoadError");
    await advance(1000);
    expect(host.textContent).not.toContain("LoginPage.methodsLoadError");
    /* 第三次嘗試在 2000 ms 發出，再多推進一點讓 rejection 落定 */
    await advance(2000);
    await advance(100);
    expect(host.textContent).toContain("LoginPage.methodsLoadError");
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(3);
    /* 降級時仍顯示 Email 表單 */
    expect(host.querySelector('[data-testid="login-view"]')).not.toBeNull();

    /* 按重試會再抓一次 */
    await act(async () => { button("LoginPage.methodsRetry").dispatchEvent(new MouseEvent("click", { bubbles: true })); });
    await advance(0);
    expect(mocks.getLoginMethods).toHaveBeenCalledTimes(4);
  });

  test("loaded methods decide the campus-account tab and signup link", async () => {
    mocks.getLoginMethods.mockResolvedValue({ ldap: true, signup_enabled: true, turnstile_site_key: "" });
    await renderPage();
    await advance(0);
    const view = host.querySelector('[data-testid="login-view"]');
    expect(view.dataset.ldap).toBe("true");
    expect(view.dataset.signup).toBe("true");
    expect(host.textContent).not.toContain("LoginPage.methodsLoadError");
  });
});

describe("LoginPage reset token in URL", () => {
  test("a hash token opens the reset view and is cleared from the URL on load", async () => {
    mocks.getLoginMethods.mockResolvedValue({});
    window.history.replaceState(null, "", "/login#token=hash-token");
    await renderPage();
    const view = host.querySelector('[data-testid="reset-view"]');
    expect(view?.dataset.token).toBe("hash-token");
    expect(window.location.hash).toBe("");
    expect(window.location.search).toBe("");
    window.history.replaceState(null, "", "/login");
  });

  test("a query-string token still opens the reset view and is cleared on load", async () => {
    mocks.getLoginMethods.mockResolvedValue({});
    window.history.replaceState(null, "", "/login?token=query-token");
    await renderPage();
    const view = host.querySelector('[data-testid="reset-view"]');
    expect(view?.dataset.token).toBe("query-token");
    expect(window.location.search).toBe("");
    expect(window.location.hash).toBe("");
    window.history.replaceState(null, "", "/login");
  });

  test("a new hash token while the page is open switches to the reset view", async () => {
    mocks.getLoginMethods.mockResolvedValue({});
    window.history.replaceState(null, "", "/login");
    await renderPage();
    expect(host.querySelector('[data-testid="reset-view"]')).toBeNull();
    await act(async () => {
      window.history.pushState(null, "", "/login#token=changed-token");
      window.dispatchEvent(new Event("hashchange"));
    });
    const view = host.querySelector('[data-testid="reset-view"]');
    expect(view?.dataset.token).toBe("changed-token");
    expect(window.location.hash).toBe("");
    window.history.replaceState(null, "", "/login");
  });
});
