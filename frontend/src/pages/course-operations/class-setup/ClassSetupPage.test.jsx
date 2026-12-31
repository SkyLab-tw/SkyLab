// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, test, vi } from "vitest";

const toast = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn() }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => async () => true }));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({
  useUnsavedChanges: () => ({ confirmLeave: async () => true }),
  useUnsavedChangesGuard: () => {},
}));

import ClassSetupPage from "./ClassSetupPage";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { teachingClassKeys } from "../../../queries/teachingClasses";
import { TeachingClassesService } from "../../../services/teachingClasses";
import { CourseEnvironmentsService } from "../../../services/courseEnvironments";
import { UserGroupsService } from "../../../services/userGroups";
import i18n from "../../../i18n";

// en／ja 語系檔改為用到才載入；這裡要檢查三語都有 key，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* 固定現在時間：夾具的結束日是 2027-01-10，實際日期過去後會被「已經結束」的檢查擋下。
   只假造 Date，setTimeout 等計時器仍用真的，不影響 flush 等待。 */
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(2026, 8, 7, 12, 0) });
});

afterEach(() => {
  vi.useRealTimers();
});

/* i18n.t 找不到 key 時會回傳 key 本身，單純比對 t(key) 抓不到漏翻；先確認三個語系都有這個 key */
const tt = (key, options) => {
  for (const lng of ["zh-TW", "en", "ja"]) {
    expect(i18n.getResource(lng, "teaching", key), `${lng} teaching.json 缺少 ${key}`).toBeTypeOf("string");
  }
  return i18n.t(key, { ns: "teaching", ...options });
};

afterEach(() => {
  vi.restoreAllMocks();
  Object.values(toast).forEach((fn) => fn.mockClear());
});

/* TanStack Query 的通知走 setTimeout(0)：先等一個 timer tick 再清 microtask */
async function flush() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  for (let i = 0; i < 5; i += 1) await Promise.resolve();
}

function baseClass(overrides = {}) {
  return {
    id: "c1",
    name: "網路實務",
    start_date: "2026-09-07",
    end_date: "2027-01-10",
    weekday: 0,
    start_time: "13:10:00",
    end_time: "16:00:00",
    students: [],
    machine_nodes: [],
    weeks: [],
    ...overrides,
  };
}

let currentSearch = "";
function LocationProbe() {
  currentSearch = useLocation().search;
  return null;
}

async function mount(url) {
  window.scrollTo = vi.fn();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={[url]}>
        <ClassSetupPage />
        <LocationProbe />
      </MemoryRouter>,
    ));
  });
  /* 畫面在上一個 act 結束時才掛上、開始抓資料；資料回來要另一個 act 等 TanStack Query 的通知 */
  await act(async () => {
    await flush();
    await flush();
  });
  return {
    container,
    cleanup: () => {
      act(() => root.unmount());
      container.remove();
    },
  };
}

function typeInto(textarea, value) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
  act(() => {
    setter.call(textarea, value);
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

describe("ClassSetupPage 學生名單", () => {
  async function submitEmails(container, value) {
    typeInto(container.querySelector("textarea"), value);
    const nextButton = [...container.querySelectorAll("button")]
      .find((button) => button.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
    await act(async () => {
      nextButton.click();
      await flush();
      await flush();
    });
  }

  /* 後端的 invalid_role：管理員帳號，或開這個班的老師本人（其他老師可以加入） */
  test("一位都沒加進來（全是不能加入的帳號）時停在第二步並說明原因", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    const addStudents = vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
      added: 0,
      not_found: [],
      invalid_role: ["admin@example.edu"],
      class: baseClass(),
    });

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=2");
    await submitEmails(container, "admin@example.edu");

    expect(addStudents).toHaveBeenCalledWith("c1", ["admin@example.edu"]);
    expect(currentSearch).toContain("step=2");
    expect(toast.warning).toHaveBeenCalledWith(expect.stringContaining(tt("ClassSetupPage.invalidRoleList", { list: "admin@example.edu" })));
    expect(container.querySelector("textarea").getAttribute("aria-invalid")).toBe("true");
    expect(container.querySelector("textarea").value).toBe("admin@example.edu");
    cleanup();
  });

  test("有帳號加不進去時也停在第二步：加成功的收進名單，輸入框只留加不進去的帳號", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
      added: 1,
      not_found: [],
      invalid_role: ["admin@example.edu"],
      class: baseClass({ students: [{ id: "s1", email: "s1@example.edu" }] }),
    });

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=2");
    await submitEmails(container, "s1@example.edu admin@example.edu");

    expect(currentSearch).toContain("step=2");
    expect(container.querySelector("textarea").value).toBe("admin@example.edu");
    expect(toast.warning).toHaveBeenCalledWith(expect.stringContaining(tt("ClassSetupPage.invalidRoleList", { list: "admin@example.edu" })));
    cleanup();
  });

  test("全部加入成功時照常前往下一步", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
      added: 1,
      not_found: [],
      invalid_role: [],
      class: baseClass({ students: [{ id: "s1", email: "s1@example.edu" }] }),
    });

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=2");
    await submitEmails(container, "s1@example.edu");

    expect(currentSearch).toContain("step=3");
    expect(toast.warning).not.toHaveBeenCalled();
    cleanup();
  });
});

