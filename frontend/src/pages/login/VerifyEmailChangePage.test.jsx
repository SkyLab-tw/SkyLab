// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  confirmEmailChange: vi.fn(),
  user: { id: "user" },
}));

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => ({ user: mocks.user }) }));
vi.mock("../../services/account", () => ({
  AccountService: { confirmEmailChange: mocks.confirmEmailChange },
}));
vi.mock("./PageShell", () => ({
  default: ({ children }) => <div>{children}</div>,
}));

import VerifyEmailChangePage from "./VerifyEmailChangePage";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  mocks.user = { id: "user" };
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function renderAt(url) {
  window.history.replaceState(null, "", url);
  await act(async () => root.render(<VerifyEmailChangePage />));
}

const leadText = () => host.querySelector("p").textContent;
const retryButton = () =>
  [...host.querySelectorAll("button")].find(
    (button) => button.textContent === "ProfileTab.emailVerifyRetry",
  );

test("a 500 shows the retryable message and retry resends the kept token", async () => {
  mocks.confirmEmailChange
    .mockRejectedValueOnce({ status: 500, message: "HTTP 500" })
    .mockResolvedValueOnce({});
  await renderAt("/verify-email-change?token=abc");

  expect(mocks.confirmEmailChange).toHaveBeenCalledWith("abc");
  expect(leadText()).toBe("ProfileTab.emailVerifyRetryable");
  expect(window.location.search).toBe("");
  expect(retryButton()).toBeDefined();

  await act(async () => retryButton().click());

  expect(mocks.confirmEmailChange).toHaveBeenCalledTimes(2);
  expect(mocks.confirmEmailChange).toHaveBeenLastCalledWith("abc");
  expect(leadText()).toBe("ProfileTab.emailVerified");
});

test("a 400 still says the link is invalid or expired, without a retry button", async () => {
  mocks.confirmEmailChange.mockRejectedValue({ status: 400, message: "bad token" });
  await renderAt("/verify-email-change?token=abc");

  expect(leadText()).toBe("ProfileTab.emailVerifyFailed");
  expect(retryButton()).toBeUndefined();
});

test("a conflict shows the server message instead of claiming the link expired", async () => {
  mocks.confirmEmailChange.mockRejectedValue({
    status: 409,
    message: "此電子郵件的使用者已存在",
  });
  await renderAt("/verify-email-change?token=abc");

  expect(leadText()).toBe("此電子郵件的使用者已存在");
  expect(retryButton()).toBeUndefined();
});

test("a session change asks the user to sign in again, not to request a new link", async () => {
  mocks.confirmEmailChange.mockRejectedValue({
    status: 409,
    message: "session changed",
    sessionChanged: true,
    unknownOutcome: true,
  });
  await renderAt("/verify-email-change?token=abc");

  expect(leadText()).toBe("ProfileTab.emailVerifySessionChanged");
  expect(retryButton()).toBeUndefined();
});

test("a network error without a status is retryable", async () => {
  mocks.confirmEmailChange.mockRejectedValue(new TypeError("Failed to fetch"));
  await renderAt("/verify-email-change?token=abc");

  expect(leadText()).toBe("ProfileTab.emailVerifyRetryable");
  expect(retryButton()).toBeDefined();
});

test("a #token= link verifies and clears the fragment from the URL", async () => {
  mocks.confirmEmailChange.mockResolvedValue({});
  await renderAt("/verify-email-change#token=abc");

  expect(mocks.confirmEmailChange).toHaveBeenCalledWith("abc");
  expect(leadText()).toBe("ProfileTab.emailVerified");
  expect(window.location.hash).toBe("");
  expect(window.location.search).toBe("");
});

test("pasting a new #token= link in the same tab re-verifies with the new token", async () => {
  mocks.confirmEmailChange.mockResolvedValue({});
  await renderAt("/verify-email-change#token=old");

  expect(mocks.confirmEmailChange).toHaveBeenCalledWith("old");
  expect(leadText()).toBe("ProfileTab.emailVerified");

  /* 同一個分頁把新連結貼進網址列：只做錨點跳轉，元件不會重新掛載 */
  window.location.hash = "token=new";
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(mocks.confirmEmailChange).toHaveBeenLastCalledWith("new");
  expect(mocks.confirmEmailChange).toHaveBeenCalledTimes(2);
  expect(window.location.hash).toBe("");
  expect(leadText()).toBe("ProfileTab.emailVerified");
});
