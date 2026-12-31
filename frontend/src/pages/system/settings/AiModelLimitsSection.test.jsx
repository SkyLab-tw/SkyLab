// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import AiModelLimitsSection, { buildModelLimitsBody } from "./AiModelLimitsSection";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { quotaKeys } from "../../../queries/quotas";

const mocks = vi.hoisted(() => ({
  getAiModelLimits: vi.fn(),
  updateAiModelLimits: vi.fn(),
  /* t 要是穩定的參照；帶 model 參數時接在 key 後面，方便用 aria-label 找輸入框 */
  t: (key, opts) => (opts?.model ? `${key}:${opts.model}` : key),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/quotas", () => ({
  QuotasService: {
    getAiModelLimits: mocks.getAiModelLimits,
    updateAiModelLimits: mocks.updateAiModelLimits,
  },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const ROWS = [
  { model: "fable-a", capacity_rpm: 120, user_rpm: 6, online: true },
  { model: "fable-b", capacity_rpm: 60, user_rpm: null, online: true },
  { model: "retired-x", capacity_rpm: null, user_rpm: 0, online: false },
  { model: "free-embed", capacity_rpm: null, user_rpm: null, online: true },
];

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.getAiModelLimits.mockImplementation(async () => ROWS.map((row) => ({ ...row })));
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
  });
}

async function typeInto(input, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function render(props = {}) {
  await act(async () => root.render(withQueryClient(<AiModelLimitsSection {...props} />)));
  await flush();
}

const row = (model) => host.querySelector(`tr[data-model="${model}"]`);
const limitInput = (model) => host.querySelector(`input[aria-label="QuotasTab.aiUserRpmAria:${model}"]`);
const button = (label) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(label));

test("列出模型與容量（唯讀），每人上限可編輯", async () => {
  await render();

  expect([...host.querySelectorAll("tbody tr")].map((tr) => tr.dataset.model)).toEqual([
    "fable-a",
    "fable-b",
    "retired-x",
    "free-embed",
  ]);
  const cells = (model) => [...row(model).querySelectorAll("td")];
  expect(cells("fable-a")[1].textContent).toBe("120");
  expect(cells("retired-x")[1].textContent).toBe("—");
  /* 上線但容量為 null：litellm.rpm: false 的不限速模型 */
  expect(cells("free-embed")[1].textContent).toBe("QuotasTab.aiCapacityUnlimited");
  /* 容量欄沒有輸入框，只有每人上限欄有（數字欄＋「下線」勾選） */
  expect(cells("fable-a")[1].querySelector("input")).toBeNull();
  expect(row("fable-a").querySelectorAll('input[type="number"]')).toHaveLength(1);
  expect(cells("fable-a")[2].querySelector('input[type="checkbox"]')).not.toBeNull();
  expect(limitInput("fable-a").value).toBe("6");
  expect(limitInput("fable-b").value).toBe("");
});

const offlineBox = (model) => host.querySelector(`input[aria-label="QuotasTab.aiModelOfflineAria:${model}"]`);
/* 狀態欄是第 4 欄（寬度夠時每欄都在；happy-dom 沒有版面，useTableFit 不收欄） */
const statusBadge = (model) => row(model).cells[3].firstElementChild;

async function click(el) {
  await act(async () => el.click());
}

test("只有上線狀態或容量變了、上限沒變時，表格照最新查詢結果更新，不停留在舊狀態", async () => {
  const client = createTestQueryClient();
  await act(async () => root.render(withQueryClient(<AiModelLimitsSection />, client)));
  await flush();
  expect(statusBadge("fable-a").textContent).toBe("QuotasTab.aiModelOnline");
  expect(row("fable-a").cells[1].textContent).toBe("120");

  /* 重抓回來：fable-a 下線、容量改為 240，但每人上限沒變 */
  await act(async () => {
    client.setQueryData(quotaKeys.aiModelLimits, ROWS.map((r) =>
      r.model === "fable-a" ? { ...r, online: false, capacity_rpm: 240 } : { ...r }));
  });
  await flush();

  expect(statusBadge("fable-a").textContent).toBe("QuotasTab.aiModelNotServed");
  expect(row("fable-a").cells[1].textContent).toBe("240");
  expect(limitInput("fable-a").value).toBe("6");
});