/* 老師自己也拿一套和學生相同的機器：建立班級時後端預設就加上，精靈第二步可以取消 */
describe("ClassSetupPage 老師自己的機器", () => {
  const INSTRUCTOR = { id: "e-teacher", user_id: "t1", status: "instructor", machines: [] };
  const READY = {
    students: [{ id: "s1", email: "s1@example.edu" }, { id: "s2", email: "s2@example.edu" }],
    machine_nodes: [{ id: "n1", name: "Web" }, { id: "n2", name: "DB" }],
    course_environment: { id: "env-1", name: "Web" },
    course_version_id: "v1",
  };
  const toggle = (container) => container.querySelector('[data-guide="class-instructor-machine"] input[type="checkbox"]');
  const estimate = (container) => container.querySelector('[data-guide="class-setup-draft"] dd').textContent;

  test("第二步有「老師也要一套機器」，新班級預設勾著；取消後立刻存檔，不必按儲存並下一步", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({ instructor_machine: INSTRUCTOR }));
    const save = vi.spyOn(TeachingClassesService, "setInstructorMachine").mockResolvedValue(baseClass({ instructor_machine: null }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=2");
    expect(container.textContent).toContain(tt("InstructorMachineToggle.label"));
    expect(toggle(container).checked).toBe(true);

    await act(async () => {
      toggle(container).click();
      await flush();
    });

    expect(save).toHaveBeenCalledWith("c1", false);
    expect(toggle(container).checked).toBe(false);
    expect(currentSearch).toContain("step=2");
    cleanup();
  });

  test("其他步驟不放這個勾選", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({ ...READY, instructor_machine: INSTRUCTOR }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=3");

    expect(toggle(container)).toBeNull();
    cleanup();
  });

  test("預估機器把老師那一套算進去（跟容量預檢要建的台數一致）", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({ ...READY, instructor_machine: INSTRUCTOR }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=3");

    // 2 位學生＋老師，每人 2 台
    expect(estimate(container)).toBe(tt("ClassSetupPage.draftEstimateValue", { count: 6 }));
    cleanup();
  });

  test("老師不要機器時預估只算學生的", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({ ...READY, instructor_machine: null }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=3");

    expect(estimate(container)).toBe(tt("ClassSetupPage.draftEstimateValue", { count: 4 }));
    cleanup();
  });

  test("還沒有學生時不拿老師那一套當預估（一位學生都沒有就不會建機）", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({ instructor_machine: INSTRUCTOR }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=2");

    expect(estimate(container)).toBe("—");
    cleanup();
  });
});

describe("ClassSetupPage 確認建立", () => {
  /* 必要步驟沒完成時，網址直接指到第五步也會被拉回能到的最後一步，不會卡在容量預檢 */
  test("班級沒有學生時拉回第二步，不做容量預檢", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({ machine_nodes: [{ id: "n1", name: "Web" }] }));
    const capacityPreview = vi.spyOn(TeachingClassesService, "capacityPreview").mockResolvedValue({ ready: true });

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=5");

    expect(capacityPreview).not.toHaveBeenCalled();
    expect(container.textContent).not.toContain(tt("ClassSetupPage.capacityChecking"));
    expect(container.textContent).toContain(tt("ClassSetupPage.step2Title"));
    expect(container.textContent).toContain(tt("ClassSetupPage.needAtLeastOneStudent"));
    cleanup();
  });

  test("班級尚未選環境時拉回第三步，不做容量預檢", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({ students: [{ id: "s1", email: "s1@example.edu" }] }));
    const capacityPreview = vi.spyOn(TeachingClassesService, "capacityPreview").mockResolvedValue({ ready: true });

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=5");

    expect(capacityPreview).not.toHaveBeenCalled();
    expect(container.textContent).not.toContain(tt("ClassSetupPage.capacityChecking"));
    expect(container.textContent).toContain(tt("ClassSetupPage.step3Title"));
    cleanup();
  });
});

