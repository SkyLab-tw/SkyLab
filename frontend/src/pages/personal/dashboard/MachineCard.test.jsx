// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

vi.mock("react-i18next", async (original) => ({ ...await original(),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));
vi.mock("./MachineTerminal", () => ({ default: () => null }));

import MachineCard from "./MachineCard";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function renderCard(machine, props = {}) {
  await act(async () => {
    root.render(
      <MachineCard machine={machine} openingMachineId={null} onOpen={() => {}} onInfo={() => {}} {...props} />,
    );
  });
}

function launchButton() {
  return [...host.querySelectorAll("button")].find((b) => b.textContent.includes("HomeOverview") || b.textContent.includes("StudentHomePage"));
}

test.each([
  ["scheduled", "HomeOverview.actionScheduled"],
  ["paused", "HomeOverview.actionPaused"],
  ["deleting", "HomeOverview.actionDeleting"],
])("狀態 %s：顯示自己的狀態與動作文字，按鈕停用", async (status, actionKey) => {
  await renderCard({ vmid: 101, name: "lab", type: "qemu", status });

  const button = launchButton();
  expect(button).toBeTruthy();
  expect(button.disabled).toBe(true);
  expect(button.textContent).toContain(actionKey);
  expect(host.textContent).toContain(`HomeOverview.machineStatus.${status}`);
  expect(host.textContent).not.toContain("HomeOverview.machineStatus.unknown");
  expect(host.textContent).not.toContain("HomeOverview.unavailable");
});

test.each([
  ["expired", "HomeOverview.actionExpired", "HomeOverview.expiredHint"],
  ["class_inactive", "HomeOverview.actionClassInactive", "HomeOverview.classInactiveHint"],
])("不能開機的原因 %s：按鈕停用並顯示對應文字與說明", async (reason, actionKey, hintKey) => {
  await renderCard({
    vmid: 101, name: "lab", type: "qemu", status: "stopped", start_blocked_reason: reason,
  });

  const button = launchButton();
  expect(button).toBeTruthy();
  expect(button.disabled).toBe(true);
  expect(button.textContent).toContain(actionKey);
  expect(button.getAttribute("title")).toBe(hintKey);
});

test.each([
  ["running"],
  ["stopped"],
])("can_control 為 false 的 %s 機器：按鈕停用並顯示無法控制的文字與說明", async (status) => {
  await renderCard(
    { vmid: 101, name: "lab", type: "qemu", status, can_control: false },
    { onShutdown: () => {} },
  );

  const button = launchButton();
  expect(button).toBeTruthy();
  expect(button.disabled).toBe(true);
  expect(button.textContent).toContain("HomeOverview.actionControlUnavailable");
  expect(button.getAttribute("title")).toBe("HomeOverview.controlUnavailableHint");
  /* 執行中的機器若可控制會有關機鈕；can_control 為 false 時不放 */
  expect(host.querySelector('[aria-label="HomeOverview.shutdownAria"]')).toBeNull();
});

test.each([
  ["running", "StudentHomePage.actionEnter"],
  ["stopped", "StudentHomePage.actionStartAndEnter"],
])("can_control 未設定的 %s 機器：按鈕仍可按", async (status, actionKey) => {
  await renderCard(
    { vmid: 101, name: "lab", type: "qemu", status },
    { onShutdown: () => {} },
  );

  const button = launchButton();
  expect(button).toBeTruthy();
  expect(button.disabled).toBe(false);
  expect(button.textContent).toContain(actionKey);
  if (status === "running") {
    expect(host.querySelector('[aria-label="HomeOverview.shutdownAria"]')).not.toBeNull();
  }
});
