// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import Switch from "./Switch";

let host, root;

async function render(props) {
  await act(async () => root.render(<Switch {...props} />));
  return host.querySelector('[role="switch"]');
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

describe("Switch", () => {
  test("停用時不能切換", async () => {
    const onChange = vi.fn();
    const sw = await render({ checked: false, onChange, label: "啟用", disabled: true });
    await act(async () => sw.click());
    expect(onChange).not.toHaveBeenCalled();
  });
});
