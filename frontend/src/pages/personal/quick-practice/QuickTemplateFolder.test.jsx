// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import QuickTemplateFolder from "./QuickTemplateFolder";
import styles from "./QuickTemplateFolder.module.scss";

vi.mock("react-i18next", async (original) => ({ ...await original(),
  useTranslation: () => ({
    t: (key, options) => (options ? `${key}:${JSON.stringify(options)}` : key),
    i18n: { language: "zh-TW" },
  }),
}));

let host, root;
async function render(template) {
  await act(async () => root.render(<QuickTemplateFolder template={template} onOpen={() => {}} />));
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

it("wraps the description in a box that keeps the accessible id and puts the full text in title", async () => {
  const description = "練習 SQL injection 與 Web 攻防，內容很長時截斷後仍可用 title 讀完";
  await render({
    id: "web", name: "Web 攻防演練", description, duration_hours: 24,
    per_student: { cpu_cores: 12, memory_mb: 20992 },
    nodes: [{ id: "kali", name: "kali", type: "lxc", resource_type: "lxc", cpu: 12, memory_mb: 20992 }],
  });
  const descEl = host.querySelector(`.${styles.description}`);
  expect(descEl).not.toBeNull();
  expect(descEl.textContent).toBe(description);
  expect(descEl.getAttribute("title")).toBe(description);
  expect(descEl.parentElement.classList).toContain(styles.descriptionBox);
  const button = host.querySelector("button");
  expect(button.getAttribute("aria-describedby")).toBe(descEl.id);
});

it("renders no description box when there is no description, so the spec row still sticks to the bottom", async () => {
  await render({
    id: "web", name: "Web 攻防演練", duration_hours: 24,
    per_student: { cpu_cores: 12, memory_mb: 20992 },
    nodes: [{ id: "kali", name: "kali", type: "lxc", resource_type: "lxc", cpu: 12, memory_mb: 20992 }],
  });
  expect(host.querySelector(`.${styles.descriptionBox}`)).toBeNull();
  expect(host.querySelector(`.${styles.description}`)).toBeNull();
  expect(host.querySelector("button").getAttribute("aria-describedby")).toBeNull();
});

it("puts the full name in title so a name clamped to two lines can still be read", async () => {
  const name = "Web 攻防演練：超長環境名稱，兩行放不下";
  await render({
    id: "web", name, description: "練習 SQL injection", duration_hours: 24,
    per_student: { cpu_cores: 12, memory_mb: 20992 },
    nodes: [{ id: "kali", name: "kali", type: "lxc", resource_type: "lxc", cpu: 12, memory_mb: 20992 }],
  });
  const nameEl = host.querySelector(`.${styles.name}`);
  expect(nameEl).not.toBeNull();
  expect(nameEl.textContent).toBe(name);
  expect(nameEl.getAttribute("title")).toBe(name);
});
