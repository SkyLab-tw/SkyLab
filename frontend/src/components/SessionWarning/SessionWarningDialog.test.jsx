// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import SessionWarningDialog from "./SessionWarningDialog";
import { ResourcesService } from "../../services/resources";
import { toast } from "sonner";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key, params) => (params ? `${key} ${JSON.stringify(params)}` : key),
  }),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));
vi.mock("../../services/resources", () => ({ ResourcesService: { extendSession: vi.fn() } }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  ResourcesService.extendSession.mockReset();
  toast.success.mockClear();
  toast.error.mockClear();
});

afterEach(async () => {
  await act(async () => root.unmount());
  document.body.innerHTML = "";
});

const autoStop = { vmid: 101, warn_reason: "auto_stop", minutes_until_stop: 10, can_extend: true };
const autoStopNext = { vmid: 102, warn_reason: "auto_stop", minutes_until_stop: 8, can_extend: true };

function findExtendButton(dialog) {
  return [...dialog.querySelectorAll("button")].find((button) =>
    button.textContent.includes("SessionWarningDialog.extendUsageTime"),
  );
}

function pressEscape() {
  window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
}

test("renders as a labelled alert dialog with only the available extension action", async () => {
  await act(async () => root.render(<SessionWarningDialog status={autoStop} onClose={() => {}} />));
  const dialog = document.querySelector("[aria-modal='true']");
  expect(dialog.getAttribute("role")).toBe("alertdialog");
  expect(document.getElementById(dialog.getAttribute("aria-labelledby")).textContent).toBe("SessionWarningDialog.autoStopTitle");
  expect(document.getElementById(dialog.getAttribute("aria-describedby")).textContent).toContain("SessionWarningDialog.autoStopMinutes");
  expect(dialog.textContent).toContain("SessionWarningDialog.extendUsageTime");
  expect(dialog.textContent).not.toContain("SessionWarningDialog.later");
  expect(dialog.querySelector("input[type='checkbox']")).toBeNull();
});

test("identifies the machine by name when the status has one, and passes the remaining time as count", async () => {
  await act(async () =>
    root.render(
      <SessionWarningDialog
        status={{ vmid: 101, name: "student-pc-01", warn_reason: "auto_stop", minutes_until_stop: 1, can_extend: true }}
        onClose={() => {}}
      />,
    ),
  );
  const dialog = document.querySelector("[aria-modal='true']");
  expect(dialog.textContent).toContain('"label":"student-pc-01"');
  expect(dialog.textContent).not.toContain('"label":"VM #101"');
  expect(dialog.textContent).toContain('"count":1');
});

test("falls back to the vmid label when the status has no name", async () => {
  await act(async () => root.render(<SessionWarningDialog status={autoStop} onClose={() => {}} />));
  const dialog = document.querySelector("[aria-modal='true']");
  expect(dialog.textContent).toContain('"label":"VM #101"');
  expect(dialog.textContent).toContain('"count":10');
});

test("an expiry warning uses the name and a question-mark count when the hours are unknown", async () => {
  await act(async () =>
    root.render(
      <SessionWarningDialog
        status={{ vmid: 102, name: "lab-container-02", warn_reason: "expiry", can_extend: false }}
        onClose={() => {}}
      />,
    ),
  );
  const dialog = document.querySelector("[aria-modal='true']");
  expect(dialog.textContent).toContain('"label":"lab-container-02"');
  expect(dialog.textContent).toContain('"count":"?"');
});

test("Escape closes the already-recorded warning", async () => {
  const onClose = vi.fn();
  await act(async () => root.render(<SessionWarningDialog status={autoStop} onClose={onClose} />));
  await act(async () => pressEscape());
  expect(onClose).toHaveBeenCalledOnce();
});

test("a warning without extension support has no footer action", async () => {
  const expiry = {
    vmid: 102,
    warn_reason: "expiry",
    hours_until_expiry: 12,
    can_extend: false,
  };
  await act(async () => root.render(<SessionWarningDialog status={expiry} onClose={() => {}} />));
  const dialog = document.querySelector("[aria-modal='true']");
  expect(dialog.textContent).not.toContain("SessionWarningDialog.gotIt");
  expect(dialog.textContent).not.toContain("SessionWarningDialog.extendUsageTime");
  expect(dialog.querySelectorAll("button")).toHaveLength(1);
});