test("狀態一列一個 StatusBadge：上線中、已下線、尚未上線", async () => {
  await render();

  expect(statusBadge("fable-a").textContent).toBe("QuotasTab.aiModelOnline");
  expect(statusBadge("fable-a").className).toContain("success");
  /* 下線優先：模型服務也沒提供時只顯示已下線，不並列兩個互相矛盾的標記 */
  expect(statusBadge("retired-x").textContent).toBe("QuotasTab.aiModelOffline");
  expect(statusBadge("retired-x").className).toContain("danger");
  expect(row("retired-x").cells[3].childElementCount).toBe(1);

  /* 加進來、模型服務還沒提供的模型 */
  await typeInto(host.querySelector("#ai-model-new"), "fable-new");
  await click(button("QuotasTab.aiModelAdd"));
  expect(statusBadge("fable-new").textContent).toBe("QuotasTab.aiModelNotServed");
  expect(statusBadge("fable-new").className).toContain("muted");
  /* 說明不放滑過才出現的 title */
  expect(statusBadge("fable-new").hasAttribute("title")).toBe(false);
  expect(host.textContent).toContain("QuotasTab.aiModelLimitsHint");
});

test("下線用勾選框：上限 0 的模型載入時已勾、數字欄停用；勾了立刻顯示已下線，取消勾選數字還原", async () => {
  const onDirtyChange = vi.fn();
  await render({ onDirtyChange });

  expect(offlineBox("retired-x").checked).toBe(true);
  expect(limitInput("retired-x").disabled).toBe(true);
  expect(limitInput("retired-x").value).toBe("");
  expect(offlineBox("fable-a").checked).toBe(false);

  await click(offlineBox("fable-a"));
  expect(statusBadge("fable-a").textContent).toBe("QuotasTab.aiModelOffline");
  expect(limitInput("fable-a").disabled).toBe(true);
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);

  await click(offlineBox("fable-a"));
  expect(limitInput("fable-a").value).toBe("6");
  expect(statusBadge("fable-a").textContent).toBe("QuotasTab.aiModelOnline");
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);
});

test("上限填 0 或負數不能存，列上說明改勾「下線」；勾了就能存、送 0", async () => {
  mocks.updateAiModelLimits.mockImplementation(async () => ROWS.map((r) => ({ ...r })));
  await render();

  await typeInto(limitInput("fable-a"), "0");
  expect(button("QuotasTab.save").disabled).toBe(true);
  const hint = host.querySelector(`#${limitInput("fable-a").getAttribute("aria-describedby")}`);
  expect(hint.textContent).toBe("QuotasTab.aiModelLimitMin");
  expect(row("fable-a").cells[0].contains(hint)).toBe(true);
  /* 0 不再代表下線：狀態照舊 */
  expect(statusBadge("fable-a").textContent).toBe("QuotasTab.aiModelOnline");

  await typeInto(limitInput("fable-a"), "-3");
  expect(button("QuotasTab.save").disabled).toBe(true);

  await click(offlineBox("fable-a"));
  expect(row("fable-a").textContent).not.toContain("QuotasTab.aiModelLimitMin");
  expect(button("QuotasTab.save").disabled).toBe(false);
  await click(button("QuotasTab.save"));
  await flush();
  expect(mocks.updateAiModelLimits).toHaveBeenCalledWith([
    { model: "fable-a", user_rpm: 0 },
    { model: "fable-b", user_rpm: null },
    { model: "retired-x", user_rpm: 0 },
    { model: "free-embed", user_rpm: null },
  ]);
});

test("取消已下線模型的勾選＝改回不限（送 null）", async () => {
  mocks.updateAiModelLimits.mockImplementation(async () => ROWS.map((r) => ({ ...r })));
  await render();

  await click(offlineBox("retired-x"));
  expect(limitInput("retired-x").disabled).toBe(false);
  expect(limitInput("retired-x").placeholder).toBe("QuotasTab.aiUserRpmUnlimited");
  /* 模型服務沒提供，取消下線後是「尚未上線」 */
  expect(statusBadge("retired-x").textContent).toBe("QuotasTab.aiModelNotServed");

  await click(button("QuotasTab.save"));
  await flush();
  expect(mocks.updateAiModelLimits).toHaveBeenCalledWith([
    { model: "fable-a", user_rpm: 6 },
    { model: "fable-b", user_rpm: null },
    { model: "retired-x", user_rpm: null },
    { model: "free-embed", user_rpm: null },
  ]);
});

test("容量欄的說明寫在欄名下，不靠滑過才出現的 title", async () => {
  await render();

  const th = [...host.querySelectorAll("thead th")].find((cell) =>
    cell.textContent.startsWith("QuotasTab.colAiCapacity"),
  );
  expect(th.textContent).toBe("QuotasTab.colAiCapacityQuotasTab.colAiCapacityHint");
  expect(th.querySelector("[title]")).toBeNull();
});

