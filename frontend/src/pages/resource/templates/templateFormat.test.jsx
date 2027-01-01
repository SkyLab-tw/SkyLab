// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { formatBytes } from "./templateFormat";
import TemplateCloneDialog from "./TemplateCloneDialog";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { templateKeys } from "../../../queries/templates";

const mocks = vi.hoisted(() => ({
  clone: vi.fn(),
  get: vi.fn(),
  listOptions: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/templates", () => ({ TemplatesService: { clone: mocks.clone, get: mocks.get } }));
vi.mock("../../../services/gpu", () => ({ GpuService: { listOptions: mocks.listOptions } }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));

describe("formatBytes", () => {
  test("依大小換成 B／KB／MB", () => {
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(2048)).toBe("2 KB");
    expect(formatBytes(3.5 * 1024 * 1024)).toBe("3.5 MB");
  });
});

describe("TemplateCloneDialog", () => {
  let host;
  let root;

  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    mocks.clone.mockReset().mockResolvedValue({ tasks: [{}, {}, {}] });
    mocks.get.mockReset().mockResolvedValue({});
    mocks.listOptions.mockReset().mockResolvedValue([]);
    mocks.toast.error.mockReset();
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
  });

  test("一律顯示台數欄位，送出時帶上夾回 1–50 的台數", async () => {
    const onClose = vi.fn();
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={{ id: "tpl-1", name: "Ubuntu" }} onClose={onClose} />));
    });

    const countInput = document.querySelector("#clone-count");
    expect(countInput).not.toBeNull();

    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
      setter.call(countInput, "3");
      countInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });

    expect(mocks.clone).toHaveBeenCalledWith("tpl-1", expect.objectContaining({ count: 3 }));
    expect(mocks.toast.success).toHaveBeenCalledWith("TemplateCloneDialog.cloneQueuedMultiple");
    expect(onClose).toHaveBeenCalled();
  });

  async function submitWithCount(inputValue, expectedCount) {
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={{ id: "tpl-1", name: "Ubuntu" }} onClose={vi.fn()} />));
    });
    const countInput = document.querySelector("#clone-count");
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
      setter.call(countInput, inputValue);
      countInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });
    expect(mocks.clone).toHaveBeenCalledWith("tpl-1", expect.objectContaining({ count: expectedCount }));
  }

  test("台數超過 50 時夾回 50 再送出", async () => {
    await submitWithCount("999", 50);
  });

  test("台數為 0 時夾回 1 再送出", async () => {
    await submitWithCount("0", 1);
  });

  test("台數為負數時夾回 1 再送出", async () => {
    await submitWithCount("-1", 1);
  });

  test("台數打成小數時捨去成整數再送出（後端 count 是整數）", async () => {
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={{ id: "tpl-1", name: "Ubuntu" }} onClose={vi.fn()} />));
    });

    const countInput = document.querySelector("#clone-count");
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
      setter.call(countInput, "2.5");
      countInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });

    expect(mocks.clone).toHaveBeenCalledWith("tpl-1", expect.objectContaining({ count: 2 }));
  });

  test("不需要 GPU 的範本不抓 GPU 清單", async () => {
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={{ id: "tpl-1", name: "Ubuntu" }} onClose={vi.fn()} />));
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    expect(mocks.listOptions).not.toHaveBeenCalled();
    expect(document.querySelector("#clone-gpu")).toBeNull();
  });

  test("需要 GPU 的範本只列同節點叢集的 GPU；載不到時顯示載入失敗並可重試", async () => {
    const gpuTemplate = { id: "tpl-g", name: "CUDA", requires_gpu: true, resource_type: "qemu", node: "pve-a" };
    mocks.listOptions.mockResolvedValueOnce([
      { mapping_id: "h200", description: "H200", available_count: 2, capacity_count: 4, profiles: [] },
    ]);
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={gpuTemplate} onClose={vi.fn()} />));
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    expect(mocks.listOptions).toHaveBeenCalledWith({ node: "pve-a" });
    const select = document.querySelector("#clone-gpu");
    expect(select.disabled).toBe(false);
    expect([...select.options].map((o) => o.value)).toEqual(["", "h200"]);
    expect(document.body.textContent).not.toContain("TemplateCloneDialog.gpuNoneWarning");

    await act(async () => root.unmount());
    root = createRoot(host);
    mocks.listOptions.mockRejectedValueOnce(new Error("boom"));
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={gpuTemplate} onClose={vi.fn()} />));
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    expect(mocks.toast.error).toHaveBeenCalledWith("Error.generic");
    expect(document.querySelector("#clone-gpu").disabled).toBe(false);
    expect(document.body.textContent).toContain("TemplateCloneDialog.gpuLoadFailed");
    expect(document.body.textContent).not.toContain("TemplateCloneDialog.gpuNoneWarning");

    const retryButton = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("Error.retry"));
    expect(retryButton).toBeDefined();
    mocks.listOptions.mockResolvedValueOnce([
      { mapping_id: "h200", description: "H200", available_count: 2, capacity_count: 4, profiles: [] },
    ]);
    await act(async () => { retryButton.click(); });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect([...document.querySelector("#clone-gpu").options].map((o) => o.value)).toEqual(["", "h200"]);
    expect(document.body.textContent).not.toContain("TemplateCloneDialog.gpuLoadFailed");
  });

  test("範本沒有規格資料且沒動滑桿時，送出 cores／memory 為 null 並標示沿用範本規格", async () => {
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={{ id: "tpl-spec", name: "Ubuntu", resource_type: "lxc" }} onClose={vi.fn()} />));
    });

    expect(document.body.textContent).toContain("TemplateCloneDialog.specFollowsTemplate");

    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });

    expect(mocks.clone).toHaveBeenCalledWith("tpl-spec", expect.objectContaining({ cores: null, memory: null }));
  });

  test("動過核心滑桿後只送使用者選的核心，記憶體仍為 null", async () => {
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={{ id: "tpl-spec", name: "Ubuntu", resource_type: "lxc" }} onClose={vi.fn()} />));
    });

    const coresInput = document.querySelector("#clone-cores");
    await act(async () => {
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
      setter.call(coresInput, "4");
      coresInput.dispatchEvent(new Event("input", { bubbles: true }));
    });

    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });

    expect(mocks.clone).toHaveBeenCalledWith("tpl-spec", expect.objectContaining({ cores: 4, memory: null }));
  });

  test("有範本規格時送出範本的 cores／memory", async () => {
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={{ id: "tpl-spec", name: "Ubuntu", resource_type: "lxc", default_cores: 4, default_memory: 8192 }} onClose={vi.fn()} />));
    });

    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });

    expect(mocks.clone).toHaveBeenCalledWith("tpl-spec", expect.objectContaining({ cores: 4, memory: 8192 }));
  });

  test("單一範本查詢回填規格時，未動滑桿送出查詢到的 cores／memory", async () => {
    mocks.get.mockResolvedValue({ id: "tpl-detail", name: "Ubuntu", resource_type: "qemu", default_cores: 8, default_memory: 16384 });
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={{ id: "tpl-detail", name: "Ubuntu", resource_type: "qemu" }} onClose={vi.fn()} />));
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });

    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });

    expect(mocks.clone).toHaveBeenCalledWith("tpl-detail", expect.objectContaining({ cores: 8, memory: 16384 }));
  });

  test("單一範本查詢的舊快取不蓋掉清單的新規格，重抓未完成就送出仍用清單值", async () => {
    const client = createTestQueryClient();
    client.setQueryData(templateKeys.detail("tpl-stale"), { id: "tpl-stale", default_cores: 4, default_memory: 8192 });
    await client.invalidateQueries({ queryKey: templateKeys.detail("tpl-stale") });
    mocks.get.mockImplementation(() => new Promise(() => {}));
    await act(async () => {
      root.render(withQueryClient(
        <TemplateCloneDialog
          template={{ id: "tpl-stale", name: "Ubuntu", resource_type: "qemu", default_cores: 8, default_memory: 16384 }}
          onClose={vi.fn()}
        />,
        client,
      ));
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });

    expect(mocks.clone).toHaveBeenCalledWith("tpl-stale", expect.objectContaining({ cores: 8, memory: 16384 }));
  });

  test("單一範本查詢的舊快取不補規格，清單沒有規格且重抓未完成時送出 null", async () => {
    const client = createTestQueryClient();
    client.setQueryData(templateKeys.detail("tpl-stale"), { id: "tpl-stale", default_cores: 4, default_memory: 8192 });
    await client.invalidateQueries({ queryKey: templateKeys.detail("tpl-stale") });
    mocks.get.mockImplementation(() => new Promise(() => {}));
    await act(async () => {
      root.render(withQueryClient(
        <TemplateCloneDialog template={{ id: "tpl-stale", name: "Ubuntu", resource_type: "qemu" }} onClose={vi.fn()} />,
        client,
      ));
    });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });

    expect(document.body.textContent).toContain("TemplateCloneDialog.specFollowsTemplate");
    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });

    expect(mocks.clone).toHaveBeenCalledWith("tpl-stale", expect.objectContaining({ cores: null, memory: null }));
  });

  test("送出中取消與關閉鈕停用，按取消不會關閉；送出完成才關閉", async () => {
    const onClose = vi.fn();
    let resolveClone;
    mocks.clone.mockImplementation(() => new Promise((resolve) => { resolveClone = resolve; }));
    await act(async () => {
      root.render(withQueryClient(<TemplateCloneDialog template={{ id: "tpl-1", name: "Ubuntu" }} onClose={onClose} />));
    });

    const submit = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.submit"));
    await act(async () => { submit.click(); });

    const cancel = [...document.querySelectorAll("button")]
      .find((button) => button.textContent.includes("TemplateCloneDialog.cancel"));
    expect(cancel.disabled).toBe(true);
    expect(submit.disabled).toBe(true);
    const closeButton = document.querySelector('button[aria-label="Modal.close"]');
    expect(closeButton.disabled).toBe(true);

    await act(async () => { cancel.click(); });
    expect(onClose).not.toHaveBeenCalled();
    await act(async () => {
      window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    expect(onClose).not.toHaveBeenCalled();

    await act(async () => { resolveClone({ tasks: [{}] }); });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
