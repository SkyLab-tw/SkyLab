// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import LoginView from "./LoginView";

const captured = vi.hoisted(() => ({ props: null }));
const auth = vi.hoisted(() => ({
  login: vi.fn(),
  googleLogin: vi.fn(),
  ldapLogin: vi.fn(),
}));

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => auth }));
vi.mock("./GoogleSignIn", () => ({
  default: (props) => {
    captured.props = props;
    return null;
  },
}));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  vi.clearAllMocks();
  captured.props = null;
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function submitGoogleCredential() {
  await act(async () => root.render(
    <LoginView onForgot={vi.fn()} onRegister={vi.fn()} onTotp={vi.fn()} />,
  ));
  await act(async () => {
    await captured.props.onCredential("cred-123");
  });
}

test("Google 登入失敗直接顯示後端訊息，不依英文原文轉成前端文案", async () => {
  auth.googleLogin.mockRejectedValueOnce(new Error("Google account is not registered"));
  await submitGoogleCredential();
  expect(host.textContent).toContain("Google account is not registered");
  expect(host.textContent).not.toContain("LoginPage.googleErrorNotRegistered");
});

test("後端回非英文訊息時原樣顯示", async () => {
  auth.googleLogin.mockRejectedValueOnce(new Error("此 Google 帳號尚未註冊"));
  await submitGoogleCredential();
  expect(host.textContent).toContain("此 Google 帳號尚未註冊");
});

test("錯誤沒有訊息時顯示通用文案", async () => {
  auth.googleLogin.mockRejectedValueOnce({});
  await submitGoogleCredential();
  expect(host.textContent).toContain("LoginPage.googleErrorGeneric");
});
