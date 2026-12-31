import { afterEach, expect, it } from "vitest";
import { TERMINAL_ROWS, buildTerminal, daysUntil, formatRelative, formatUptime } from "./terminalLines";

const ORIGINAL_TZ = process.env.TZ;
afterEach(() => {
  if (ORIGINAL_TZ === undefined) delete process.env.TZ;
  else process.env.TZ = ORIGINAL_TZ;
});

const GB = 1024 ** 3;
const HOUR = 3_600_000;
const now = new Date(2026, 8, 26, 12, 0).getTime();
const t = (key, options) => (options ? `${key}:${JSON.stringify(options)}` : key);
const dateOnly = (daysFromToday) => {
  const date = new Date(now);
  date.setDate(date.getDate() + daysFromToday);
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
};
const keysOf = ({ rows }) => rows.map((row) => row.key ?? row.kind);
const build = (machine, view = machine.status) => buildTerminal(machine, { view, now, lang: "zh-TW", t });
const buildAt = (machine, nowMs, view = machine.status) => buildTerminal(machine, { view, now: nowMs, lang: "zh-TW", t });

const running = {
  vmid: 104, name: "ml-lab-03", type: "qemu", status: "running",
  guest_os: { pretty_name: "Ubuntu 24.04.1 LTS" }, usedAt: now - 3 * HOUR,
  uptime: 134 * 60, ip_address: "10.20.3.41", cpu: 0.18, maxcpu: 4, mem: 3.1 * GB, maxmem: 8 * GB,
};

it("prints a running machine's details, with usage as text-mode meters", () => {
  const terminal = build(running);
  expect(keysOf(terminal)).toEqual(["comment", "last", "uptime", "ip", "cpu", "memory"]);
  const [header, last, uptime, , cpu, memory] = terminal.rows;
  expect(header.text).toBe("# vm 104  Ubuntu 24.04.1 LTS");
  expect(last.value).toBe("3 小時前");
  expect(uptime.value).toBe("2 h 14 min");
  expect(cpu).toMatchObject({ share: 0.18, label: "18%", high: false });
  expect(memory).toMatchObject({ label: "3.1/8G", high: false });
  expect(terminal.footer).toBeNull();
});

it("leaves out whatever the API did not send instead of printing placeholders", () => {
  const terminal = build({ vmid: 5, name: "bare", type: "lxc", status: "running" });
  expect(keysOf(terminal)).toEqual(["comment"]);
  expect(terminal.rows[0].text).toBe("# lxc 5");
  expect(JSON.stringify(terminal)).not.toMatch(/undefined|NaN/);
});

it("puts a close expiry and a scheduled auto-stop first, dropping meters when out of room", () => {
  const autoStop = new Date(now);
  autoStop.setHours(18, 30);
  const terminal = build({ ...running, expiry_date: dateOnly(3), auto_stop_at: autoStop.toISOString(), auto_stop_reason: "idle" });
  expect(keysOf(terminal).slice(0, 4)).toEqual(["comment", "stop", "expires", "last"]);
  expect(terminal.rows).toHaveLength(TERMINAL_ROWS);
  expect(keysOf(terminal)).not.toContain("memory");
  expect(terminal.rows[1]).toMatchObject({ value: "18:30  LifecycleCard.reasonIdle", tone: "warn" });
  expect(terminal.rows[2].value).toContain('OverviewTab.expiryDaysLeft:{"count":3}');
});

it("skips far-off expiry dates and auto-stops that already passed", () => {
  const terminal = build({ ...running, expiry_date: dateOnly(30), auto_stop_at: new Date(now - HOUR).toISOString() });
  expect(keysOf(terminal)).not.toContain("expires");
  expect(keysOf(terminal)).not.toContain("stop");
});

it("keeps a stopped machine to what still matters and marks it powered off", () => {
  process.env.TZ = "Asia/Taipei";
  /* 台北 12/20 07:00：還沒到 08:00 截止，顯示今天到期並附截止時刻 */
  const terminal = buildAt({ ...running, status: "stopped", expiry_date: "2026-12-20" }, Date.parse("2026-12-19T23:00:00Z"), "stopped");
  expect(keysOf(terminal)).toEqual(["comment", "expires", "last"]);
  expect(terminal.rows[1].value).toContain("OverviewTab.expiryTodayCutoff");
  expect(terminal.rows[1].value).toContain("08:00 截止");
  expect(terminal.footer).toMatchObject({ text: "○ powered off", tone: "dim" });
});

