// @vitest-environment happy-dom
/**
 * 顯卡選單（GpuPicker）：只收 props 的顯卡下拉＋選到 vGPU 卡時的規格下拉。
 * 假資料照後端 backend/app/schemas/gpu.py 的 VmGpuOption（繼承 GPUSummary）與 GPUProfileOption。
 */
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import i18n from "../../i18n";
import GpuPicker from "./GpuPicker";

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

/** 一筆 VmGpuOption：GPUSummary 的欄位＋顯卡調整多出來的 selectable／blocked_reason／needs_move／target_node／node_free */
const option = (over) => ({
  mapping_id: "gpu",
  description: "",
  model: "",
  vram: "",
  node: "pve-a",
  physical_gpu_count: 1,
  device_count: 2,
  capacity_count: 2,
  used_count: 0,
  available_count: 2,
  is_sriov: false,
  has_mdev: false,
  total_vram_mb: 0,
  used_vram_mb: 0,
  used_vram_known: true,
  per_instance_vram_mb: 0,
  mdev_profile: "",
  profiles: [],
  selectable: true,
  blocked_reason: null,
  needs_move: false,
  target_node: null,
  node_free: 2,
  ...over,
});

/** 一筆 GPUProfileOption */
const profile = (over) => ({ mdev_type: "nvidia-1", name: "", vram_mb: 0, max_instances: 0, creatable: true, ...over });

const RTX = option({ mapping_id: "rtx4090", description: "RTX 4090 24GB", model: "RTX 4090 24GB", vram: "24 GB", capacity_count: 2, node_free: 1 });
const FULL = option({
  mapping_id: "a100",
  description: "A100 80GB",
  model: "A100 80GB",
  vram: "80 GB",
  capacity_count: 2,
  used_count: 2,
  available_count: 0,
  node_free: 0,
  selectable: false,
  blocked_reason: "顯卡「a100」目前沒有空位",
});
const H200 = option({
  mapping_id: "h200",
  description: "NVIDIA H200",
  model: "NVIDIA H200",
  vram: "",
  is_sriov: true,
  has_mdev: true,
  device_count: 16,
  capacity_count: 8,
  node_free: 4,
  /* 後端依 VRAM 排序，這裡刻意打亂：「最小的可建規格」要比 vram_mb，不是取第一個 */
  profiles: [
    profile({ mdev_type: "nvidia-8", name: "NVIDIA H200-8C", vram_mb: 8192, max_instances: 16, creatable: true }),
    profile({ mdev_type: "nvidia-4", name: "NVIDIA H200-4C", vram_mb: 4096, max_instances: 32, creatable: true }),
    profile({ mdev_type: "nvidia-141", name: "", vram_mb: 144384, max_instances: 1, creatable: false }),
  ],
});
const OPTIONS = [RTX, FULL, H200];

/** 父層照 onChange 更新 value（下一個任務的用法）；onChange 也記到 spy 上 */
function Harness({ initial, spy, ...props }) {
  const [value, setValue] = useState(initial);
  return (
    <GpuPicker
      idPrefix="p"
      options={OPTIONS}
      value={value}
      onChange={(next) => {
        spy(next);
        setValue(next);
      }}
      {...props}
    />
  );
}

async function render(element) {
  await act(async () => root.render(element));
}

const gpuSelect = () => host.querySelector("#p-gpu");
const profileSelect = () => host.querySelector("#p-profile");
const optionOf = (select, value) => [...select.options].find((o) => o.value === value);
const optionTexts = (select) => [...select.options].map((o) => o.textContent);

