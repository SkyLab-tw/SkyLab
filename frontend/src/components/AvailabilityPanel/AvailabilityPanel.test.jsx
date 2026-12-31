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

/* 後端真實形狀：每天 24 個 slot，都帶 hour、start_at、end_at、feasible */
function hourlySlots(date, unavailableHours = new Set()) {
  return Array.from({ length: 24 }, (_, hour) => {
    const start = new Date(`${date}T${String(hour).padStart(2, "0")}:00:00`);
    const end = new Date(start.getTime() + 3_600_000);
    const unavailable = unavailableHours.has(hour);
    return {
      hour,
      start_at: start.toISOString(),
      end_at: end.toISOString(),
      feasible: !unavailable,
      status: unavailable ? "unavailable" : "available",
    };
  });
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

test("changing only the vGPU profile re-queries availability", async () => {
  const first = { days: [{ date: dateStr(0), slots: [{ status: "available" }] }] };
  const second = { days: [{ date: dateStr(0), slots: [{ status: "limited" }] }] };
  preview.mockResolvedValueOnce(first);
  preview.mockResolvedValueOnce(second);
  const onDataChange = vi.fn();
  const base = {
    resource_type: "vm", cores: 2, memory: 2048, disk_size: 20,
    gpu_required: 1, gpu_mapping_id: "gpu-a", gpu_mdev_profile: "gpu-a-4",
    template_id: "gpu-profile-only",
  };

  await act(async () => root.render(<AvailabilityPanel draft={base} onDataChange={onDataChange} />));
  await flushInitialFetch();
  expect(onDataChange).toHaveBeenLastCalledWith(first);
  expect(preview).toHaveBeenCalledTimes(1);
  expect(preview).toHaveBeenLastCalledWith(
    expect.objectContaining({ gpu_mapping_id: "gpu-a", gpu_mdev_profile: "gpu-a-4" }),
    expect.anything(),
  );

  /* 其餘規格都不變、只換 vGPU 規格，也要重新查詢，不能停在舊結果 */
  await act(async () =>
    root.render(<AvailabilityPanel draft={{ ...base, gpu_mdev_profile: "gpu-a-8" }} onDataChange={onDataChange} />));
  await waitForDebouncedFetch();
  expect(preview).toHaveBeenCalledTimes(2);
  expect(preview).toHaveBeenLastCalledWith(
    expect.objectContaining({ gpu_mapping_id: "gpu-a", gpu_mdev_profile: "gpu-a-8" }),
    expect.anything(),
  );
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

test("switching back to a cached spec re-reports the same data object to the parent", async () => {
  const X = { days: [{ date: dateStr(0), slots: [{ status: "available" }] }] };
  preview.mockResolvedValue(X);
  const onDataChange = vi.fn();
  const base = { resource_type: "vm", cores: 1, memory: 2048, disk_size: 20, template_id: "m005-cache" };

  await act(async () => root.render(<AvailabilityPanel draft={base} onDataChange={onDataChange} />));
  await flushInitialFetch();
  expect(onDataChange).toHaveBeenLastCalledWith(X);

  /* 在 debounce 內換去 cores=2 再換回來：父層先收到 null，換回快取
     命中的同一個物件 X 時也要再收到 X，不能停在 null */
  await act(async () => root.render(<AvailabilityPanel draft={{ ...base, cores: 2 }} onDataChange={onDataChange} />));
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); });
  expect(onDataChange).toHaveBeenLastCalledWith(null);

  await act(async () => root.render(<AvailabilityPanel draft={base} onDataChange={onDataChange} />));
  await act(async () => {});
  expect(onDataChange).toHaveBeenLastCalledWith(X);
});

