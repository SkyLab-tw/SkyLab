// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { LayoutContext } from "../layout/layoutContext";
import useAiScreen from "./useAiScreen";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;
const registrations = [];

function Probe({ id, state }) {
  useAiScreen(id, state);
  return null;
}

beforeEach(() => {
  registrations.length = 0;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function render(ui) {
  await act(async () => {
    root.render(
      <LayoutContext.Provider
        value={{ registerSurface: (surfaceId, api) => registrations.push([surfaceId, api]) }}
      >
        {ui}
      </LayoutContext.Provider>,
    );
  });
}

describe("useAiScreen", () => {
  test("registers only getState, with the latest state, and unregisters on unmount", async () => {
    await render(<Probe id="class-setup" state={{ step: 1 }} />);
    expect(registrations).toHaveLength(1);
    expect(registrations[0][0]).toBe("class-setup");
    expect(Object.keys(registrations[0][1])).toEqual(["getState"]);
    expect(registrations[0][1].getState()).toEqual({ step: 1 });

    await render(<Probe id="class-setup" state={{ step: 2 }} />);
    expect(registrations[0][1].getState()).toEqual({ step: 2 });

    await act(async () => root.unmount());
    expect(registrations.at(-1)).toEqual(["class-setup", null]);
  });
});