test("載入失敗：卡片內顯示錯誤與重試，不出說明、新增欄與儲存列；重試成功顯示表格", async () => {
  mocks.getAiModelLimits.mockRejectedValueOnce(new Error("boom"));
  await render();

  expect(host.querySelector("table")).toBeNull();
  expect(host.textContent).toContain("Error.title");
  expect(host.textContent).not.toContain("QuotasTab.aiModelLimitsHint");
  expect(host.querySelector("#ai-model-new")).toBeNull();
  expect(button("QuotasTab.save")).toBeUndefined();
  /* 卡片裡已經說了，不再另外跳提示 */
  expect(mocks.toast.error).not.toHaveBeenCalled();

  await click(button("Error.retry"));
  await flush();
  expect(mocks.getAiModelLimits).toHaveBeenCalledTimes(2);
  expect(row("fable-a")).not.toBeNull();
  expect(button("QuotasTab.save")).toBeDefined();
});

test("儲存送出整批 PUT：每一列都送、空白送 null，新加的模型預填 20 一起送", async () => {
  mocks.updateAiModelLimits.mockImplementation(async (body) =>
    ROWS.map((r) => ({ ...r, user_rpm: body.find((b) => b.model === r.model)?.user_rpm ?? null })),
  );
  await render();

  await typeInto(limitInput("fable-a"), "");
  await typeInto(limitInput("fable-b"), "12");
  await typeInto(host.querySelector("#ai-model-new"), "  fable-new  ");
  await act(async () => button("QuotasTab.aiModelAdd").click());
  expect(limitInput("fable-new").value).toBe("20");
  await typeInto(limitInput("fable-new"), "3");

  await act(async () => button("QuotasTab.save").click());
  await flush();

  expect(mocks.updateAiModelLimits).toHaveBeenCalledTimes(1);
  expect(mocks.updateAiModelLimits).toHaveBeenCalledWith([
    { model: "fable-a", user_rpm: null },
    { model: "fable-b", user_rpm: 12 },
    { model: "retired-x", user_rpm: 0 },
    { model: "free-embed", user_rpm: null },
    { model: "fable-new", user_rpm: 3 },
  ]);
  expect(mocks.toast.success).toHaveBeenCalledWith("QuotasTab.toastAiModelLimitsUpdated");
});

test("新增模型名稱重複（不分大小寫）或含空白時不能加", async () => {
  await render();

  await typeInto(host.querySelector("#ai-model-new"), "FABLE-A");
  expect(button("QuotasTab.aiModelAdd").disabled).toBe(true);
  await typeInto(host.querySelector("#ai-model-new"), "a b");
  expect(button("QuotasTab.aiModelAdd").disabled).toBe(true);
  await typeInto(host.querySelector("#ai-model-new"), "fable-c");
  expect(button("QuotasTab.aiModelAdd").disabled).toBe(false);
});

test("後端回 422 時顯示錯誤，輸入保留", async () => {
  mocks.updateAiModelLimits.mockRejectedValue(new Error("user_rpm must be <= 1000"));
  await render();

  await typeInto(limitInput("fable-a"), "5000");
  await act(async () => button("QuotasTab.save").click());
  await flush();

  expect(mocks.toast.error).toHaveBeenCalledWith("user_rpm must be <= 1000");
  expect(limitInput("fable-a").value).toBe("5000");
  expect(button("QuotasTab.save").disabled).toBe(false);
});

test("buildModelLimitsBody 把字串轉數字、空白送 null（不限），下線送 0（不管數字欄留著什麼）", () => {
  expect(
    buildModelLimitsBody([
      { model: "a", user_rpm: "7", offline: false },
      { model: "b", user_rpm: " ", offline: false },
      { model: "c", user_rpm: "", offline: true },
      { model: "d", user_rpm: "5", offline: true },
    ]),
  ).toEqual([
    { model: "a", user_rpm: 7 },
    { model: "b", user_rpm: null },
    { model: "c", user_rpm: 0 },
    { model: "d", user_rpm: 0 },
  ]);
});

test("「加入」跟新增模型的輸入框在同一列，不被拆到另一欄", async () => {
  await render();

  const input = host.querySelector("#ai-model-new");
  /* 鈕跟輸入框同一個父層（flex 列），不是格線的另一格 */
  expect(input.parentElement.contains(button("QuotasTab.aiModelAdd"))).toBe(true);
  expect(input.parentElement.className).toContain("inputWithAction");
});