describe("ClassSetupPage 建好課程環境回到第三步", () => {
  test("班級比環境清單晚載入時，剛建立的環境仍保持選取，不被班級已存的選擇蓋掉", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([
      { id: "env-1", versionId: "v1", name: "舊環境", version: 1, nodes: [] },
      { id: "env-9", versionId: "v9", name: "新環境", version: 1, nodes: [] },
    ]);
    let resolveClass;
    vi.spyOn(TeachingClassesService, "get").mockImplementation(() => new Promise((resolve) => { resolveClass = resolve; }));

    const { container, cleanup } = await mount({ pathname: "/class-setup", search: "?classId=c1&step=3", state: { createdTemplateId: "env-9" } });
    await act(async () => {
      resolveClass(baseClass({ students: [{ id: "s1", email: "s1@example.edu" }] }));
      await flush();
      await flush();
    });

    const choice = (name) => [...container.querySelectorAll("button[aria-pressed]")].find((button) => button.textContent.includes(name));
    expect(choice("新環境").getAttribute("aria-pressed")).toBe("true");
    expect(choice("舊環境").getAttribute("aria-pressed")).toBe("false");
    expect(toast.success).toHaveBeenCalledWith(tt("ClassSetupPage.templatePublishedMsg"));
    cleanup();
  });
});

describe("ClassSetupPage 第一步建立班級後按上一頁", () => {
  test("回到的是同一個班級的第一步，再按儲存是更新而不是多建一個班級", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    const create = vi.spyOn(TeachingClassesService, "create").mockResolvedValue(baseClass());
    const update = vi.spyOn(TeachingClassesService, "update").mockResolvedValue(baseClass({ name: "網路實務 B" }));
    let navigate;
    function NavigateProbe() {
      navigate = useNavigate();
      return null;
    }
    window.scrollTo = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(withQueryClient(
        <MemoryRouter initialEntries={["/class-management", "/class-setup"]} initialIndex={1}>
          <ClassSetupPage />
          <LocationProbe />
          <NavigateProbe />
        </MemoryRouter>,
      ));
      await flush();
    });
    const saveAndNext = async () => {
      const button = [...container.querySelectorAll("button")]
        .find((candidate) => candidate.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
      await act(async () => {
        button.click();
        await flush();
        await flush();
      });
    };
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
    act(() => {
      const name = container.querySelector("input");
      setter.call(name, "網路實務");
      name.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await saveAndNext();
    expect(create).toHaveBeenCalledTimes(1);
    expect(currentSearch).toBe("?classId=c1&step=2");

    await act(async () => {
      navigate(-1);
      await flush();
    });
    expect(currentSearch).toBe("?classId=c1&step=1");

    await saveAndNext();
    expect(create).toHaveBeenCalledTimes(1);
    expect(update).toHaveBeenCalledWith("c1", expect.objectContaining({ name: "網路實務" }));
    act(() => root.unmount());
    container.remove();
  });
});

describe("ClassSetupPage 剛建立的環境只套用一次", () => {
  test("套用後 history state 拿掉 createdTemplateId，保留其他欄位", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([
      { id: "env-1", versionId: "v1", name: "舊環境", version: 1, nodes: [] },
      { id: "env-9", versionId: "v9", name: "新環境", version: 1, nodes: [] },
    ]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({ students: [{ id: "s1", email: "s1@example.edu" }] }));
    let currentState;
    function StateProbe() {
      currentState = useLocation().state;
      return null;
    }
    window.scrollTo = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(withQueryClient(
        <MemoryRouter initialEntries={[{ pathname: "/class-setup", search: "?classId=c1&step=3", state: { createdTemplateId: "env-9", keep: "yes" } }]}>
          <ClassSetupPage />
          <StateProbe />
        </MemoryRouter>,
      ));
    });
    await act(async () => {
      await flush();
      await flush();
    });

    expect(currentState).toEqual({ keep: "yes" });
    const choice = (name) => [...container.querySelectorAll("button[aria-pressed]")].find((button) => button.textContent.includes(name));
    expect(choice("新環境").getAttribute("aria-pressed")).toBe("true");
    expect(toast.success).toHaveBeenCalledTimes(1);
    expect(toast.success).toHaveBeenCalledWith(tt("ClassSetupPage.templatePublishedMsg"));
    act(() => root.unmount());
    container.remove();
  });
});