async function pick(select, value) {
  await act(async () => {
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
}

test("沒有空位的顯卡不能選並說明原因", async () => {
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={null} onChange={vi.fn()} />);

  const full = optionOf(gpuSelect(), "a100");
  expect(full.disabled).toBe(true);
  expect(full.textContent).toContain("[0/2 可用]");
  /* 可選的卡照常可選，數字是這台機器能用的節點上的空位（node_free），不是全叢集的 available_count */
  const rtx = optionOf(gpuSelect(), "rtx4090");
  expect(rtx.disabled).toBe(false);
  expect(rtx.textContent).toBe("RTX 4090 24GB（24 GB）[1/2 可用]");
});

test("所有不可選的卡都顯示阻擋原因，不只停在 tooltip", async () => {
  const withoutReason = option({ mapping_id: "blocked", selectable: false, blocked_reason: null });
  await render(
    <GpuPicker
      idPrefix="p"
      options={[FULL, withoutReason]}
      value={null}
      onChange={vi.fn()}
    />,
  );

  expect(host.textContent).toContain("顯卡「a100」目前沒有空位");
  expect(host.textContent).toContain("無法選擇");
});

test("選項的 VRAM 是空的時不印空括號", async () => {
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={null} onChange={vi.fn()} />);

  const h200 = optionOf(gpuSelect(), "h200");
  expect(h200.textContent).toBe("NVIDIA H200 [4/8 可用]");
  expect(h200.textContent).not.toContain("（）");
});

test("目前選到的卡不能選時，下拉下方顯示後端給的原因", async () => {
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={{ mapping_id: "a100", mdev_profile: null }} onChange={vi.fn()} />);

  expect(gpuSelect().value).toBe("a100");
  const reason = document.getElementById(gpuSelect().getAttribute("aria-describedby"));
  expect(reason.textContent).toBe("顯卡「a100」目前沒有空位");

  /* 選到可用的卡就沒有原因 */
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={{ mapping_id: "rtx4090", mdev_profile: null }} onChange={vi.fn()} />);
  expect(gpuSelect().hasAttribute("aria-describedby")).toBe(false);
  expect(host.textContent).not.toContain("目前沒有空位");
});

test("allowNone 才出現「不使用顯卡」", async () => {
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={null} onChange={vi.fn()} />);
  expect(optionTexts(gpuSelect())).not.toContain("不使用顯卡");

  const spy = vi.fn();
  await render(<Harness initial={{ mapping_id: "rtx4090", mdev_profile: null }} spy={spy} allowNone />);
  expect(optionTexts(gpuSelect())).toContain("不使用顯卡");

  const none = [...gpuSelect().options].find((o) => o.textContent === "不使用顯卡");
  await pick(gpuSelect(), none.value);
  expect(spy.mock.calls).toEqual([[{ mapping_id: "", mdev_profile: null }]]);
  /* 父層把 value 設成「不使用顯卡」之後，下拉停在這一項 */
  expect(gpuSelect().selectedOptions[0].textContent).toBe("不使用顯卡");
});

test("還沒選（value 是 null）時下拉停在提示項，不會自己呼叫 onChange", async () => {
  const onChange = vi.fn();
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={null} onChange={onChange} allowNone />);

  expect(gpuSelect().selectedOptions[0].textContent).toBe("請選擇顯卡");
  expect(gpuSelect().selectedOptions[0].disabled).toBe(true);
  expect(profileSelect()).toBeNull();
  expect(onChange).not.toHaveBeenCalled();
});

test("選了裸直通卡送出 mdev_profile: null", async () => {
  const spy = vi.fn();
  await render(<Harness initial={null} spy={spy} />);

  await pick(gpuSelect(), "rtx4090");
  expect(spy.mock.calls).toEqual([[{ mapping_id: "rtx4090", mdev_profile: null }]]);
});

test("選了 vGPU 卡自動寫回最小可建規格", async () => {
  const spy = vi.fn();
  await render(<Harness initial={null} spy={spy} />);

  await pick(gpuSelect(), "h200");
  /* 換卡時先送 mdev_profile: null，再由 effect 補上 vram_mb 最小、可建的規格 */
  expect(spy.mock.calls).toEqual([
    [{ mapping_id: "h200", mdev_profile: null }],
    [{ mapping_id: "h200", mdev_profile: "nvidia-4" }],
  ]);
  expect(profileSelect().value).toBe("nvidia-4");
});

