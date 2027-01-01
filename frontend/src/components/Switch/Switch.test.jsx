// @vitest-environment happy-dom
import { act } from "react";
import { describe, expect, test, vi } from "vitest";
import Switch from "./Switch";
import { host, root, setupRoot } from "../../testUtils";

async function render(props) {
  await act(async () => root.render(<Switch {...props} />));
  return host.querySelector('[role="switch"]');
}

setupRoot();

describe("Switch", () => {
  test("停用時不能切換", async () => {
    const onChange = vi.fn();
    const sw = await render({ checked: false, onChange, label: "啟用", disabled: true });
    await act(async () => sw.click());
    expect(onChange).not.toHaveBeenCalled();
  });
});