test("新加的模型預填 20、游標直接到上限欄；清空跟其他列一樣是不限，照樣可以存", async () => {
  await render();

  await typeInto(host.querySelector("#ai-model-new"), "fable-new");
  await act(async () => button("QuotasTab.aiModelAdd").click());

  const input = limitInput("fable-new");
  expect(document.activeElement).toBe(input);
  expect(input.value).toBe("20");
  expect(button("QuotasTab.save").disabled).toBe(false);

  /* 空白送 null（不限），不會被略過 */
  await typeInto(input, "");
  expect(input.placeholder).toBe("QuotasTab.aiUserRpmUnlimited");
  expect(button("QuotasTab.save").disabled).toBe(false);
});

test("還沒存的新模型可以單獨移除，已存的模型沒有移除鈕", async () => {
  const onDirtyChange = vi.fn();
  await render({ onDirtyChange });
  const removeButton = (model) =>
    host.querySelector(`button[aria-label="QuotasTab.aiModelRemoveNewAria:${model}"]`);

  expect(removeButton("fable-a")).toBeNull();
  expect(removeButton("retired-x")).toBeNull();

  await typeInto(host.querySelector("#ai-model-new"), "fable-new");
  await act(async () => button("QuotasTab.aiModelAdd").click());
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);

  await act(async () => removeButton("fable-new").click());
  expect(row("fable-new")).toBeNull();
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  /* 移掉的列帶著焦點，交回新增欄 */
  expect(document.activeElement).toBe(host.querySelector("#ai-model-new"));
});

test("清空已存模型的上限照樣可以存（等於改回不限）", async () => {
  await render();

  await typeInto(limitInput("fable-a"), "");
  expect(button("QuotasTab.save").disabled).toBe(false);
  expect(limitInput("fable-a").placeholder).toBe("QuotasTab.aiUserRpmUnlimited");
});