test("自動寫回規格只觸發一次：父層照 onChange 更新 value 之後不再呼叫", async () => {
  const spy = vi.fn();
  await render(<Harness initial={{ mapping_id: "h200", mdev_profile: null }} spy={spy} />);

  expect(spy).toHaveBeenCalledTimes(1);
  expect(spy).toHaveBeenCalledWith({ mapping_id: "h200", mdev_profile: "nvidia-4" });

  /* 父層再重新渲染（例如選項清單重新整理成新的陣列）也不會再寫 */
  await render(<Harness initial={{ mapping_id: "h200", mdev_profile: null }} spy={spy} options={[RTX, FULL, { ...H200 }]} />);
  expect(spy).toHaveBeenCalledTimes(1);
});

test("父層不照 onChange 更新 value 時也不會反覆呼叫", async () => {
  const onChange = vi.fn();
  const value = { mapping_id: "h200", mdev_profile: null };
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={value} onChange={onChange} />);
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={value} onChange={() => onChange("new handler")} />);

  expect(onChange.mock.calls).toEqual([[{ mapping_id: "h200", mdev_profile: "nvidia-4" }]]);
});

test("VRAM 讀不到（vram_mb 是 0）的規格不當成最小的那一個", async () => {
  const spy = vi.fn();
  const unknownVram = {
    ...H200,
    profiles: [profile({ mdev_type: "nvidia-0", name: "unknown", vram_mb: 0, creatable: true }), ...H200.profiles],
  };
  await render(<Harness initial={null} spy={spy} options={[unknownVram]} />);

  await pick(gpuSelect(), "h200");
  /* 同申請表單（RequestFormPage）與後端 provisioning_service：只挑 vram_mb > 0 的 */
  expect(spy.mock.calls.at(-1)).toEqual([{ mapping_id: "h200", mdev_profile: "nvidia-4" }]);
});

test("從一張 vGPU 卡換到另一張 vGPU 卡時再補一次那張卡的規格", async () => {
  const spy = vi.fn();
  const l40 = option({
    mapping_id: "l40",
    description: "NVIDIA L40",
    model: "NVIDIA L40",
    has_mdev: true,
    node_free: 2,
    profiles: [
      profile({ mdev_type: "nvidia-48", name: "L40-48Q", vram_mb: 49152, creatable: true }),
      profile({ mdev_type: "nvidia-12", name: "L40-12Q", vram_mb: 12288, creatable: true }),
    ],
  });
  await render(<Harness initial={null} spy={spy} options={[H200, l40]} />);

  await pick(gpuSelect(), "h200");
  expect(profileSelect().value).toBe("nvidia-4");
  spy.mockClear();

  await pick(gpuSelect(), "l40");
  /* 換卡時先清掉舊卡的規格，再補上新卡最小的可建規格 */
  expect(spy.mock.calls).toEqual([
    [{ mapping_id: "l40", mdev_profile: null }],
    [{ mapping_id: "l40", mdev_profile: "nvidia-12" }],
  ]);
  expect(profileSelect().value).toBe("nvidia-12");
});

test("沒有任何可建規格時不自動寫回", async () => {
  const onChange = vi.fn();
  const full = { ...H200, profiles: H200.profiles.map((p) => ({ ...p, creatable: false })) };
  await render(<GpuPicker idPrefix="p" options={[full]} value={{ mapping_id: "h200", mdev_profile: null }} onChange={onChange} />);

  expect(onChange).not.toHaveBeenCalled();
  expect(profileSelect().selectedOptions[0].textContent).toBe("無可建立的規格（記憶體不足）");
});

