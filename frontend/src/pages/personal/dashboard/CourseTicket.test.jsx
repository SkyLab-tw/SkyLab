// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));

import CourseTicket from "./CourseTicket";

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

test("shows the time in Taipei time, matching the session_date day", async () => {
  /* 台北 9/30 14:10–18:00 ＝ UTC 06:10–10:00；依瀏覽器時區（例如 UTC）會顯示 06:10–10:00 */
  await act(async () => {
    root.render(
      <CourseTicket
        course={{
          id: "c1", title: "Linux 入門", state: "later", session_date: "2026-09-30",
          start_at: "2026-09-30T06:10:00Z", end_at: "2026-09-30T10:00:00Z",
        }}
        onOpen={() => {}}
        now={Date.parse("2026-09-29T16:00:00Z")}
      />,
    );
  });

  expect(host.textContent).toContain("14:10–18:00");
  expect(host.textContent).not.toContain("06:10–10:00");
});

test("shows a Tokyo class in Tokyo time and counts its day by Tokyo", async () => {
  /* 東京 9/30 09:00–11:00 ＝ UTC 00:00–02:00；now 是東京 9/30 00:30（15:30Z 前一天），當天的課是今天 */
  await act(async () => {
    root.render(
      <CourseTicket
        course={{
          id: "c2", title: "Tokyo class", state: "later", session_date: "2026-09-30",
          start_at: "2026-09-30T00:00:00Z", end_at: "2026-09-30T02:00:00Z",
          timezone: "Asia/Tokyo",
        }}
        onOpen={() => {}}
        now={Date.parse("2026-09-29T15:30:00Z")}
      />,
    );
  });

  expect(host.textContent).toContain("09:00–11:00");
  expect(host.textContent).not.toContain("00:00–02:00");
  expect(host.textContent).toContain("今天");
});

test("omits the time field when a bound is missing or unparsable", async () => {
  await act(async () => {
    root.render(
      <CourseTicket
        course={{
          id: "c1", title: "Linux 入門", state: "later", session_date: "2026-09-30",
          start_at: "not-a-date", end_at: "2026-09-30T10:00:00Z",
        }}
        onOpen={() => {}}
        now={Date.parse("2026-09-29T16:00:00Z")}
      />,
    );
  });

  expect(host.textContent).not.toContain("CourseTicket.time");
});
