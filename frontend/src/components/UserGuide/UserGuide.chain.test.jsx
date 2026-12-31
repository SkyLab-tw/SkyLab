// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import UserGuide from "./UserGuide";

const state = vi.hoisted(() => ({ user: null, updateUser: vi.fn(), markSeen: vi.fn() }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => state }));
vi.mock("../../services/account", () => ({ AccountService: { markUserGuideSeen: state.markSeen } }));
vi.mock("react-router-dom", () => ({
  useLocation: () => ({ pathname: "/my-resources/105" }),
  useSearchParams: () => [new URLSearchParams(""), () => {}],
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));

let root;
let host;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  localStorage.clear();
  sessionStorage.clear();
  state.user = { id: "u1", role: "student", seen_user_guides: [] };
  state.markSeen.mockReset().mockResolvedValue({ seen_user_guides: [] });
  state.updateUser.mockReset();
  document.body.innerHTML = [
    "<h1>資源詳情</h1><span data-user-guide-slot></span>",
    '<div data-guide="resource-detail-tabs"></div>',
  ].join("");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.useRealTimers();
  document.body.innerHTML = "";
});

test("已看過狀態在等待期間回寫時，接續的導覽仍會打開", async () => {
  /* 上一頁按下一步寫下的接續標記 */
  sessionStorage.setItem("skylab:user-guide-chain", "resource-detail");
  await act(async () => root.render(<UserGuide />));
  /* 標記已看過的回應先於 500ms 計時器回來：seenOnAccount 由 false 變 true，
     自動開啟的 effect 會重跑，但接續不能因此被取消 */
  state.user = { ...state.user, seen_user_guides: ["resource-detail"] };
  await act(async () => root.render(<UserGuide />));
  await act(async () => vi.advanceTimersByTimeAsync(600));
  await act(async () => vi.advanceTimersByTimeAsync(600));
  expect(document.querySelector('[role="dialog"]')).not.toBeNull();
  expect(document.querySelector('[role="dialog"]').textContent).toContain("UserGuide.resourceDetail.step1.title");
  /* 導覽真的打開後才清掉接續標記 */
  expect(sessionStorage.getItem("skylab:user-guide-chain")).toBeNull();
});