it("shows expired on expiry day after the 08:00 cutoff, not today", () => {
  process.env.TZ = "Asia/Taipei";
  /* 台北 12/20 10:00：已過 08:00 截止 */
  const terminal = buildAt({ ...running, status: "stopped", expiry_date: "2026-12-20" }, Date.parse("2026-12-20T02:00:00Z"), "stopped");
  expect(keysOf(terminal)).toEqual(["comment", "expired", "last"]);
  expect(terminal.rows[1].value).toContain("OverviewTab.expiryExpiredNow");
  expect(terminal.rows[1].value).not.toContain("expiryToday");
});

it("uses a window end's own time as the cutoff instead of 00:00 UTC", () => {
  process.env.TZ = "Asia/Taipei";
  const machine = { ...running, window_end_at: "2026-12-20T10:00:00Z" }; // 台北 12/20 18:00
  /* 台北 12/20 10:00：還沒到時段迄，顯示 18:00 截止而不是 08:00 */
  const before = buildAt(machine, Date.parse("2026-12-20T02:00:00Z"));
  const beforeRow = before.rows.find((row) => row.key === "expires");
  expect(beforeRow.value).toContain("ExpiryDate.cutoff");
  expect(beforeRow.value).toContain("18:00");
  expect(beforeRow.value).not.toContain("08:00");

  /* 台北 12/20 19:00：時段已結束 */
  const after = buildAt(machine, Date.parse("2026-12-20T11:00:00Z"));
  expect(after.rows.find((row) => row.key === "expired")).toBeDefined();
});

it.each([
  ["scheduled", "○ scheduled", "dim"],
  ["paused", "○ paused", "dim"],
  ["deleting", "○ deleting", "danger"],
])("prints its own status row and footer for %s instead of status unknown", (status, footerText, tone) => {
  const terminal = build({ vmid: 107, name: "lab", type: "qemu", status, usedAt: now - HOUR });
  expect(terminal.rows[1]).toMatchObject({ key: "status", value: status, tone });
  expect(terminal.rows[1].value).not.toBe("unknown");
  expect(terminal.footer).toMatchObject({ text: footerText, tone: "dim" });
  expect(JSON.stringify(terminal)).not.toContain('"unknown"');
});

it("tells how long ago an expired machine ran out", () => {
  const terminal = build({ ...running, status: "expired", expiry_date: dateOnly(-5) });
  expect(terminal.rows[1]).toMatchObject({ key: "expired", tone: "danger" });
  expect(terminal.rows[1].value).toContain('OverviewTab.expiryExpired:{"count":5}');
});

it("prints the boot log while starting and a console prompt while connecting", () => {
  const booting = build({ ...running, type: "lxc" }, "starting");
  expect(booting.boot[0].text).toContain("lxc-start");
  expect(booting.boot.every((line) => line.kind === "log" || line.tone === "dim")).toBe(true);
  expect(booting.footer.cursor).toBe(true);
  expect(build(running, "connecting").footer).toMatchObject({ text: "$ console", cursor: true });
  expect(build({ ...running, status: "failed" }).rows[1]).toMatchObject({ kind: "log", tag: "FAIL" });
});

it("flags meters that are nearly full", () => {
  const [, , , , cpu, memory] = build({ ...running, cpu: 0.91, mem: 7.5 * GB }).rows;
  expect(cpu.high).toBe(true);
  expect(memory).toMatchObject({ high: true, label: "7.5/8G" });
});

it("formats relative times in the interface language", () => {
  expect(formatRelative(now - 20_000, now, "zh-TW")).toBe("現在");
  expect(formatRelative(now - 3 * 60_000, now, "ja")).toBe("3 分前");
  expect(formatRelative(now - 26 * HOUR, now, "en")).toBe("yesterday");
});

