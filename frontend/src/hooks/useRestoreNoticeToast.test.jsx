// @vitest-environment happy-dom
/**
 * 還原後要申請延期的提示，接真的 sonner 與全站的 AppToaster：看得到、停得夠久、關得掉。
 * 誰在什麼時候呼叫，由 useTrashedToast 與 RecycleBinPage 的測試涵蓋。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { toast } from "sonner";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import AppToaster from "../components/AppToaster";
import { useRestoreNoticeToast } from "./useRestoreNoticeToast";

vi.mock("../contexts/ThemeContext", () => ({ useTheme: () => ({ theme: "light" }) }));

let host;
let root;
let api;

function Probe() {
  api = useRestoreNoticeToast();
  return <AppToaster />;
}

const advance = (ms) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
const toasts = () => [...document.querySelectorAll("[data-sonner-toast]")];
const front = () => toasts().find((item) => item.getAttribute("data-front") === "true");

beforeEach(async () => {
  vi.useFakeTimers();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await act(async () => { root.render(<Probe />); });
});

afterEach(async () => {
  await act(async () => { toast.dismiss(); });
  await advance(1000);
  await act(async () => { root.unmount(); });
  host.remove();
  vi.useRealTimers();
});

test("the server's notice is a warning with a close button that outlives ordinary toasts", async () => {
  await act(async () => { api.showNotice("已還原，但這台機器已到期"); });
  await advance(50);

  expect(front().getAttribute("data-type")).toBe("warning");
  expect(front().textContent).toContain("已還原，但這台機器已到期");
  expect(front().querySelector("button[data-close-button]")).not.toBeNull();

  await advance(10_000);
  expect(toasts()).toHaveLength(1);
  await advance(6_000);
  expect(toasts()).toHaveLength(0);
});

test("a failure shown right after the summary is on top first, then the summary stays readable", async () => {
  await act(async () => {
    api.showSummary(["web-lab-01", "web-lab-02"]);
    toast.error("還原成功 2 筆、失敗 1 筆：名稱已被使用");
  });
  await advance(50);
  expect(front().textContent).toContain("名稱已被使用");

  await advance(5_000);
  expect(toasts()).toHaveLength(1);
  expect(front().textContent).toContain("有 2 台已到期或即將到期");
  expect(front().textContent).toContain("web-lab-01、web-lab-02");
});

test("nothing to say shows nothing", async () => {
  await act(async () => { api.showSummary([]); });
  await advance(50);
  expect(toasts()).toHaveLength(0);
});
