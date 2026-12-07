// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 「老師也要一套機器」：開班的老師也拿一套和學生相同的機器（建立班級時預設要）。
 * 勾選狀態就是後端那一列成員，改了立刻存；存回來的班級交給頁面套用。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeAll, expect, test, vi } from "vitest";

const toast = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn() }));
vi.mock("../../hooks/useToast", () => ({ useToast: () => toast }));

import InstructorMachineToggle from "./InstructorMachineToggle";
import { TeachingClassesService } from "../../services/teachingClasses";
import i18n from "../../i18n";

// en／ja 語系檔用到才載入；這裡要檢查三語都有 key，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* i18n.t 找不到 key 時回傳 key 本身，比對 t(key) 抓不到漏翻；先確認三個語系都有 */
const tt = (key) => {
  for (const lng of ["zh-TW", "en", "ja"]) {
    expect(i18n.getResource(lng, "teaching", key), `${lng} teaching.json 缺少 ${key}`).toBeTypeOf("string");
  }
  return i18n.t(key, { ns: "teaching" });
};

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
  vi.restoreAllMocks();
  Object.values(toast).forEach((fn) => fn.mockClear());
});

function mount(props) {
  const onChanged = vi.fn();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  const render = (next = {}) => act(() => {
    root.render(<InstructorMachineToggle classId="c1" onChanged={onChanged} {...props} {...next} />);
  });
  render();
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return { container, onChanged, render, checkbox: () => container.querySelector('input[type="checkbox"]') };
}

async function click(input) {
  await act(async () => {
    input.click();
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

test("寫出這個勾選是什麼：老師自己也拿一套和學生相同的機器", () => {
  const { container, checkbox } = mount({ enabled: true });

  expect(container.textContent).toContain(tt("InstructorMachineToggle.label"));
  expect(container.textContent).toContain(tt("InstructorMachineToggle.hint"));
  expect(checkbox().checked).toBe(true);
  // 文字包在 label 裡，點字也能勾
  expect(checkbox().closest("label").textContent).toContain(tt("InstructorMachineToggle.label"));
});

test("取消勾選：送出 enabled=false，存回來的班級交給頁面", async () => {
  const saved = { id: "c1", instructor_machine: null };
  const save = vi.spyOn(TeachingClassesService, "setInstructorMachine").mockResolvedValue(saved);
  const { onChanged, checkbox } = mount({ enabled: true });

  await click(checkbox());

  expect(save).toHaveBeenCalledWith("c1", false);
  expect(onChanged).toHaveBeenCalledWith(saved);
});

test("沒有的班級（修正前建的草稿）勾起來：送出 enabled=true", async () => {
  const saved = { id: "c1", instructor_machine: { user_id: "t1", machines: [] } };
  const save = vi.spyOn(TeachingClassesService, "setInstructorMachine").mockResolvedValue(saved);
  const { onChanged, checkbox } = mount({ enabled: false });

  expect(checkbox().checked).toBe(false);
  await click(checkbox());

  expect(save).toHaveBeenCalledWith("c1", true);
  expect(onChanged).toHaveBeenCalledWith(saved);
});

test("存檔失敗：說明原因，勾選停在伺服器上的狀態，可以再試", async () => {
  vi.spyOn(TeachingClassesService, "setInstructorMachine").mockRejectedValue(new Error("已送出建機後不可變更學生名單"));
  const { onChanged, checkbox } = mount({ enabled: true });

  await click(checkbox());

  expect(toast.error).toHaveBeenCalledWith("已送出建機後不可變更學生名單");
  expect(onChanged).not.toHaveBeenCalled();
  expect(checkbox().checked).toBe(true);
  expect(checkbox().disabled).toBe(false);
});

test("存檔失敗又沒有訊息時用預設的說法", async () => {
  vi.spyOn(TeachingClassesService, "setInstructorMachine").mockRejectedValue({});
  const { checkbox } = mount({ enabled: true });

  await click(checkbox());

  expect(toast.error).toHaveBeenCalledWith(tt("InstructorMachineToggle.saveFailed"));
});

test("存檔中先鎖住，連點不會送出兩次", async () => {
  let finish;
  const save = vi.spyOn(TeachingClassesService, "setInstructorMachine")
    .mockReturnValue(new Promise((resolve) => { finish = resolve; }));
  const { checkbox } = mount({ enabled: true });

  await click(checkbox());
  expect(checkbox().disabled).toBe(true);
  await click(checkbox());
  expect(save).toHaveBeenCalledTimes(1);

  await act(async () => { finish({ id: "c1" }); });
  expect(checkbox().disabled).toBe(false);
});

test("頁面正在忙（匯入名單等）時不能改", () => {
  const { checkbox } = mount({ enabled: true, disabled: true });

  expect(checkbox().disabled).toBe(true);
});
