// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import BatchActionBar from "./BatchActionBar";

const mocks = vi.hoisted(() => ({
  batchActionInChunks: vi.fn(),
  confirm: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
  trashedToast: vi.fn(),
  onDone: vi.fn(),
  onClear: vi.fn(),
  t: (key, options) => {
    if (!options) return key;
    const { ns: _ns, ...rest } = options;
    return Object.keys(rest).length ? `${key} ${JSON.stringify(rest)}` : key;
  },
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../services/resources", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    ResourcesService: { batchActionInChunks: mocks.batchActionInChunks },
  };
});
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../hooks/useTrashedToast", () => ({ useTrashedToast: () => mocks.trashedToast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/DataToolbar/BatchBar", () => ({
  default: ({ children, countLabel }) => <div aria-label={countLabel}>{children}</div>,
  BatchAction: ({ label, disabled, onClick }) => (
    <button type="button" disabled={disabled} onClick={onClick}>{label}</button>
  ),
  BatchDivider: () => <span />,
}));
vi.mock("../../../components/PowerMenu/PowerMenu", () => ({
  default: ({ items = [], onControl }) => (
    <div>
      {items.map((item) => (
        <button
          key={item.action}
          type="button"
          data-action={item.action}
          disabled={item.disabled}
          onClick={() => onControl(item.action)}
        >
          {item.label}
        </button>
      ))}
    </div>
  ),
}));

let root;
let host;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderBar(selected) {
  await act(async () => {
    root.render(
      <BatchActionBar selected={selected} onDone={mocks.onDone} onClear={mocks.onClear} />,
    );
  });
  await flush();
}

