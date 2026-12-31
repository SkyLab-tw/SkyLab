// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const preview = vi.hoisted(() => vi.fn());

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../services/vmRequestAvailability", () => ({
  VmRequestAvailabilityService: { preview },
}));

import AvailabilityPanel from "./AvailabilityPanel";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

function dateStr(offsetDays) {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

let host;
let root;

beforeEach(() => {
  preview.mockReset();
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  document.body.innerHTML = "";
  vi.useRealTimers();
});

function dayButton(dayOfMonth) {
  return [...host.querySelectorAll("button")].find(
    (b) => /^\d+$/.test(b.textContent) && Number(b.textContent) === dayOfMonth,
  );
}

async function flushInitialFetch() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
}

async function waitForDebouncedFetch() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 550));
  });
}

function isoNoon(offsetDays) {
  return new Date(`${dateStr(offsetDays)}T12:00:00`).toISOString();
}

function dateStrOf(value) {
  const d = new Date(value);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function slotsWithStatus(status, count) {
  return Array.from({ length: count }, () => ({ status }));
}

test("asks for the spec first when the draft is incomplete", async () => {
  await act(async () => root.render(<AvailabilityPanel draft={{ resource_type: "vm" }} />));
  expect(host.textContent).toContain("AvailabilityPanel.hintFillSpecFirst");
  expect(preview).not.toHaveBeenCalled();
});

test("days without availability are disabled, open days are clickable, and data is reported to the parent", async () => {
  /* 月曆預設顯示本月，所以只拿「今天」當可選日 */
  const open = dateStr(0);
  const data = {
    days: [
      { date: open, slots: [{ status: "available" }, { status: "available" }] },
    ],
  };
  preview.mockResolvedValue(data);
  const onDataChange = vi.fn();
  const onChange = vi.fn();
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={{ resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "f8-full" }}
        onChange={onChange}
        onDataChange={onDataChange}
      />,
    ),
  );
  await act(async () => {});
  expect(onDataChange).toHaveBeenLastCalledWith(data);

  const today = new Date().getDate();
  const dayButtons = [...host.querySelectorAll("button")].filter((b) => /^\d+$/.test(b.textContent));
  const openButton = dayButtons.find((b) => Number(b.textContent) === today);
  expect(openButton.disabled).toBe(false);
  /* 沒有資料的日子（等同額滿／不可選）一律 disabled */
  const others = dayButtons.filter((b) => b !== openButton);
  expect(others.every((b) => b.disabled)).toBe(true);

  await act(async () => openButton.click());
  expect(onChange).toHaveBeenCalledWith(
    expect.objectContaining({ start_at: expect.any(String), end_at: expect.any(String) }),
  );
});

test("changing the spec invalidates the parent data while the new preview is pending, then reports the new data", async () => {
  const first = { days: [{ date: dateStr(0), slots: [{ status: "available" }] }] };
  const second = { days: [{ date: dateStr(0), slots: [{ status: "limited" }] }] };
  let resolveSecond;
  const secondPromise = new Promise((resolve) => { resolveSecond = resolve; });
  preview.mockResolvedValueOnce(first);
  preview.mockReturnValueOnce(secondPromise);
  const onDataChange = vi.fn();
  const small = { resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "m005-small" };
  const large = { ...small, cores: 8, template_id: "m005-large" };

  await act(async () => root.render(<AvailabilityPanel draft={small} onDataChange={onDataChange} />));
  await flushInitialFetch();
  expect(onDataChange).toHaveBeenLastCalledWith(first);

  await act(async () => root.render(<AvailabilityPanel draft={large} onDataChange={onDataChange} />));
  await act(async () => {});
  /* 重抓還沒回來時父層不能再拿舊規格的資料，畫面仍保留舊月曆 */
  expect(onDataChange).toHaveBeenLastCalledWith(null);
  expect(host.textContent).toContain("AvailabilityPanel.refreshingHint");

  await waitForDebouncedFetch();
  await act(async () => resolveSecond(second));
  await act(async () => {});
  expect(onDataChange).toHaveBeenLastCalledWith(second);
});

test("a failed refresh invalidates the parent data instead of leaving the old spec behind", async () => {
  const first = { days: [{ date: dateStr(0), slots: [{ status: "available" }] }] };
  preview.mockResolvedValueOnce(first);
  preview.mockRejectedValueOnce(Object.assign(new Error("boom"), { status: 500 }));
  const onDataChange = vi.fn();
  const small = { resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "m005err-small" };
  const large = { ...small, cores: 8, template_id: "m005err-large" };

  await act(async () => root.render(<AvailabilityPanel draft={small} onDataChange={onDataChange} />));
  await flushInitialFetch();
  expect(onDataChange).toHaveBeenLastCalledWith(first);

  await act(async () => root.render(<AvailabilityPanel draft={large} onDataChange={onDataChange} />));
  await waitForDebouncedFetch();
  expect(onDataChange).toHaveBeenLastCalledWith(null);
  expect(host.textContent).toContain("AvailabilityPanel.errorGeneric");
});

