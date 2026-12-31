// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  complete: vi.fn(),
  fetchSetupStatus: vi.fn(),
  markSetupCompleted: vi.fn(),
  login: vi.fn(),
  navigate: vi.fn(),
  toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn() },
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...await importOriginal(),
  useNavigate: () => mocks.navigate,
}));
vi.mock("../../services/setup", () => ({
  SetupService: { complete: mocks.complete },
}));
vi.mock("../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../contexts/AuthContext", () => ({
  useAuth: () => ({ login: mocks.login }),
}));
vi.mock("./useSetupStatus", () => ({
  fetchSetupStatus: mocks.fetchSetupStatus,
  markSetupCompleted: mocks.markSetupCompleted,
  useSetupStatus: vi.fn(),
}));

import { FinishStep } from "./SetupPage";

let container;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.resetAllMocks();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderAndFinish() {
  act(() => {
    root.render(
      <FinishStep
        steps={{}}
        adminCreds={null}
        proxmoxResult={null}
        subnetResult={null}
        gatewayConfig={null}
        platformResult={null}
        onBack={vi.fn()}
      />,
    );
  });
  const button = [...container.querySelectorAll("button")].find((b) => b.textContent.includes("SetupPage.finishAndLogin"));
  await act(async () => { button.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
  await flush();
}

describe("FinishStep 完成回應遺失", () => {
  test("complete 回 403 但重查狀態已完成：當作成功並導向登入頁", async () => {
    mocks.complete.mockRejectedValue({ status: 403, message: "already completed" });
    mocks.fetchSetupStatus.mockResolvedValue({ completed: true, steps: {} });

    await renderAndFinish();

    expect(mocks.fetchSetupStatus).toHaveBeenCalledWith({ force: true });
    expect(mocks.markSetupCompleted).toHaveBeenCalledTimes(1);
    expect(mocks.navigate).toHaveBeenCalledWith("/login", { replace: true });
    expect(container.textContent).not.toContain("already completed");
  });

  test("重查仍未完成就顯示原本的錯誤", async () => {
    mocks.complete.mockRejectedValue({ status: 403, message: "already completed" });
    mocks.fetchSetupStatus.mockResolvedValue({ completed: false, steps: {} });

    await renderAndFinish();

    expect(mocks.markSetupCompleted).not.toHaveBeenCalled();
    expect(mocks.navigate).not.toHaveBeenCalled();
    expect(container.textContent).toContain("already completed");
  });
});
