import { expect, it } from "vitest";
import { MAX_BARS, MIN_BARS, ticketBarcode } from "./ticketBarcode";

const doneCount = (bars) => bars.filter((bar) => bar.done).length;

it("gives each course its own, stable pattern", () => {
  const widths = (id) => ticketBarcode(id, 24, 0).map((bar) => `${bar.width}:${bar.gap}`).join(",");
  expect(widths("course-1")).toBe(widths("course-1"));
  expect(widths("course-1")).not.toBe(widths("course-2"));
});

it("never hides a first answer or shows an unfinished course as full", () => {
  expect(doneCount(ticketBarcode("course-1", 100, 1))).toBe(1);
  expect(doneCount(ticketBarcode("course-1", 100, 99))).toBe(MAX_BARS - 1);
  expect(ticketBarcode("course-1", 18, 18).every((bar) => bar.done)).toBe(true);
  expect(doneCount(ticketBarcode("course-1", 18, 0))).toBe(0);
});

it("draws each question as a cluster of thin bars when there are only a few", () => {
  const bars = ticketBarcode("course-1", 3, 1);
  expect(bars.length).toBeGreaterThanOrEqual(MIN_BARS);
  // 三叢：只有叢與叢的交界是寬空隙，第一叢（做完的那題）整叢塗滿
  const groupEnds = bars.map((bar, index) => (bar.gap >= 4 ? index : -1)).filter((index) => index >= 0);
  expect(groupEnds).toHaveLength(2);
  const perGroup = bars.length / 3;
  expect(bars.slice(0, perGroup).every((bar) => bar.done)).toBe(true);
  expect(bars.slice(perGroup).some((bar) => bar.done)).toBe(false);
});

it("draws nothing when there are no questions", () => {
  expect(ticketBarcode("course-1", 0, 0)).toEqual([]);
  expect(ticketBarcode("course-1", undefined, undefined)).toEqual([]);
});