test("switching back to a cached spec after a failed query re-reports the data", async () => {
  const X = { days: [{ date: dateStr(0), slots: [{ status: "available" }] }] };
  preview.mockResolvedValueOnce(X);
  preview.mockRejectedValueOnce(Object.assign(new Error("boom"), { status: 500 }));
  const onDataChange = vi.fn();
  const base = { resource_type: "vm", cores: 1, memory: 2048, disk_size: 20, template_id: "m005-cache-fail" };

  await act(async () => root.render(<AvailabilityPanel draft={base} onDataChange={onDataChange} />));
  await flushInitialFetch();
  expect(onDataChange).toHaveBeenLastCalledWith(X);

  await act(async () => root.render(<AvailabilityPanel draft={{ ...base, cores: 2 }} onDataChange={onDataChange} />));
  await waitForDebouncedFetch();
  expect(onDataChange).toHaveBeenLastCalledWith(null);
  expect(host.textContent).toContain("AvailabilityPanel.errorGeneric");

  await act(async () => root.render(<AvailabilityPanel draft={base} onDataChange={onDataChange} />));
  await act(async () => {});
  expect(onDataChange).toHaveBeenLastCalledWith(X);
});

test("the current hour is already past even though its end time has not arrived", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 0, 5, 14, 20, 0));
  const unavailable = new Set(Array.from({ length: 15 }, (_, i) => i));
  preview.mockResolvedValue({ days: [{ date: "2026-01-05", slots: hourlySlots("2026-01-05", unavailable) }] });
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={{ resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "l929-current-hour" }}
      />,
    ),
  );
  await flushInitialFetch();
  /* 14:00–15:00 還沒結束，但後端已回 unavailable；剩下的時段全可用，
     今天必須可點且標成 good，不能因為這一格把整天變成額滿 */
  const button = dayButton(5);
  expect(button.disabled).toBe(false);
  expect(button.className).toContain("calendarDayGood");
});

test("a remaining unavailable hour makes today unselectable", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 0, 5, 14, 20, 0));
  const unavailable = new Set([...Array.from({ length: 15 }, (_, i) => i), 18]);
  preview.mockResolvedValue({ days: [{ date: "2026-01-05", slots: hourlySlots("2026-01-05", unavailable) }] });
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={{ resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "l929-hour-18" }}
      />,
    ),
  );
  await flushInitialFetch();
  expect(dayButton(5).disabled).toBe(true);
});

test("selection warning only counts slots overlapping the entered times", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 0, 5, 14, 0, 0));
  const unavailable = new Set([9, 10, 11, 12, 13, 14, 15, 16]);
  preview.mockResolvedValue({ days: [{ date: "2026-01-08", slots: hourlySlots("2026-01-08", unavailable) }] });
  const draft = { resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "l050-times" };

  /* 09:00–17:00 額滿，但填 18:00–22:00 放得下，不可誤報額滿 */
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={draft}
        startAt="2026-01-08T18:00"
        endAt="2026-01-08T22:00"
        onChange={vi.fn()}
      />,
    ),
  );
  await flushInitialFetch();
  expect(host.textContent).not.toContain("AvailabilityPanel.selectionUnavailable");

  /* 同一份資料，填 08:00–12:00 和額滿時段重疊，要出現警告 */
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={draft}
        startAt="2026-01-08T08:00"
        endAt="2026-01-08T12:00"
        onChange={vi.fn()}
      />,
    ),
  );
  await act(async () => {});
  expect(host.textContent).toContain("AvailabilityPanel.selectionUnavailable");
});

test("a range ending on a day without availability data is not reported as full", async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date(2026, 0, 5, 14, 0, 0));
  preview.mockResolvedValue({ days: [{ date: "2026-01-08", slots: hourlySlots("2026-01-08") }] });
  await act(async () =>
    root.render(
      <AvailabilityPanel
        draft={{ resource_type: "vm", cores: 2, memory: 2048, disk_size: 20, template_id: "l050-no-data" }}
        startAt="2026-01-08T18:00"
        endAt="2026-01-09T22:00"
        onChange={vi.fn()}
      />,
    ),
  );
  await flushInitialFetch();
  /* 1/9 沒有資料，不等於額滿；1/8 選到的時段也都放得下 */
  expect(host.textContent).not.toContain("AvailabilityPanel.selectionUnavailable");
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
