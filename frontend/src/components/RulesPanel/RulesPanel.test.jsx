// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const fw = vi.hoisted(() => ({
  getVmRules: vi.fn(),
  getVmOptions: vi.fn(),
  deleteVmRule: vi.fn(),
  updateVmRule: vi.fn(),
}));

// t 要是穩定參照（真的 i18next 也是），否則 load 的 useCallback 每次 render 都會重建
const i18n = vi.hoisted(() => ({ t: (key) => key }));
vi.mock("react-i18next", () => ({ useTranslation: () => i18n }));
vi.mock("../../services/firewall", () => fw);
const dialogProps = vi.hoisted(() => ({ current: null }));
vi.mock("../ConnectionDialog/ConnectionDialog", () => ({
  default: (props) => {
    dialogProps.current = props;
    return null;
  },
}));
vi.mock("../LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../hooks/useToast", () => ({ useToast: () => ({ error: vi.fn(), success: vi.fn() }) }));
vi.mock("../ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => async () => true }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { role: "admin" } }) }));

import { createTestQueryClient, withQueryClient } from "../../queries/testing";
import RulesPanel from "./RulesPanel";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/* TanStack Query 的通知排在 setTimeout(0)：先等一個 timer tick 再等 microtask */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

function deferred() {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
}

let host;
let root;
let client;

beforeEach(() => {
  Object.values(fw).forEach((fn) => fn.mockReset());
  client = createTestQueryClient();
  dialogProps.current = null;
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  document.body.innerHTML = "";
});

const renderPanel = (node, props = {}) =>
  act(async () =>
    root.render(withQueryClient(
      <MemoryRouter>
        <RulesPanel node={node} onClose={() => {}} {...props} />
      </MemoryRouter>,
      client,
    )),
  );

test("a late response for the previously selected VM does not overwrite the current VM's rules", async () => {
  const pending = { 1: deferred(), 2: deferred() };
  fw.getVmRules.mockImplementation((vmid) => pending[vmid].promise);
  fw.getVmOptions.mockResolvedValue({ enable: 1 });
  fw.deleteVmRule.mockResolvedValue({});

  await renderPanel({ vmid: 1, name: "A" });
  await renderPanel({ vmid: 2, name: "B" });

  await act(async () => pending[2].resolve([{ pos: 7, type: "in", action: "ACCEPT", comment: "rule-of-B" }]));
  await flush();
  await act(async () => pending[1].resolve([{ pos: 3, type: "in", action: "DROP", comment: "rule-of-A" }]));
  await flush();

  expect(host.textContent).toContain("rule-of-B");
  expect(host.textContent).not.toContain("rule-of-A");
  expect(document.querySelector("[data-testid='loading']")).toBeNull();

  /* 送出前先向後端抓最新清單比對（還是 B 的那條），刪除後重抓變空 */
  fw.getVmRules.mockResolvedValueOnce([{ pos: 7, type: "in", action: "ACCEPT", comment: "rule-of-B" }]);
  fw.getVmRules.mockResolvedValue([]);
  await act(async () => document.querySelector("[title='RulesPanel.deleteRule']").click());
  await flush();
  expect(fw.deleteVmRule).toHaveBeenCalledWith(2, 7);
  // 刪除後重抓的是目前這台的規則，清單跟著更新
  expect(fw.getVmRules).toHaveBeenLastCalledWith(2);
  expect(host.textContent).toContain("RulesPanel.noRules");
});

test("a failed first load shows the error; a failed reload after a write keeps the list", async () => {
  fw.getVmRules.mockRejectedValueOnce(new Error("pve down"));
  fw.getVmOptions.mockResolvedValue({ enable: 1 });
  await renderPanel({ vmid: 5, name: "E" });
  await flush();
  expect(host.textContent).toContain("pve down");

  fw.getVmRules.mockResolvedValue([{ pos: 1, type: "in", action: "ACCEPT", enable: 1, comment: "keep-me" }]);
  await act(async () => client.invalidateQueries());
  await flush();
  expect(host.textContent).toContain("keep-me");

  fw.updateVmRule.mockResolvedValue({});
  /* 第一次是送出前的比對（清單沒變），第二次是寫入後的重抓（失敗） */
  fw.getVmRules.mockResolvedValueOnce([{ pos: 1, type: "in", action: "ACCEPT", enable: 1, comment: "keep-me" }]);
  fw.getVmRules.mockRejectedValueOnce(new Error("reload failed"));
  await act(async () => document.querySelector("[aria-label='RulesPanel.enableSwitch']").click());
  await flush();
  expect(fw.updateVmRule).toHaveBeenCalledWith(5, 1, { enable: 0 });
  expect(host.textContent).toContain("keep-me");
  expect(host.textContent).not.toContain("reload failed");
});

test("a failed first load keeps showing the error while a refetch is in flight, and the retry button reloads", async () => {
  fw.getVmRules.mockRejectedValueOnce(new Error("pve down"));
  fw.getVmOptions.mockResolvedValue({ enable: 1 });
  await renderPanel({ vmid: 6, name: "F" });
  await flush();
  expect(host.textContent).toContain("pve down");
  expect(document.querySelector("[data-testid='loading']")).toBeNull();

  /* 重抓進行中（例如被 invalidate）錯誤不該閃回載入中：先掛一個還沒回來的請求。
     invalidateQueries 要等重抓完成才 resolve，這裡不 await 它 */
  const pending = deferred();
  fw.getVmRules.mockReturnValueOnce(pending.promise);
  await act(async () => {
    void client.invalidateQueries();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  await flush();
  expect(host.textContent).toContain("pve down");
  expect(document.querySelector("[data-testid='loading']")).toBeNull();

  await act(async () => pending.resolve([{ pos: 1, type: "in", action: "ACCEPT", enable: 1, comment: "recovered" }]));
  await flush();
  expect(host.textContent).toContain("recovered");
  expect(host.textContent).not.toContain("pve down");
});

test("the retry button refetches both the rules and the options", async () => {
  fw.getVmRules.mockRejectedValueOnce(new Error("pve down"));
  fw.getVmOptions.mockResolvedValue({ enable: 1 });
  await renderPanel({ vmid: 7, name: "R" });
  await flush();
  expect(host.textContent).toContain("pve down");

  fw.getVmRules.mockResolvedValue([{ pos: 1, type: "in", action: "ACCEPT", enable: 1, comment: "after-retry" }]);
  const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("Error.retry"));
  expect(retry).toBeTruthy();
  await act(async () => retry.click());
  await flush();
  expect(host.textContent).toContain("after-retry");
  expect(fw.getVmRules).toHaveBeenCalledTimes(2);
  expect(fw.getVmOptions).toHaveBeenCalledTimes(2);
});

test("a rule shows its macro, source port and interface instead of looking like an all-allow rule", async () => {
  fw.getVmRules.mockResolvedValue([
    { pos: 0, type: "in", action: "ACCEPT", enable: 1, macro: "SSH", sport: "1024-65535", iface: "eth0" },
    { pos: 1, type: "in", action: "ACCEPT", enable: 1, source: "10.0.0.0/24", proto: "tcp", sport: "1024-65535", dport: "22" },
  ]);
  fw.getVmOptions.mockResolvedValue({ enable: 1 });
  await renderPanel({ vmid: 21, name: "M" });
  await flush();
  /* 用 macro 的規則沒有 proto／dport：只剩「IN ACCEPT」會被誤認成全部放行 */
  expect(host.textContent).toContain("SSH");
  expect(host.textContent).toContain("eth0");
  expect(host.textContent).toContain("sport:1024-65535");
  expect(host.textContent).toContain("tcp:22");
  expect(host.textContent).toContain("10.0.0.0/24");
});

test("a machine you cannot manage says why: class machine, quick practice, or no permission", async () => {
  fw.getVmRules.mockResolvedValue([]);
  fw.getVmOptions.mockResolvedValue({ enable: 1 });
  /* 只有學生看自己的課堂機才叫他找班級老師；快速練習機與其他沒有管理權的機器各有自己的說法 */
  const cases = [
    [{ vmid: 11, name: "cls-1", machine_kind: "teaching_class", teaching_class_name: "資安實務" }, "RulesPanel.readOnlyHint"],
    [{ vmid: 12, name: "qp-1", machine_kind: "quick_practice" }, "RulesPanel.readOnlyHintQuickPractice"],
    [{ vmid: 13, name: "old-1", machine_kind: "teaching_class" }, "RulesPanel.readOnlyHintNoPermission"],
    [{ vmid: 14, name: "bare" }, "RulesPanel.readOnlyHintNoPermission"],
  ];
  const hintKeys = () => [...host.querySelectorAll("p")]
    .map((p) => p.textContent.match(/RulesPanel\.readOnlyHint\w*/)?.[0])
    .filter(Boolean);

  for (const [node, expected] of cases) {
    await renderPanel(node, { canManage: false });
    await flush();
    expect(hintKeys()).toEqual([expected]);
    expect([...host.querySelectorAll("button")].some((b) => b.textContent.includes("RulesPanel.addRule"))).toBe(false);
  }

  await renderPanel({ vmid: 15, name: "mine" });
  await flush();
  expect(hintKeys()).toEqual([]);
});

test("adding a connection reloads this VM and asks the page to refresh the topology", async () => {
  fw.getVmRules.mockResolvedValue([]);
  fw.getVmOptions.mockResolvedValue({ enable: 1 });
  const onChanged = vi.fn();
  await renderPanel({ vmid: 3, name: "C" }, { onChanged });
  await flush();
  expect(fw.getVmRules).toHaveBeenCalledTimes(1);

  const addRule = () => act(async () => [...host.querySelectorAll("button")]
    .find((button) => button.textContent.includes("RulesPanel.addRule")).click());

  // 自訂規則不影響拓撲邊：只重抓這台，不要求拓撲刷新
  await addRule();
  await act(async () => dialogProps.current.onDone({ kind: "rule" }));
  await flush();
  expect(fw.getVmRules).toHaveBeenCalledTimes(2);
  expect(fw.getVmOptions).toHaveBeenCalledTimes(2);
  expect(onChanged).not.toHaveBeenCalled();

  // 建了連線：重抓這台，並照常呼叫 onChanged 讓防火牆頁重抓拓撲
  await addRule();
  await act(async () => dialogProps.current.onDone({ kind: "edge" }));
  await flush();
  expect(fw.getVmRules).toHaveBeenCalledTimes(3);
  expect(fw.getVmRules).toHaveBeenLastCalledWith(3);
  expect(onChanged).toHaveBeenCalledTimes(1);
});
