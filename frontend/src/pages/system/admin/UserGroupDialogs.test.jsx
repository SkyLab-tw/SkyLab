// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { GroupManagerDialog, GroupPickDialog } from "./UserGroupDialogs";

const mocks = vi.hoisted(() => ({
  create: vi.fn(),
  rename: vi.fn(),
  deleteGroup: vi.fn(),
  importMembers: vi.fn(),
  confirm: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../services/userGroups", () => ({
  UserGroupsService: {
    create: mocks.create,
    rename: mocks.rename,
    delete: mocks.deleteGroup,
    importMembers: mocks.importMembers,
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key, opts) => (opts?.name ? `${key}:${opts.name}` : key) }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../hooks/useTrashedToast", () => ({ useTrashedToast: () => vi.fn() }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({
  useConfirm: () => mocks.confirm,
}));

let root;
let host;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

function group(id, name) {
  return { id, name, member_count: 2, student_count: 2, created_at: "2026-09-01T00:00:00Z" };
}

function dialog() {
  return document.body.querySelector("[role='dialog']");
}

function buttonByText(text, scope = dialog()) {
  return [...scope.querySelectorAll("button")].find((el) => el.textContent.includes(text));
}

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  mocks.confirm.mockResolvedValue(true);
  mocks.rename.mockResolvedValue({ id: "g1", name: "資管四甲" });
  mocks.create.mockResolvedValue({ id: "g2", name: "新群組" });
  mocks.deleteGroup.mockResolvedValue({ message: "ok" });
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  document.body.innerHTML = "";
});

describe("GroupManagerDialog rename", () => {
  test("opening rename after a background refresh uses the current name, not the mount-time name", async () => {
    const onChanged = vi.fn().mockResolvedValue(undefined);
    await act(async () => {
      root.render(<GroupManagerDialog groups={[group("g1", "資管三甲")]} onClose={() => {}} onChanged={onChanged} />);
    });
    await flush();

    /* 別的管理員把群組改名，清單刷新後同一列顯示新名稱 */
    await act(async () => {
      root.render(<GroupManagerDialog groups={[group("g1", "資管四甲")]} onClose={() => {}} onChanged={onChanged} />);
    });
    await flush();
    expect(dialog().textContent).toContain("資管四甲");

    const renameButton = [...dialog().querySelectorAll("button")]
      .find((el) => el.getAttribute("aria-label") === "UserGroups.renameAria:資管四甲");
    expect(renameButton).toBeTruthy();
    await act(async () => { renameButton.click(); });
    await flush();

    const input = [...dialog().querySelectorAll("input")]
      .find((el) => el.getAttribute("aria-label") === "UserGroups.renameAria:資管四甲");
    expect(input).toBeTruthy();
    expect(input.value).toBe("資管四甲");

    /* 沒改內容就送出，不會把名稱改回舊值 */
    const saveButton = [...dialog().querySelectorAll("button")]
      .find((el) => el.getAttribute("aria-label") === "UserGroups.saveName");
    await act(async () => { saveButton.click(); });
    await flush();
    expect(mocks.rename).not.toHaveBeenCalled();
  });
});

describe("GroupPickDialog", () => {
  async function renderPick(props) {
    await act(async () => { root.render(<GroupPickDialog {...props} />); });
    await flush();
  }

  function pickSelect() {
    return dialog().querySelector("select");
  }

  function submitButton() {
    return dialog().querySelector("button[type='submit']");
  }

  function cancelButton() {
    return buttonByText("AdminPage.cancel");
  }

  test("when the selected group disappears, the select asks to reselect and submit stays disabled", async () => {
    const onSubmit = vi.fn();
    const props = {
      mode: "add",
      groups: [group("g1", "資管三甲"), group("g2", "資管四乙")],
      defaultGroupId: "g1",
      count: 2,
      busy: false,
      onClose: () => {},
      onSubmit,
    };
    await renderPick(props);
    expect(pickSelect().value).toBe("g1");
    expect(submitButton().disabled).toBe(false);

    /* 別的管理員刪掉 g1，清單刷新後只剩 g2 */
    await renderPick({ ...props, groups: [group("g2", "資管四乙")] });

    expect(pickSelect().value).toBe("");
    expect(dialog().textContent).toContain("UserGroups.reselectGroup");
    expect(submitButton().disabled).toBe(true);
    await act(async () => { submitButton().click(); });
    expect(onSubmit).not.toHaveBeenCalled();

    /* 改選剩下的群組後才能送出 */
    await act(async () => {
      pickSelect().value = "g2";
      pickSelect().dispatchEvent(new Event("change", { bubbles: true }));
    });
    await flush();
    expect(submitButton().disabled).toBe(false);
    await act(async () => { submitButton().click(); });
    expect(onSubmit).toHaveBeenCalledWith(group("g2", "資管四乙"));
  });

  test("when every group is deleted, submit stays disabled", async () => {
    const onSubmit = vi.fn();
    await renderPick({
      mode: "add",
      groups: [group("g1", "資管三甲")],
      defaultGroupId: "g1",
      count: 1,
      busy: false,
      onClose: () => {},
      onSubmit,
    });
    await renderPick({
      mode: "add",
      groups: [],
      defaultGroupId: "g1",
      count: 1,
      busy: false,
      onClose: () => {},
      onSubmit,
    });

    expect(dialog().textContent).toContain("UserGroups.emptyCreateFirst");
    expect(submitButton().disabled).toBe(true);
    await act(async () => { submitButton().click(); });
    expect(onSubmit).not.toHaveBeenCalled();
  });

  test("cancel is disabled while submitting, so the dialog cannot close before the request finishes", async () => {
    const onClose = vi.fn();
    await renderPick({
      mode: "remove",
      groups: [group("g1", "資管三甲")],
      defaultGroupId: "g1",
      count: 3,
      busy: true,
      onClose,
      onSubmit: vi.fn(),
    });

    expect(cancelButton()).toBeTruthy();
    expect(cancelButton().disabled).toBe(true);
    expect(submitButton().disabled).toBe(true);
    await act(async () => { cancelButton().click(); });
    expect(onClose).not.toHaveBeenCalled();
  });

  test("cancel still closes when not busy", async () => {
    const onClose = vi.fn();
    await renderPick({
      mode: "add",
      groups: [group("g1", "資管三甲")],
      defaultGroupId: "g1",
      count: 1,
      busy: false,
      onClose,
      onSubmit: vi.fn(),
    });

    expect(cancelButton().disabled).toBe(false);
    await act(async () => { cancelButton().click(); });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