describe("ClassSetupPage 儲存進行中鎖住輸入欄", () => {
  function typeIntoInput(input, value) {
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
    act(() => {
      setter.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  }

  test("第一步儲存進行中，名稱與日期欄位停用", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    let resolveUpdate;
    vi.spyOn(TeachingClassesService, "update").mockImplementation(() => new Promise((resolve) => { resolveUpdate = resolve; }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=1");
    const nameInput = container.querySelector("input");
    typeIntoInput(nameInput, "網路實務");
    const nextButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
    await act(async () => {
      nextButton.click();
      await flush();
    });

    expect(nameInput.disabled).toBe(true);
    expect([...container.querySelectorAll('input[type="date"]')].every((input) => input.disabled)).toBe(true);

    await act(async () => {
      resolveUpdate(baseClass());
      await flush();
      await flush();
    });
    cleanup();
  });

  test("第四步儲存進行中，發布勾選與週次主題停用", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({
      students: [{ id: "s1", email: "s1@example.edu" }],
      machine_nodes: [{ id: "n1", name: "Web" }],
      course_environment: { id: "env-1", name: "Web" },
      course_version_id: "v1",
      weeks: [{ id: "w1", week_number: 1, session_date: "2026-09-07", title: "Linux 權限", status: "draft" }],
    }));
    let resolveWeeks;
    vi.spyOn(TeachingClassesService, "replaceWeeks").mockImplementation(() => new Promise((resolve) => { resolveWeeks = resolve; }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=4");
    const nextButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
    await act(async () => {
      nextButton.click();
      await flush();
    });

    expect(container.querySelector('[data-guide="class-setup-publish-weeks"] input').disabled).toBe(true);
    expect(container.querySelector('[data-guide="class-setup-weeks"] input').disabled).toBe(true);

    await act(async () => {
      resolveWeeks(baseClass({ weeks: [{ id: "w1", week_number: 1, session_date: "2026-09-07", title: "Linux 權限", status: "draft" }] }));
      await flush();
      await flush();
    });
    cleanup();
  });

  /* 資料表 teaching_class_weeks.title 是 String(255)：輸入框先擋，免得整批週次存不進去 */
  test("第四步每週主題輸入框限制在後端上限 255 字", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({
      status: "planning",
      students: [{ id: "s1", email: "s1@example.edu" }],
      machine_nodes: [{ id: "n1", name: "Web" }],
      course_environment: { id: "env-1", name: "Web" },
      course_version_id: "v1",
      weeks: [{ id: "w1", week_number: 1, session_date: "2026-09-07", title: "Linux 權限", status: "draft" }],
    }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=4");
    const titleInput = container.querySelector('[data-guide="class-setup-weeks"] input');
    expect(titleInput.getAttribute("maxLength")).toBe("255");
    cleanup();
  });
});

describe("ClassSetupPage 儲存期間輸入框的信箱不被覆寫", () => {
  test("儲存並下一步回應期間補打的信箱：只移除送出且成功的，保留補打與加不進去的", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    let resolveAdd;
    vi.spyOn(TeachingClassesService, "addStudents").mockImplementation(() => new Promise((resolve) => { resolveAdd = resolve; }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=2");
    const textarea = container.querySelector("textarea");
    typeInto(textarea, "bad@example.edu\nok@example.edu");
    const nextButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
    await act(async () => {
      nextButton.click();
      await flush();
    });
    expect(textarea.readOnly).toBe(true);
    typeInto(textarea, "bad@example.edu\nok@example.edu\nextra@example.edu");

    await act(async () => {
      resolveAdd({
        added: 1,
        not_found: [],
        invalid_role: ["bad@example.edu"],
        class: baseClass({ students: [{ id: "s1", email: "ok@example.edu" }] }),
      });
      await flush();
      await flush();
    });

    expect(currentSearch).toContain("step=2");
    expect(container.querySelector("textarea").value).toBe("bad@example.edu\nextra@example.edu");
    cleanup();
  });

  test("先加入名單回應期間補打的信箱保留", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    let resolveInvite;
    vi.spyOn(TeachingClassesService, "addStudents")
      .mockResolvedValueOnce({
        added: 0, not_found: ["new@example.edu"], invalid_role: [], invite_available: true, class: baseClass(),
      })
      .mockImplementation(() => new Promise((resolve) => { resolveInvite = resolve; }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=2");
    const textarea = container.querySelector("textarea");
    typeInto(textarea, "new@example.edu");
    const nextButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
    await act(async () => {
      nextButton.click();
      await flush();
      await flush();
    });
    const inviteButton = [...container.querySelector('[data-guide="class-unregistered-invite"]').querySelectorAll("button")]
      .find((button) => button.textContent.includes(tt("UnregisteredInvite.action", { count: 1 })));
    await act(async () => {
      inviteButton.click();
      await flush();
    });
    expect(container.querySelector("textarea").readOnly).toBe(true);
    typeInto(container.querySelector("textarea"), "new@example.edu\nextra@example.edu");

    await act(async () => {
      resolveInvite({
        added: 1, not_found: [], invalid_role: [], invited: ["new@example.edu"], invalid_email: [],
        class: baseClass({ students: [{ id: "s9", email: "new@example.edu", full_name: null, registered: false }] }),
      });
      await flush();
      await flush();
    });

    expect(container.querySelector("textarea").value).toBe("extra@example.edu");
    cleanup();
  });

  test("儲存並下一步信箱被退回時，忙碌期間仍能把游標帶回輸入框", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    let resolveAdd;
    vi.spyOn(TeachingClassesService, "addStudents").mockImplementation(() => new Promise((resolve) => { resolveAdd = resolve; }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=2");
    const textarea = container.querySelector("textarea");
    typeInto(textarea, "admin@example.edu");
    const disabledAtFocus = [];
    textarea.focus = () => { disabledAtFocus.push(textarea.disabled); };
    const nextButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
    await act(async () => {
      nextButton.click();
      await flush();
    });

    await act(async () => {
      resolveAdd({ added: 0, not_found: [], invalid_role: ["admin@example.edu"], class: baseClass() });
      await flush();
      await flush();
    });

    expect(disabledAtFocus.length).toBeGreaterThan(0);
    expect(disabledAtFocus.every((disabled) => disabled === false)).toBe(true);
    expect(container.querySelector("textarea").value).toBe("admin@example.edu");
    cleanup();
  });
});

describe("ClassSetupPage 第五步送出建機期間停用導覽按鈕", () => {
  test("provision 未回應時，返回、存成草稿與摘要列都停用", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({
      students: [{ id: "s1", email: "s1@example.edu" }],
      machine_nodes: [{ id: "n1", name: "Web" }],
      course_environment: { id: "env-1", name: "Web" },
      course_version_id: "v1",
    }));
    vi.spyOn(TeachingClassesService, "capacityPreview").mockResolvedValue({
      ready: true, machine_count: 1, ip_count: 1, cpu_cores: 1, memory_mb: 1024, disk_gb: 10, placement_plan: {},
    });
    let resolveProvision;
    vi.spyOn(TeachingClassesService, "provision").mockImplementation(() => new Promise((resolve) => { resolveProvision = resolve; }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=5");
    await act(async () => {
      await flush();
      await flush();
    });
    const submit = container.querySelector('[data-guide="class-setup-provision"]');
    expect(submit.disabled).toBe(false);
    await act(async () => {
      submit.click();
      await flush();
    });

    const backButton = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(tt("ClassSetupPage.backToClassManagement")));
    expect(backButton.disabled).toBe(true);
    const saveDraftLater = [...container.querySelectorAll("button")].find((button) => button.textContent.includes(tt("ClassSetupPage.saveDraftLaterBtn")));
    expect(saveDraftLater.disabled).toBe(true);
    const summaryButtons = [...container.querySelector('[data-guide="class-setup-summary"]').querySelectorAll("button")];
    expect(summaryButtons).toHaveLength(4);
    expect(summaryButtons.every((button) => button.disabled)).toBe(true);

    await act(async () => {
      resolveProvision(baseClass());
      await flush();
      await flush();
    });
    cleanup();
  });
});

describe("ClassSetupPage 從群組匯入後更新班級快取", () => {
  test("匯入回來的班級寫進詳情快取", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    vi.spyOn(UserGroupsService, "list").mockResolvedValue({
      data: [{ id: "g1", name: "資管三甲", member_count: 41, student_count: 40 }], count: 1,
    });
    const imported = baseClass({ students: [{ id: "s1", email: "s1@example.edu" }, { id: "s2", email: "s2@example.edu" }] });
    const importGroup = vi.spyOn(TeachingClassesService, "importGroup").mockResolvedValue({ added: 2, invalid_role: [], class: imported });

    const client = createTestQueryClient();
    window.scrollTo = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(withQueryClient(
        <MemoryRouter initialEntries={["/class-setup?classId=c1&step=2"]}>
          <ClassSetupPage />
        </MemoryRouter>,
        client,
      ));
    });
    await act(async () => {
      await flush();
      await flush();
    });

    await act(async () => {
      container.querySelector('[data-guide="class-setup-group-import"]').click();
      await flush();
      await flush();
    });
    await act(async () => {
      await flush();
      await flush();
    });
    const submit = [...document.querySelectorAll("button[type='submit']")].find((button) => button.textContent.includes(tt("GroupImportDialog.submit")));
    expect(submit?.disabled).toBe(false);
    await act(async () => {
      submit.click();
      await flush();
      await flush();
    });

    expect(importGroup).toHaveBeenCalledWith("c1", "g1");
    expect(container.querySelector('[data-guide="class-setup-roster"]').textContent).toContain("s1@example.edu");
    expect(client.getQueryData(teachingClassKeys.detail("c1"))).toMatchObject({ students: imported.students });
    act(() => root.unmount());
    container.remove();
    document.body.innerHTML = "";
  });
});

/* 儲存或送出建機途中離開精靈（瀏覽器上一頁、側欄直接跳走），晚到的回應不能把人拉回精靈 */
describe("ClassSetupPage 儲存回應晚到時已離開精靈", () => {
  let currentPath = "";
  let capturedNavigate;
  function PathProbe() {
    currentPath = useLocation().pathname;
    return null;
  }
  function NavigateProbe() {
    capturedNavigate = useNavigate();
    return null;
  }

  async function mountRouted(url) {
    window.scrollTo = vi.fn();
    const container = document.createElement("div");
    document.body.appendChild(container);
    const root = createRoot(container);
    await act(async () => {
      root.render(withQueryClient(
        <MemoryRouter initialEntries={[url]}>
          <Routes>
            <Route path="/class-setup" element={<ClassSetupPage />} />
            <Route path="/elsewhere" element={<div>elsewhere</div>} />
          </Routes>
          <LocationProbe />
          <PathProbe />
          <NavigateProbe />
        </MemoryRouter>,
      ));
    });
    await act(async () => {
      await flush();
      await flush();
    });
    return {
      container,
      navigate: (path) => capturedNavigate(path),
      getPath: () => currentPath,
      cleanup: () => {
        act(() => root.unmount());
        container.remove();
      },
    };
  }

  function setInputValue(input, value) {
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
    act(() => {
      setter.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  }

  test("建立班級回應晚到時，不把人拉回第二步", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    let resolveCreate;
    const create = vi.spyOn(TeachingClassesService, "create")
      .mockImplementation(() => new Promise((resolve) => { resolveCreate = resolve; }));

    const { container, cleanup, navigate, getPath } = await mountRouted("/class-setup");
    setInputValue(container.querySelector("input"), "網路實務");
    const nextButton = [...container.querySelectorAll("button")]
      .find((button) => button.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
    await act(async () => {
      nextButton.click();
      await flush();
    });
    expect(create).toHaveBeenCalledTimes(1);

    await act(async () => {
      navigate("/elsewhere");
      await flush();
    });
    expect(getPath()).toBe("/elsewhere");

    await act(async () => {
      resolveCreate(baseClass());
      await flush();
      await flush();
    });

    expect(getPath()).toBe("/elsewhere");
    expect(currentSearch).toBe("");
    cleanup();
  });

  test("送出建機回應晚到時，不把人帶到班級頁", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({
      students: [{ id: "s1", email: "s1@example.edu" }],
      machine_nodes: [{ id: "n1", name: "Web" }],
      course_environment: { id: "env-1", name: "Web" },
      course_version_id: "v1",
    }));
    vi.spyOn(TeachingClassesService, "capacityPreview").mockResolvedValue({
      ready: true, machine_count: 1, ip_count: 1, cpu_cores: 1, memory_mb: 1024, disk_gb: 10, placement_plan: {},
    });
    let resolveProvision;
    const provision = vi.spyOn(TeachingClassesService, "provision")
      .mockImplementation(() => new Promise((resolve) => { resolveProvision = resolve; }));

    const { container, cleanup, navigate, getPath } = await mountRouted("/class-setup?classId=c1&step=5");
    await act(async () => {
      await flush();
      await flush();
    });
    const submit = container.querySelector('[data-guide="class-setup-provision"]');
    expect(submit.disabled).toBe(false);
    await act(async () => {
      submit.click();
      await flush();
    });
    expect(provision).toHaveBeenCalledWith("c1");

    await act(async () => {
      navigate("/elsewhere");
      await flush();
    });

    await act(async () => {
      resolveProvision(baseClass());
      await flush();
      await flush();
    });

    expect(getPath()).toBe("/elsewhere");
    cleanup();
  });

  test("建立班級失敗且已離開時，仍顯示錯誤提示", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    let rejectCreate;
    const create = vi.spyOn(TeachingClassesService, "create")
      .mockImplementation(() => new Promise((_resolve, reject) => { rejectCreate = reject; }));

    const { container, cleanup, navigate, getPath } = await mountRouted("/class-setup");
    setInputValue(container.querySelector("input"), "網路實務");
    const nextButton = [...container.querySelectorAll("button")]
      .find((button) => button.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
    await act(async () => {
      nextButton.click();
      await flush();
    });
    expect(create).toHaveBeenCalledTimes(1);

    await act(async () => {
      navigate("/elsewhere");
      await flush();
    });

    await act(async () => {
      rejectCreate(new Error("boom"));
      await flush();
      await flush();
    });

    expect(toast.error).toHaveBeenCalledWith("boom");
    expect(getPath()).toBe("/elsewhere");
    cleanup();
  });

  test("送出建機失敗且已離開時，仍顯示錯誤提示", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({
      students: [{ id: "s1", email: "s1@example.edu" }],
      machine_nodes: [{ id: "n1", name: "Web" }],
      course_environment: { id: "env-1", name: "Web" },
      course_version_id: "v1",
    }));
    vi.spyOn(TeachingClassesService, "capacityPreview").mockResolvedValue({
      ready: true, machine_count: 1, ip_count: 1, cpu_cores: 1, memory_mb: 1024, disk_gb: 10, placement_plan: {},
    });
    let rejectProvision;
    const provision = vi.spyOn(TeachingClassesService, "provision")
      .mockImplementation(() => new Promise((_resolve, reject) => { rejectProvision = reject; }));

    const { container, cleanup, navigate, getPath } = await mountRouted("/class-setup?classId=c1&step=5");
    await act(async () => {
      await flush();
      await flush();
    });
    const submit = container.querySelector('[data-guide="class-setup-provision"]');
    expect(submit.disabled).toBe(false);
    await act(async () => {
      submit.click();
      await flush();
    });
    expect(provision).toHaveBeenCalledWith("c1");

    await act(async () => {
      navigate("/elsewhere");
      await flush();
    });

    await act(async () => {
      rejectProvision(new Error("boom"));
      await flush();
      await flush();
    });

    expect(toast.error).toHaveBeenCalledWith("boom");
    expect(getPath()).toBe("/elsewhere");
    cleanup();
  });

  test("送出建機成功但已離開時，顯示成功提示而不導頁", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({
      students: [{ id: "s1", email: "s1@example.edu" }],
      machine_nodes: [{ id: "n1", name: "Web" }],
      course_environment: { id: "env-1", name: "Web" },
      course_version_id: "v1",
    }));
    vi.spyOn(TeachingClassesService, "capacityPreview").mockResolvedValue({
      ready: true, machine_count: 1, ip_count: 1, cpu_cores: 1, memory_mb: 1024, disk_gb: 10, placement_plan: {},
    });
    let resolveProvision;
    const provision = vi.spyOn(TeachingClassesService, "provision")
      .mockImplementation(() => new Promise((resolve) => { resolveProvision = resolve; }));

    const { container, cleanup, navigate, getPath } = await mountRouted("/class-setup?classId=c1&step=5");
    await act(async () => {
      await flush();
      await flush();
    });
    const submit = container.querySelector('[data-guide="class-setup-provision"]');
    expect(submit.disabled).toBe(false);
    await act(async () => {
      submit.click();
      await flush();
    });
    expect(provision).toHaveBeenCalledWith("c1");

    await act(async () => {
      navigate("/elsewhere");
      await flush();
    });

    await act(async () => {
      resolveProvision(baseClass());
      await flush();
      await flush();
    });

    expect(toast.success).toHaveBeenCalledWith(tt("ClassSetupPage.provisionSuccessMsg"));
    expect(getPath()).toBe("/elsewhere");
    cleanup();
  });
});