async function clickButton(label) {
  const button = [...host.querySelectorAll("button")].find((b) => b.textContent.includes(label));
  expect(button, `找不到按鈕 ${label}`).toBeTruthy();
  await act(async () => { button.click(); });
  await flush();
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("BatchActionBar 失敗提示", () => {
  test("部分失敗時把後端逐台原因帶進錯誤提示，同一原因只列一次", async () => {
    const selected = [101, 102, 103, 104].map((vmid) => ({
      vmid, name: `vm-${vmid}`, type: "qemu", status: "stopped",
    }));
    mocks.batchActionInChunks.mockResolvedValue({
      total: 4, succeeded: 1, failed: 3,
      results: [
        { vmid: 101, success: true },
        { vmid: 102, success: false, message: "時段已結束" },
        { vmid: 103, success: false, message: "時段已結束" },
        { vmid: 104, success: false, message: "顯卡調整套用中" },
      ],
    });

    await renderBar(selected);
    await clickButton("ResourceMgmtPage.actionStart");

    expect(mocks.batchActionInChunks).toHaveBeenCalledWith([101, 102, 103, 104], "start", expect.any(Object));
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    const message = mocks.toast.error.mock.calls[0][0];
    expect(message).toContain("ResourceMgmtPage.batchFailedKeptToast");
    expect(message).toContain('"vmid":102');
    expect(message).toContain('"message":"時段已結束"');
    expect(message).toContain('"vmid":104');
    expect(message).toContain('"message":"顯卡調整套用中"');
    /* 102 與 103 是同一個原因：提示裡只出現一次 */
    expect(message.match(/時段已結束/g)).toHaveLength(1);
    expect(mocks.onDone).toHaveBeenCalledWith([102, 103, 104], [101, 102, 103, 104]);
  });

  test("批量刪除部分失敗時，成功的仍給復原提示，失敗的帶原因", async () => {
    const selected = [101, 102, 103].map((vmid) => ({
      vmid, name: `vm-${vmid}`, type: "qemu", status: "running",
    }));
    mocks.confirm.mockResolvedValue(true);
    mocks.batchActionInChunks.mockResolvedValue({
      total: 3, succeeded: 2, failed: 1,
      results: [
        { vmid: 101, success: true, trashed: true },
        { vmid: 102, success: true, trashed: true },
        { vmid: 103, success: false, message: "範本更新中的暫存母機不能刪除" },
      ],
    });

    await renderBar(selected);
    await clickButton("ResourceMgmtPage.delete");

    expect(mocks.trashedToast).toHaveBeenCalledWith({
      items: [
        { kind: "resource", id: 101 },
        { kind: "resource", id: 102 },
      ],
    });
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    const message = mocks.toast.error.mock.calls[0][0];
    expect(message).toContain('"vmid":103');
    expect(message).toContain('"message":"範本更新中的暫存母機不能刪除"');
    expect(mocks.onDone).toHaveBeenCalledWith([103], [101, 102, 103]);
  });

  test("全部成功時跳成功提示，onDone 不保留任何勾選", async () => {
    const selected = [101, 102].map((vmid) => ({
      vmid, name: `vm-${vmid}`, type: "qemu", status: "stopped",
    }));
    mocks.batchActionInChunks.mockResolvedValue({
      total: 2, succeeded: 2, failed: 0,
      results: [
        { vmid: 101, success: true },
        { vmid: 102, success: true },
      ],
    });

    await renderBar(selected);
    await clickButton("ResourceMgmtPage.actionStart");

    expect(mocks.toast.success).toHaveBeenCalledTimes(1);
    expect(mocks.toast.warning).not.toHaveBeenCalled();
    expect(mocks.toast.error).not.toHaveBeenCalled();
    expect(mocks.onDone).toHaveBeenCalledWith([], [101, 102]);
  });

  test("部分結果未知時跳警告而非錯誤，未知的機器不保留勾選", async () => {
    const selected = [101, 102, 103].map((vmid) => ({
      vmid, name: `vm-${vmid}`, type: "qemu", status: "stopped",
    }));
    mocks.batchActionInChunks.mockResolvedValue({
      total: 3, succeeded: 2, failed: 1, unknown: 1,
      results: [
        { vmid: 101, success: true },
        { vmid: 102, success: false, unknown: true, message: "請求逾時" },
        { vmid: 103, success: true },
      ],
    });

    await renderBar(selected);
    await clickButton("ResourceMgmtPage.actionStart");

    expect(mocks.toast.warning).toHaveBeenCalledTimes(1);
    const message = mocks.toast.warning.mock.calls[0][0];
    expect(message).toContain("ResourceMgmtPage.batchSuccessToast");
    expect(message).toContain("BatchResult.unknownStillProcessing");
    expect(message).toContain('"count":1');
    expect(mocks.toast.error).not.toHaveBeenCalled();
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.onDone).toHaveBeenCalledWith([], [101, 102, 103]);
  });

  test("失敗與未知都有時：警告只算真正失敗的台數，原因不含逾時，未知的不保留勾選", async () => {
    const selected = [101, 102, 103].map((vmid) => ({
      vmid, name: `vm-${vmid}`, type: "qemu", status: "stopped",
    }));
    mocks.batchActionInChunks.mockResolvedValue({
      total: 3, succeeded: 1, failed: 2, unknown: 1,
      results: [
        { vmid: 101, success: true },
        { vmid: 102, success: false, message: "時段已結束" },
        { vmid: 103, success: false, unknown: true, message: "請求逾時" },
      ],
    });

    await renderBar(selected);
    await clickButton("ResourceMgmtPage.actionStart");

    expect(mocks.toast.warning).toHaveBeenCalledTimes(1);
    const message = mocks.toast.warning.mock.calls[0][0];
    expect(message).toContain("ResourceMgmtPage.batchFailedKeptToast");
    expect(message).toContain('"failed":1');
    expect(message).toContain('"message":"時段已結束"');
    expect(message).not.toContain("請求逾時");
    expect(message).toContain("BatchResult.unknownStillProcessing");
    expect(mocks.toast.error).not.toHaveBeenCalled();
    expect(mocks.onDone).toHaveBeenCalledWith([102], [101, 102, 103]);
  });
});