it("counts days by calendar day for relative dates, not by elapsed hours", () => {
  /* now 是 9/26 12:00（本地）；46 小時前是 9/24 10:00，跨兩個日曆日，是前天不是昨天 */
  expect(formatRelative(now - 46 * HOUR, now, "zh-TW")).toBe("前天");
  expect(formatRelative(now - 46 * HOUR, now, "en")).toBe("2 days ago");
  /* 25 小時前是 9/25 11:00，只差一個日曆日，還是昨天 */
  expect(formatRelative(now - 25 * HOUR, now, "en")).toBe("yesterday");
});

it("formats uptime and date-only expiry in local time", () => {
  expect(formatUptime(20)).toBe("<1 min");
  expect(formatUptime(45 * 60)).toBe("45 min");
  expect(formatUptime((3 * 24 + 4) * 3600)).toBe("3 d 4 h");
  expect(formatUptime(null)).toBeNull();
  expect(daysUntil(dateOnly(2), now)).toBe(2);
});

it("warns about a window-only machine expiring soon, using the earlier of the two dates", () => {
  const inDays = (days) => {
    const date = new Date(now);
    date.setDate(date.getDate() + days);
    return date.toISOString();
  };

  /* 沒有 expiry_date，只有 window_end_at 是明天 */
  const windowOnly = build({ ...running, window_end_at: inDays(1) });
  const windowExpiry = windowOnly.rows.find((row) => row.key === "expires");
  expect(windowExpiry).toBeDefined();
  expect(windowExpiry.value).toContain('OverviewTab.expiryDaysLeft:{"count":1}');

  /* 兩者都有時取較早者：時段迄比到期日早 */
  const windowEarlier = build({ ...running, expiry_date: dateOnly(5), window_end_at: inDays(2) });
  expect(windowEarlier.rows.find((row) => row.key === "expires").value).toContain('OverviewTab.expiryDaysLeft:{"count":2}');

  /* 到期日比時段迄早 */
  const expiryEarlier = build({ ...running, expiry_date: dateOnly(2), window_end_at: inDays(5) });
  expect(expiryEarlier.rows.find((row) => row.key === "expires").value).toContain('OverviewTab.expiryDaysLeft:{"count":2}');

  /* 時段迄還在七天外時不佔一行 */
  expect(keysOf(build({ ...running, window_end_at: inDays(30) }))).not.toContain("expires");
});

it("does not repeat the window end as an expiry row on a stopped machine", () => {
  const stopped = { vmid: 484, type: "lxc", status: "stopped" };
  /* window_end_at 與 expiry_date 都是昨天，不抑制時會在 window 後多印一行 expired */
  const terminal = build({ ...stopped, expiry_date: dateOnly(-1), start_blocked_reason: "window_ended", window_end_at: new Date(now - 24 * HOUR).toISOString() });
  expect(keysOf(terminal)).toEqual(["comment", "window"]);
  expect(keysOf(terminal)).not.toContain("expired");
  expect(keysOf(terminal)).not.toContain("expires");
});

it("still shows a close expiry next to a not-yet-started window on a stopped machine", () => {
  const terminal = build({
    vmid: 484, type: "lxc", status: "stopped",
    expiry_date: dateOnly(3),
    start_blocked_reason: "window_not_started",
    window_start_at: new Date(2026, 9, 1, 9, 0).toISOString(),
  });
  expect(keysOf(terminal)).toEqual(["comment", "window", "expires"]);
  expect(terminal.rows[1].value).toContain("HomeOverview.windowStarts");
  expect(terminal.rows[2].value).toContain('OverviewTab.expiryDaysLeft:{"count":3}');
});

it("prints the approved time window when it blocks starting a stopped machine", () => {
  const stopped = { vmid: 484, type: "lxc", status: "stopped" };
  const ended = build({ ...stopped, start_blocked_reason: "window_ended", window_end_at: new Date(2026, 8, 9, 23, 59).toISOString() });
  expect(ended.rows[1]).toMatchObject({ key: "window", value: "9/9  HomeOverview.windowEnded", tone: "danger" });

  const upcoming = build({ ...stopped, start_blocked_reason: "window_not_started", window_start_at: new Date(2026, 9, 1, 9, 0).toISOString() });
  expect(upcoming.rows[1]).toMatchObject({ key: "window", value: "10/1 09:00  HomeOverview.windowStarts", tone: "warn" });

  expect(keysOf(build(stopped))).not.toContain("window");
});