test("an expiry warning with can_extend still has no extension action", async () => {
  const expiry = {
    vmid: 102,
    warn_reason: "expiry",
    hours_until_expiry: 12,
    can_extend: true,
  };
  await act(async () => root.render(<SessionWarningDialog status={expiry} onClose={() => {}} />));
  const dialog = document.querySelector("[aria-modal='true']");
  expect(dialog.textContent).not.toContain("SessionWarningDialog.extendUsageTime");
  expect(dialog.querySelectorAll("button")).toHaveLength(1);
});

test("Escape and the close button are blocked while extending, then success closes", async () => {
  const onClose = vi.fn();
  let resolveExtend;
  ResourcesService.extendSession.mockImplementationOnce(
    () => new Promise((resolve) => { resolveExtend = resolve; }),
  );
  await act(async () => root.render(<SessionWarningDialog status={autoStop} onClose={onClose} />));
  const dialog = document.querySelector("[aria-modal='true']");
  await act(async () => { findExtendButton(dialog).click(); });
  expect(dialog.querySelector("button[aria-label='Modal.close']").disabled).toBe(true);
  await act(async () => { pressEscape(); });
  expect(onClose).not.toHaveBeenCalled();
  await act(async () => { resolveExtend({ extended_minutes: 180 }); });
  expect(toast.success).toHaveBeenCalledWith('SessionWarningDialog.extended {"count":3}');
  expect(onClose).toHaveBeenCalledOnce();
});

test("an extension of 100 minutes is reported in minutes, not fractional hours", async () => {
  const onClose = vi.fn();
  let resolveExtend;
  ResourcesService.extendSession.mockImplementationOnce(
    () => new Promise((resolve) => { resolveExtend = resolve; }),
  );
  await act(async () => root.render(<SessionWarningDialog status={autoStop} onClose={onClose} />));
  const dialog = document.querySelector("[aria-modal='true']");
  await act(async () => { findExtendButton(dialog).click(); });
  await act(async () => { resolveExtend({ extended_minutes: 100 }); });
  expect(toast.success).toHaveBeenCalledWith('SessionWarningDialog.extendedMinutes {"count":100}');
  expect(onClose).toHaveBeenCalledOnce();
});

test("an extension of 180 minutes is reported as 3 hours", async () => {
  const onClose = vi.fn();
  let resolveExtend;
  ResourcesService.extendSession.mockImplementationOnce(
    () => new Promise((resolve) => { resolveExtend = resolve; }),
  );
  await act(async () => root.render(<SessionWarningDialog status={autoStop} onClose={onClose} />));
  const dialog = document.querySelector("[aria-modal='true']");
  await act(async () => { findExtendButton(dialog).click(); });
  await act(async () => { resolveExtend({ extended_minutes: 180 }); });
  expect(toast.success).toHaveBeenCalledWith('SessionWarningDialog.extended {"count":3}');
  expect(onClose).toHaveBeenCalledOnce();
});

test("extension finishing after the shown warning changed does not close the next warning", async () => {
  const onClose = vi.fn();
  let resolveExtend;
  ResourcesService.extendSession.mockImplementationOnce(
    () => new Promise((resolve) => { resolveExtend = resolve; }),
  );
  await act(async () => root.render(<SessionWarningDialog status={autoStop} onClose={onClose} />));
  const dialog = document.querySelector("[aria-modal='true']");
  await act(async () => { findExtendButton(dialog).click(); });
  await act(async () => root.render(<SessionWarningDialog status={autoStopNext} onClose={onClose} />));
  await act(async () => { resolveExtend({ extended_minutes: 180 }); });
  expect(onClose).not.toHaveBeenCalled();
  expect(findExtendButton(document.querySelector("[aria-modal='true']")).disabled).toBe(false);
});