describe("ClassSetupPage 開始日期與學期", () => {
  function fieldInput(container, labelKey) {
    const label = [...container.querySelectorAll("label")]
      .find((element) => element.textContent.includes(tt(labelKey)));
    return label.querySelector("input");
  }

  function setInputValue(input, value) {
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
    act(() => {
      setter.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
  }

  function mountStepOne() {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({
      term: "114-2",
      start_date: "2026-07-06",
      end_date: "2027-01-10",
      schedule_slots: [{ id: "s1", weekday: 0, start_time: "13:10:00", end_time: "16:00:00" }],
    }));
    return mount("/class-setup?classId=c1&step=1");
  }

  test("改開始日期到下個學期時，學期跟著重算並送出", async () => {
    const update = vi.spyOn(TeachingClassesService, "update").mockResolvedValue(baseClass({ term: "115-1", start_date: "2026-09-07" }));
    const { container, cleanup } = await mountStepOne();

    expect(fieldInput(container, "ClassSetupPage.fieldTerm").value).toBe("114-2");
    setInputValue(fieldInput(container, "ClassSetupPage.fieldStartDate"), "2026-09-07");
    expect(fieldInput(container, "ClassSetupPage.fieldTerm").value).toBe("115-1");

    const nextButton = [...container.querySelectorAll("button")]
      .find((button) => button.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
    await act(async () => {
      nextButton.click();
      await flush();
      await flush();
    });

    expect(update).toHaveBeenCalledWith("c1", expect.objectContaining({ term: "115-1", start_date: "2026-09-07" }));
    cleanup();
  });

  test("老師自己改過學期後，改開始日期不再重算學期", async () => {
    const { container, cleanup } = await mountStepOne();

    setInputValue(fieldInput(container, "ClassSetupPage.fieldTerm"), "113-1");
    setInputValue(fieldInput(container, "ClassSetupPage.fieldStartDate"), "2026-09-07");

    expect(fieldInput(container, "ClassSetupPage.fieldTerm").value).toBe("113-1");
    cleanup();
  });

  test("已存的自訂學期，改開始日期也不被推算值蓋掉", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({
      term: "115-1 夜間部",
      start_date: "2026-09-07",
      end_date: "2027-01-10",
      schedule_slots: [{ id: "s1", weekday: 0, start_time: "13:10:00", end_time: "16:00:00" }],
    }));
    const { container, cleanup } = await mount("/class-setup?classId=c1&step=1");

    expect(fieldInput(container, "ClassSetupPage.fieldTerm").value).toBe("115-1 夜間部");
    setInputValue(fieldInput(container, "ClassSetupPage.fieldStartDate"), "2027-02-22");

    expect(fieldInput(container, "ClassSetupPage.fieldTerm").value).toBe("115-1 夜間部");
    cleanup();
  });
});

