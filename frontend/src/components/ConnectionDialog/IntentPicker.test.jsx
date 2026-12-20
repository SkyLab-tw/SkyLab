// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import IntentPicker from "./IntentPicker";
import { INTENT } from "./intents";

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

let root;
let host;

beforeEach(() => {
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

test("an unavailable intent is disabled and shows its reason instead of the description", async () => {
  const onChange = vi.fn();
  await act(async () => {
    root.render(
      <IntentPicker
        value={null}
        onChange={onChange}
        intents={[INTENT.PUBLISH, INTENT.PEER]}
        unavailable={{ [INTENT.PEER]: "已達 6 條上限" }}
      />,
    );
  });

  const [publish, peer] = host.querySelectorAll("button");
  expect(publish.disabled).toBe(false);
  expect(publish.textContent).toContain("ConnectionDialog.intentPublishDesc");
  expect(peer.disabled).toBe(true);
  expect(peer.textContent).toContain("已達 6 條上限");
  expect(peer.textContent).not.toContain("ConnectionDialog.intentPeerDesc");

  await act(async () => { peer.click(); });
  expect(onChange).not.toHaveBeenCalled();
  await act(async () => { publish.click(); });
  expect(onChange).toHaveBeenCalledWith(INTENT.PUBLISH);
});
