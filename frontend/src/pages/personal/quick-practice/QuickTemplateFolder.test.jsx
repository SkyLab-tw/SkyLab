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