describe("ClassSetupPage 老師機器存檔期間切到第三步", () => {
  test("勾選回應晚到時，不把第三步新選的環境蓋回已存的環境", async () => {
    const INSTRUCTOR = { id: "e-teacher", user_id: "t1", status: "instructor", machines: [] };
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([
      { id: "env-1", versionId: "v1", name: "舊環境", version: 1, nodes: [{ id: "n1" }] },
      { id: "env-2", versionId: "v2", name: "新環境", version: 1, nodes: [{ id: "n1" }] },
    ]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass({
      students: [{ id: "s1", email: "s1@example.edu" }],
      machine_nodes: [{ id: "n1", name: "Web" }],
      course_environment: { id: "env-1", name: "舊環境" },
      course_version_id: "v1",
      instructor_machine: INSTRUCTOR,
    }));
    let resolveSave;
    vi.spyOn(TeachingClassesService, "setInstructorMachine")
      .mockImplementation(() => new Promise((resolve) => { resolveSave = resolve; }));

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=2");
    const toggle = container.querySelector('[data-guide="class-instructor-machine"] input[type="checkbox"]');
    await act(async () => {
      toggle.click();
      await flush();
    });

    const stepThreeButton = [...container.querySelectorAll("button[data-step-label]")]
      .find((button) => button.dataset.stepLabel === tt("ClassSetupPage.stepEnvironmentLabel"));
    await act(async () => {
      stepThreeButton.click();
      await flush();
      await flush();
    });
    expect(currentSearch).toContain("step=3");

    const choice = (name) => [...container.querySelectorAll("button[aria-pressed]")]
      .find((button) => button.textContent.includes(name));
    await act(async () => {
      choice("新環境").click();
      await flush();
    });
    expect(choice("新環境").getAttribute("aria-pressed")).toBe("true");

    await act(async () => {
      resolveSave(baseClass({
        students: [{ id: "s1", email: "s1@example.edu" }],
        machine_nodes: [{ id: "n1", name: "Web" }],
        course_environment: { id: "env-1", name: "舊環境" },
        course_version_id: "v1",
        instructor_machine: null,
      }));
      await flush();
      await flush();
    });

    expect(choice("新環境").getAttribute("aria-pressed")).toBe("true");
    expect(choice("舊環境").getAttribute("aria-pressed")).toBe("false");
    cleanup();
  });
});