test("卡本身不能選時規格不標「記憶體不足」，原因看下方的 blocked_reason", async () => {
  const onChange = vi.fn();
  const blocked = {
    ...H200,
    selectable: false,
    node_free: 0,
    blocked_reason: "這張顯卡在節點 pve-b，但這台機器不能搬過去：有未結案的挖礦事件",
    profiles: H200.profiles.map((p) => ({ ...p, creatable: false })),
  };
  await render(<GpuPicker idPrefix="p" options={[blocked]} value={{ mapping_id: "h200", mdev_profile: null }} onChange={onChange} />);

  expect(onChange).not.toHaveBeenCalled();
  expect(host.textContent).toContain("這張顯卡在節點 pve-b，但這台機器不能搬過去：有未結案的挖礦事件");
  expect(optionTexts(profileSelect()).join("|")).not.toContain("記憶體不足");
  expect([...profileSelect().options].every((o) => o.disabled)).toBe(true);
  expect(profileSelect().selectedOptions[0].textContent).toBe("請選擇 vGPU 規格");
});

test("不可建的規格不能選", async () => {
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={{ mapping_id: "h200", mdev_profile: "nvidia-4" }} onChange={vi.fn()} />);

  const big = optionOf(profileSelect(), "nvidia-141");
  expect(big.disabled).toBe(true);
  /* 沒有名稱的規格顯示 mdev_type；建不出來只標中性的「無法選擇」，不要斷言成記憶體不足 */
  expect(big.textContent).toBe("nvidia-141 — 141 GB（無法選擇）");
  expect(optionOf(profileSelect(), "nvidia-4").disabled).toBe(false);
  expect(optionOf(profileSelect(), "nvidia-4").textContent).toBe("NVIDIA H200-4C — 4 GB");
});

test("目前用的規格建不出來時不標「記憶體不足」（creatable=false 也可能是和目前相同）", async () => {
  /* 後端把目前掛著的規格標 creatable=false（no_change），同一張卡的其他規格照常可建 */
  const current = {
    ...H200,
    profiles: H200.profiles.map((p) => (p.mdev_type === "nvidia-4" ? { ...p, creatable: false } : p)),
  };
  await render(<GpuPicker idPrefix="p" options={[current]} value={{ mapping_id: "h200", mdev_profile: "nvidia-4" }} onChange={vi.fn()} />);

  const currentProfile = optionOf(profileSelect(), "nvidia-4");
  expect(currentProfile.disabled).toBe(true);
  expect(currentProfile.textContent).toBe("NVIDIA H200-4C — 4 GB（無法選擇）");
  expect(currentProfile.textContent).not.toContain("記憶體不足");
  expect(optionOf(profileSelect(), "nvidia-8").disabled).toBe(false);
});

test("目前掛著的規格標成目前使用中，不標無法選擇或記憶體不足", async () => {
  const current = {
    ...H200,
    profiles: H200.profiles.map((p) => (p.mdev_type === "nvidia-4" ? { ...p, creatable: false, blocked_reason: "顯卡沒有變更" } : p)),
  };
  await render(
    <GpuPicker
      idPrefix="p"
      options={[current]}
      value={{ mapping_id: "h200", mdev_profile: "nvidia-8" }}
      current={{ mapping_id: "h200", mdev_profile: "nvidia-4" }}
      onChange={vi.fn()}
    />,
  );

  const currentProfile = optionOf(profileSelect(), "nvidia-4");
  expect(currentProfile.disabled).toBe(true);
  expect(currentProfile.textContent).toBe("NVIDIA H200-4C — 4 GB（目前使用中）");
  expect(currentProfile.textContent).not.toContain("無法選擇");
  expect(currentProfile.textContent).not.toContain("記憶體不足");
  /* 後端給的逐規格原因放在 title，不塞進選項文字 */
  expect(currentProfile.title).toBe("顯卡沒有變更");
  expect(optionOf(profileSelect(), "nvidia-8").disabled).toBe(false);
});

test("全部不可選時列出的原因用各語系的標點（英文半形冒號）", async () => {
  const previous = i18n.language;
  await act(async () => {
    await i18n.changeLanguage("en");
  });
  try {
    await render(<GpuPicker idPrefix="p" options={[FULL]} value={null} onChange={vi.fn()} />);
    expect(host.textContent).toContain("A100 80GB (80 GB) [0/2 available]: 顯卡「a100」目前沒有空位");
    expect(host.textContent).not.toContain("：");
  } finally {
    await act(async () => {
      await i18n.changeLanguage(previous);
    });
  }
});