describe("窄版收欄（樣式規範表格規則二、四）", () => {
  /* happy-dom 沒有版面：表格區（.tableScroll）的寬度由測試指定 */
  let tableWidth;
  const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  beforeEach(() => {
    tableWidth = 0;
    Object.defineProperty(HTMLElement.prototype, "clientWidth", {
      configurable: true,
      get() { return String(this.className).includes("tableScroll") ? tableWidth : 0; },
    });
  });
  afterEach(() => {
    if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
  });

  const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
  const colWidths = () => [...host.querySelectorAll("colgroup col")].map((col) => col.style.width);

  async function rerender(width) {
    await act(async () => root.unmount());
    root = createRoot(host);
    tableWidth = width;
    await render();
  }

  test("筆電寬度每欄都在；窄一點先收容量；開著 AI 助手時容量、狀態都收進模型名稱底下", async () => {
    tableWidth = 900;
    await render();
    expect(headers()).toEqual([
      "QuotasTab.colAiModel",
      "QuotasTab.colAiCapacityQuotasTab.colAiCapacityHint",
      "QuotasTab.colAiUserRpm",
      "QuotasTab.colAiStatus",
      "QuotasTab.colActions",
    ]);

    await rerender(640);
    expect(headers()).toEqual([
      "QuotasTab.colAiModel",
      "QuotasTab.colAiUserRpm",
      "QuotasTab.colAiStatus",
      "QuotasTab.colActions",
    ]);
    /* 收起的容量：光看數字看不出是什麼，帶欄名；沒有容量的模型不多寫一行 */
    expect(row("fable-a").cells[0].textContent).toBe("fable-aQuotasTab.colAiCapacity 120");
    expect(row("retired-x").cells[0].textContent).toBe("retired-x");
    /* 上線但容量為 null：不限速，收起時照樣帶出來 */
    expect(row("free-embed").cells[0].textContent).toBe(
      "free-embedQuotasTab.colAiCapacity QuotasTab.aiCapacityUnlimited",
    );

    await rerender(520);
    expect(headers()).toEqual(["QuotasTab.colAiModel", "QuotasTab.colAiUserRpm", "QuotasTab.colActions"]);
    expect(row("fable-a").cells[0].textContent).toBe(
      "fable-aQuotasTab.colAiCapacity 120QuotasTab.aiModelOnline",
    );
    expect(row("retired-x").cells[0].textContent).toBe("retired-xQuotasTab.aiModelOffline");
    expect(host.querySelector("table").dataset.layout).toBeUndefined();
  });

  test("手機寬度收到底仍放不下改成卡片：模型＋狀態一行、上限欄整行照樣可改，容量點卡片展開，移除鈕在操作格", async () => {
    tableWidth = 400;
    await render();
    expect(host.querySelector("table").dataset.layout).toBe("cards");
    /* 第一格：名稱＋狀態徽章，不寫容量 */
    expect(row("fable-a").cells[0].textContent).toBe("fable-aQuotasTab.aiModelOnline");
    expect(row("retired-x").cells[0].textContent).toBe("retired-xQuotasTab.aiModelOffline");
    /* 上限欄佔一整行、寫出欄名，數字照樣可以改 */
    const limitCell = limitInput("fable-a").closest("td");
    expect(limitCell.dataset.cardPart).toBe("row");
    expect(limitCell.textContent).toContain("QuotasTab.colAiUserRpm");
    await typeInto(limitInput("fable-a"), "9");
    expect(limitInput("fable-a").value).toBe("9");
    /* 已存的模型操作格是空的（卡片上不佔位） */
    expect(row("fable-a").querySelector('td[data-align="end"]').childElementCount).toBe(0);

    /* 容量在展開區，只寫欄名、不帶表頭的說明小字 */
    const toggle = row("fable-a").querySelector('[data-card-part="toggle"] button');
    await act(async () => toggle.click());
    const details = row("fable-a").querySelector('[data-card-part="details"]');
    expect(details.querySelector("dt").textContent).toBe("QuotasTab.colAiCapacity");
    expect(details.querySelector("dd").textContent).toBe("120");

    await typeInto(host.querySelector("#ai-model-new"), "fable-new");
    await act(async () => button("QuotasTab.aiModelAdd").click());
    expect(row("fable-new").cells[0].textContent).toContain("QuotasTab.aiModelNotServed");
    const remove = row("fable-new").querySelector(
      'td[data-align="end"] button[aria-label="QuotasTab.aiModelRemoveNewAria:fable-new"]',
    );
    await act(async () => remove.click());
    expect(row("fable-new")).toBeNull();
  });

  test("移除鈕在操作欄、不在狀態欄；已存的模型操作欄是空的", async () => {
    tableWidth = 900;
    await render();
    await typeInto(host.querySelector("#ai-model-new"), "fable-new");
    await act(async () => button("QuotasTab.aiModelAdd").click());

    const [, , , status, actions] = row("fable-new").cells;
    expect(status.querySelector("button")).toBeNull();
    expect(actions.querySelector('button[aria-label="QuotasTab.aiModelRemoveNewAria:fable-new"]')).not.toBeNull();
    expect(row("fable-a").cells[4].childElementCount).toBe(0);
  });

  test("加入、移除模型時欄寬固定，不跟著內容跳", async () => {
    tableWidth = 900;
    await render();
    expect(host.querySelector("table").className).toContain("fitTable");
    const before = colWidths();
    expect(before).toEqual(["170px", "150px", "220px", "150px", "72px"]);

    await typeInto(host.querySelector("#ai-model-new"), "a-very-long-model-name-that-would-push-columns");
    await act(async () => button("QuotasTab.aiModelAdd").click());
    expect(colWidths()).toEqual(before);
  });
});

test("有未儲存的修改時回報給頁面，還原、儲存或卸載後回到沒有修改", async () => {
  /* 跟後端一樣：存過設定的新模型（LiteLLM 還沒有）也會列在回傳裡 */
  mocks.updateAiModelLimits.mockImplementation(async (body) => [
    ...ROWS.map((r) => ({ ...r, user_rpm: body.find((b) => b.model === r.model)?.user_rpm ?? null })),
    ...body
      .filter((b) => !ROWS.some((r) => r.model === b.model))
      .map((b) => ({ model: b.model, capacity_rpm: null, user_rpm: b.user_rpm, online: false })),
  ]);
  const onDirtyChange = vi.fn();
  await render({ onDirtyChange });
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);

  await typeInto(limitInput("fable-b"), "12");
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  await act(async () => button("QuotasTab.restore").click());
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);

  /* 只加了新模型也算修改 */
  await typeInto(host.querySelector("#ai-model-new"), "fable-new");
  await act(async () => button("QuotasTab.aiModelAdd").click());
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  await typeInto(limitInput("fable-new"), "3");
  await act(async () => button("QuotasTab.save").click());
  await flush();
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);

  await typeInto(limitInput("fable-a"), "9");
  expect(onDirtyChange).toHaveBeenLastCalledWith(true);
  await act(async () => root.unmount());
  expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  root = createRoot(host);
});