test("a day with some unavailable hours is not offered as a whole-day pick", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 0, 5, 12, 0, 0));
  const data = {
    days: [{
      date: dateStr(1),
      slots: [...slotsWithStatus("available", 16), ...slotsWithStatus("unavailable", 8)],
    }],
  };
  preview.mockResolvedValue(data);
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={{ resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "l929-partial" }}
      />,
    ),
  );
  await flushInitialFetch();
  /* 16/24 可用以前會標成可申請，但點下去送整天會被擋 */
  expect(dayButton(6).disabled).toBe(true);
});

test("past hours of today do not drag an otherwise free day down to limited", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 0, 5, 14, 0, 0));
  const now = new Date();
  const past = Array.from({ length: 12 }, (_, i) => ({
    status: "unavailable",
    end_at: new Date(now.getTime() - (i + 1) * 3_600_000).toISOString(),
  }));
  const future = Array.from({ length: 4 }, (_, i) => ({
    status: "available",
    end_at: new Date(now.getTime() + (i + 1) * 3_600_000).toISOString(),
  }));
  preview.mockResolvedValue({ days: [{ date: dateStr(0), slots: [...past, ...future] }] });
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={{ resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "l929-today" }}
      />,
    ),
  );
  await flushInitialFetch();
  const button = dayButton(5);
  expect(button.disabled).toBe(false);
  expect(button.className).toContain("calendarDayGood");
  expect(button.className).not.toContain("calendarDayLimited");
});

test("a selection that becomes full is kept with a warning instead of being silently dropped", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 0, 5, 12, 0, 0));
  const good = {
    days: [
      { date: dateStr(0), slots: [{ status: "available" }] },
      { date: dateStr(1), slots: [{ status: "available" }] },
    ],
  };
  const full = {
    days: [
      { date: dateStr(0), slots: [{ status: "available" }] },
      { date: dateStr(1), slots: [{ status: "unavailable" }] },
    ],
  };
  preview.mockResolvedValueOnce(good);
  preview.mockResolvedValueOnce(full);
  const onChange = vi.fn();
  const small = { resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "l050-small" };
  const large = { ...small, cores: 8, template_id: "l050-large" };
  const props = { startAt: isoNoon(0), endAt: isoNoon(1), onChange };

  await act(async () => root.render(<AvailabilityPanel draft={small} {...props} />));
  await flushInitialFetch();
  expect(host.textContent).toContain("2026-01-05");
  expect(host.textContent).toContain("2026-01-06");
  expect(host.textContent).not.toContain("AvailabilityPanel.selectionUnavailable");

  await act(async () => root.render(<AvailabilityPanel draft={large} {...props} />));
  await waitForDebouncedFetch();
  /* 額滿只在摘要警告，不清掉選取、不回推表單；規格改回來選取仍在 */
  expect(onChange).not.toHaveBeenCalled();
  expect(host.textContent).toContain("2026-01-05");
  expect(host.textContent).toContain("2026-01-06");
  expect(host.textContent).toContain("AvailabilityPanel.selectionUnavailable");

  await act(async () => root.render(<AvailabilityPanel draft={small} {...props} />));
  await act(async () => {});
  expect(host.textContent).not.toContain("AvailabilityPanel.selectionUnavailable");
});

test("picking an end date across a full day restarts from the clicked date instead of accepting the range", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 0, 5, 12, 0, 0));
  const data = {
    days: [
      { date: dateStr(0), slots: [{ status: "available" }] },
      { date: dateStr(1), slots: [{ status: "unavailable" }] },
      { date: dateStr(2), slots: [{ status: "available" }] },
    ],
  };
  preview.mockResolvedValue(data);
  const onChange = vi.fn();
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={{ resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "l051-gap" }}
        onChange={onChange}
      />,
    ),
  );
  await flushInitialFetch();

  await act(async () => dayButton(5).click());
  expect(onChange).toHaveBeenCalledTimes(1);
  await act(async () => dayButton(7).click());
  expect(onChange).toHaveBeenCalledTimes(2);
  const last = onChange.mock.calls.at(-1)[0];
  expect(dateStrOf(last.start_at)).toBe("2026-01-07");
  expect(dateStrOf(last.end_at)).toBe("2026-01-07");
  expect(host.textContent).not.toContain("2026-01-05 → 2026-01-07");
});

test("month navigation buttons have accessible names", async () => {
  preview.mockResolvedValue({ days: [{ date: dateStr(0), slots: [{ status: "available" }] }] });
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={{ resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "l052-nav" }}
      />,
    ),
  );
  await flushInitialFetch();
  const prev = host.querySelector('button[aria-label="AvailabilityPanel.prevMonth"]');
  const next = host.querySelector('button[aria-label="AvailabilityPanel.nextMonth"]');
  expect(prev).not.toBeNull();
  expect(next).not.toBeNull();
  expect(prev.disabled).toBe(true);
  expect(next.disabled).toBe(false);
});