describe("ClassSetupPage 第三步教學環境載入狀態", () => {
  function readyClass() {
    return baseClass({ students: [{ id: "s1", email: "s1@example.edu" }] });
  }

  test("清單還沒載到時顯示載入中，不顯示沒有模板的空狀態", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockImplementation(() => new Promise(() => {}));
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(readyClass());

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=3");

    expect(container.textContent).toContain(tt("ClassSetupPage.loadingTemplates"));
    expect(container.textContent).not.toContain(tt("ClassSetupPage.noPublishedTemplatesTitle"));
    cleanup();
  });

  test("清單載入失敗時顯示錯誤與重試，不顯示沒有模板；重試成功後顯示清單", async () => {
    const listPublished = vi.spyOn(CourseEnvironmentsService, "listPublished")
      .mockRejectedValueOnce(new Error("伺服器錯誤"))
      .mockResolvedValue([{ id: "env-1", versionId: "v1", name: "舊環境", version: 1, nodes: [] }]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(readyClass());

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=3");
    await act(async () => {
      await flush();
      await flush();
    });

    expect(container.textContent).toContain("伺服器錯誤");
    expect(container.textContent).not.toContain(tt("ClassSetupPage.noPublishedTemplatesTitle"));

    const retryButton = [...container.querySelectorAll("button")]
      .find((button) => button.textContent.includes(i18n.t("Error.retry", { ns: "common" })));
    await act(async () => {
      retryButton.click();
      await flush();
      await flush();
      await flush();
    });

    expect(listPublished).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("舊環境");
    cleanup();
  });

  test("確認載入完成且清單為空時才顯示沒有模板", async () => {
    vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(readyClass());

    const { container, cleanup } = await mount("/class-setup?classId=c1&step=3");

    expect(container.textContent).toContain(tt("ClassSetupPage.noPublishedTemplatesTitle"));
    expect(container.textContent).toContain(tt("ClassSetupPage.createTemplateNowBtn"));
    cleanup();
  });
});
