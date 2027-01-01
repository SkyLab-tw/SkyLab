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
