// @vitest-environment happy-dom
/**
 * 批量關機示範：勾選含未運行機器的列時，進度與完成訊息只算運行中的那幾台，
 * 與批量列「會略過 N 台未運行的機器」的提示一致，不把略過的機器算進送出台數。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const toastMock = vi.hoisted(() => ({ success: vi.fn(), info: vi.fn(), error: vi.fn() }));

vi.mock("../../../hooks/useToast", () => ({ useToast: () => toastMock }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({
  useConfirm: () => async () => false,
}));
vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../../components/DataToolbar/ToolbarSearch", () => ({ default: () => null }));
vi.mock("../../../components/SegmentedControl/SegmentedControl", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));
vi.mock("../../../components/PowerMenu/PowerMenu", () => ({ default: () => null }));
vi.mock("../../../components/FileDropzone/FileDropzone", () => ({ default: () => null }));
vi.mock("../../../components/FileDropzone/FileDropOverlay", () => ({ default: () => null }));
vi.mock("../../../components/Switch/Switch", () => ({ default: () => null }));
vi.mock("../../../components/Pagination/Pagination", () => ({ default: () => null }));

import { TablesSection } from "./DataSections";

let host;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.useFakeTimers();
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  toastMock.success.mockReset();
  toastMock.info.mockReset();
  toastMock.error.mockReset();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

test("全選含未運行機器後按關機，只對運行中的機器計數", async () => {
  await act(async () => root.render(<TablesSection />));

  const selectAll = host.querySelector('input[aria-label="全選"]');
  expect(selectAll).not.toBeNull();
  await act(async () => selectAll.click());

  const shutdown = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("關機"));
  expect(shutdown).toBeTruthy();
  /* 5 台全選、2 台運行中：提示與送出數目都以運行中的 2 台為準 */
  expect(shutdown.title).toBe("會略過 3 台未運行的機器");

  await act(async () => shutdown.click());
  await act(async () => {
    vi.advanceTimersByTime(1000);
  });

  expect(toastMock.success).toHaveBeenCalledTimes(1);
  expect(toastMock.success).toHaveBeenCalledWith("示範：已對 2 台送出關機");
});