test("換規格送出同一張卡＋新的 mdev_type", async () => {
  const spy = vi.fn();
  await render(<Harness initial={{ mapping_id: "h200", mdev_profile: "nvidia-4" }} spy={spy} />);

  await pick(profileSelect(), "nvidia-8");
  expect(spy.mock.calls).toEqual([[{ mapping_id: "h200", mdev_profile: "nvidia-8" }]]);
});

test("裸直通卡不顯示規格下拉", async () => {
  const onChange = vi.fn();
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={{ mapping_id: "rtx4090", mdev_profile: null }} onChange={onChange} />);

  expect(host.querySelectorAll("select")).toHaveLength(1);
  expect(profileSelect()).toBeNull();
  expect(onChange).not.toHaveBeenCalled();
});

test("has_mdev 但沒有 profile catalog 時不能當成裸直通卡", async () => {
  const onChange = vi.fn();
  const empty = option({ mapping_id: "empty-mdev", has_mdev: true, profiles: [] });
  await render(
    <GpuPicker
      idPrefix="p"
      options={[empty]}
      value={{ mapping_id: "empty-mdev", mdev_profile: null }}
      onChange={onChange}
    />,
  );

  expect(optionOf(gpuSelect(), "empty-mdev").disabled).toBe(true);
  expect(profileSelect()).toBeNull();
  expect(onChange).not.toHaveBeenCalled();
});

test("unknown status 與非空 profile catalog 仍不可用", async () => {
  const onChange = vi.fn();
  const unknown = { ...H200, has_mdev: false, mdev_status: "unknown" };
  await render(
    <GpuPicker
      idPrefix="p"
      options={[unknown]}
      value={{ mapping_id: "h200", mdev_profile: "nvidia-4" }}
      onChange={onChange}
    />,
  );

  expect(optionOf(gpuSelect(), "h200").disabled).toBe(true);
  expect(onChange).not.toHaveBeenCalled();
});

test("unknown GPU with creatable profiles does not auto-fill a profile", async () => {
  const spy = vi.fn();
  const unknown = { ...H200, has_mdev: false, mdev_status: "unknown" };
  await render(
    <Harness
      initial={{ mapping_id: "h200", mdev_profile: null }}
      spy={spy}
      options={[unknown]}
    />,
  );

  expect(spy).not.toHaveBeenCalled();
});

test("value 指到的卡不在選項裡：顯示成還沒選，不拋錯也不自己清掉", async () => {
  const onChange = vi.fn();
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={{ mapping_id: "gone", mdev_profile: "nvidia-4" }} onChange={onChange} allowNone />);

  expect(gpuSelect().selectedOptions[0].textContent).toBe("請選擇顯卡");
  expect(profileSelect()).toBeNull();
  expect(onChange).not.toHaveBeenCalled();
});

test("無障礙：顯卡下拉的 id 由 idPrefix 產生、給父層的 label 接；規格下拉自帶標籤", async () => {
  await render(
    <>
      <label htmlFor="p-gpu">選擇顯卡</label>
      <GpuPicker idPrefix="p" options={OPTIONS} value={{ mapping_id: "h200", mdev_profile: "nvidia-4" }} onChange={vi.fn()} />
    </>,
  );

  expect(gpuSelect().labels[0].textContent).toBe("選擇顯卡");
  expect(profileSelect().labels[0].textContent).toBe("vGPU 規格");
});

test("disabled 時兩個下拉都停用", async () => {
  await render(<GpuPicker idPrefix="p" options={OPTIONS} value={{ mapping_id: "h200", mdev_profile: "nvidia-4" }} onChange={vi.fn()} disabled />);

  expect(gpuSelect().disabled).toBe(true);
  expect(profileSelect().disabled).toBe(true);
});
