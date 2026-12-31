// @vitest-environment happy-dom
import { act, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import FirewallPage from "./FirewallPage";
import { firewallKeys } from "../../../queries/firewall";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  getTopology: vi.fn(),
  deleteConnection: vi.fn(),
  saveLayout: vi.fn(),
  confirm: vi.fn(),
  fitView: vi.fn(),
  flowProps: {},
  userId: "user-a",
  t: (key, params) => (params ? `${key} ${JSON.stringify(params)}` : key),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("@xyflow/react", () => {
  const useFlowState = (initial) => {
    const [value, setValue] = useState(initial);
    /* 模擬 ReactFlow 量好尺寸：節點一建立就帶 measured，頁面才會執行縮放到全貌 */
    const setEnriched = (updater) => setValue((prev) => {
      const next = typeof updater === "function" ? updater(prev) : updater;
      if (!Array.isArray(next)) return next;
      return next.map((item) => (item && typeof item === "object" && "position" in item && !item.measured
        ? { ...item, measured: { width: 180, height: 68 } }
        : item));
    });
    const applyChanges = (changes) => setEnriched((prev) => {
      if (!Array.isArray(prev)) return prev;
      return prev.map((node) => {
        let next = node;
        for (const change of changes ?? []) {
          if (change.id !== node.id) continue;
          if (change.type === "position" && change.position) {
            next = { ...next, position: { ...change.position } };
          } else if (change.type === "select") {
            next = { ...next, selected: Boolean(change.selected) };
          }
        }
        return next;
      });
    });
    return [value, setEnriched, applyChanges];
  };
  return {
    ReactFlow: (props) => {
      mocks.flowProps = props;
      const nodesRef = useRef(props.nodes);
      nodesRef.current = props.nodes;
      useEffect(() => {
        props.onInit?.({ fitView: mocks.fitView, getNodes: () => nodesRef.current ?? [] });
      }, []);
      return (
        <div data-testid="flow">
          {(props.nodes ?? []).map((node) => (
            <span
              key={node.id}
              data-node={node.id}
              data-position={`${node.position?.x},${node.position?.y}`}
              data-selected={node.selected ? "true" : undefined}
            >
              {node.data?.name}
            </span>
          ))}
          {props.children}
        </div>
      );
    },
    useNodesState: useFlowState,
    useEdgesState: useFlowState,
    Background: () => null,
    BackgroundVariant: { Dots: "dots" },
    Controls: () => null,
    MiniMap: () => null,
    Panel: ({ children }) => <div>{children}</div>,
  };
});
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: mocks.userId } }) }));
vi.mock("@xyflow/react/dist/style.css", () => ({}));
vi.mock("../../../services/firewall", () => ({
  getTopology: mocks.getTopology,
  deleteConnection: mocks.deleteConnection,
  saveLayout: mocks.saveLayout,
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/ThemeContext", () => ({ useTheme: () => ({ theme: "light" }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../../components/EmptyState/EmptyState", () => ({ default: () => null }));
vi.mock("../../../components/RulesPanel/RulesPanel", () => ({ default: () => null }));
vi.mock("../../../components/ConnectionDialog/ConnectionDialog", () => ({
  default: (props) => { mocks.dialogProps = props; return <div data-testid="connection-dialog" />; },
}));
vi.mock("./ConnectionDetailPanel", () => ({
  default: (props) => {
    mocks.detailPanelProps = props;
    return (
      <>
        {props.onDelete && (
          <button type="button" onClick={() => props.onDelete(props.edge)}>delete-edge</button>
        )}
        {props.onEditService && (props.edge.ports ?? []).map((port) => (
          <button
            key={`${port.port}-${port.protocol}`}
            type="button"
            onClick={() => props.onEditService(port)}
          >
            edit-service-{port.port}
          </button>
        ))}
        {!props.onDelete && !props.onEditService && (
          <div data-testid="detail-panel">{props.lockedHint ?? ""}</div>
        )}
      </>
    );
  },
}));
vi.mock("./nodes/GatewayNode", () => ({ default: () => null }));
vi.mock("./nodes/VMNode", () => ({ default: () => null }));
vi.mock("./nodes/GroupNode", () => ({ default: () => null }));
vi.mock("./edges/ConnectionEdge", () => ({ default: () => null }));

let root;
let host;
let client;

/* TanStack Query 以 macrotask 批次通知，先等一個 timer tick */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
}

/* 等 debounce（600ms）或離場動畫（220ms）跑完 */
async function waitMs(ms) {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, ms)); });
}

const vmNode = (vmid, extra = {}) => ({
  vmid, name: `vm-${vmid}`, node_type: "vm", position_x: 0, position_y: vmid,
  ip_address: `10.0.0.${vmid % 250}`, status: "running", ...extra,
});
const topology = (...vmids) => ({ nodes: vmids.map(vmNode), edges: [] });

function shownNodes() {
  return [...host.querySelectorAll("[data-node]")].map((el) => el.dataset.node);
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

function nodePosition(id) {
  return host.querySelector(`[data-node="${id}"]`)?.dataset.position;
}

function nodeSelected(id) {
  return host.querySelector(`[data-node="${id}"]`)?.dataset.selected;
}

function setInputValue(input, value) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set;
  act(() => {
    if (setter) setter.call(input, value);
    else input.value = value;
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

/** 背景自動刷新（原 useAutoRefresh 的那一輪）：對同一把 key 重抓 */
function backgroundRefresh() {
  return client.refetchQueries({ queryKey: firewallKeys.topology });
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<FirewallPage />, client)); });
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  localStorage.clear();
  mocks.userId = "user-a";
  mocks.detailPanelProps = undefined;
  mocks.dialogProps = undefined;
  mocks.saveLayout.mockResolvedValue({});
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("FirewallPage topology loading", () => {
  test("an older topology response arriving after a newer one is ignored", async () => {
    const older = deferred();
    const newer = deferred();
    mocks.getTopology
      .mockResolvedValueOnce(topology(101, 102))
      .mockReturnValueOnce(older.promise)
      .mockReturnValueOnce(newer.promise);

    await renderPage();
    await flush();
    expect(shownNodes()).toEqual(["101", "102"]);

    /* 第二輪重抓會取消還在路上的第一輪（cancelRefetch），舊回應晚到也不會蓋回去 */
    let second;
    act(() => { backgroundRefresh(); });
    act(() => { second = backgroundRefresh(); });
    await act(async () => { newer.resolve(topology(101)); await second; });
    await act(async () => { older.resolve(topology(101, 102)); });
    await flush();

    expect(mocks.getTopology).toHaveBeenCalledTimes(3);
    expect(shownNodes()).toEqual(["101"]);
  });

  test("a background refresh during the first load joins it, so a first-load failure still shows the error", async () => {
    const firstLoad = deferred();
    mocks.getTopology
      .mockReturnValueOnce(firstLoad.promise)
      .mockResolvedValueOnce(topology(101));

    await renderPage();
    expect(host.querySelector('[data-testid="loading"]')).toBeTruthy();

    /* 還沒有任何拓撲時背景重抓不另開請求，併入首次載入 */
    let refresh;
    act(() => { refresh = backgroundRefresh(); });
    await act(async () => { firstLoad.reject(new Error("gateway down")); await refresh; });
    await flush();

    expect(mocks.getTopology).toHaveBeenCalledTimes(1);
    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
    expect(host.textContent).toContain("gateway down");
    expect(shownNodes()).toEqual([]);

    await act(async () => { buttonByText("FirewallPage.retry").click(); });
    await flush();
    expect(host.textContent).not.toContain("gateway down");
    expect(shownNodes()).toEqual(["101"]);
  });

  test("a first-load failure with no overlap still shows the error", async () => {
    mocks.getTopology.mockRejectedValueOnce(new Error("boom"));

    await renderPage();
    await flush();

    expect(host.querySelector('[data-testid="loading"]')).toBeNull();
    expect(host.textContent).toContain("boom");
  });

  test("a background refresh failure keeps the graph that is already shown", async () => {
    mocks.getTopology
      .mockResolvedValueOnce(topology(101))
      .mockRejectedValueOnce(new Error("gateway down"));

    await renderPage();
    await flush();
    expect(shownNodes()).toEqual(["101"]);

    await act(async () => { await backgroundRefresh(); });
    await flush();

    expect(shownNodes()).toEqual(["101"]);
    expect(host.textContent).not.toContain("gateway down");
  });
});

describe("FirewallPage layout and selection", () => {
  test("group layout is stored per user and not shared when the account changes", async () => {
    const nodes = Array.from({ length: 12 }, (_, i) => {
      const vmid = 101 + i;
      return vmNode(vmid, { teaching_class_name: `Class ${vmid}` });
    });
    mocks.getTopology.mockResolvedValue({ nodes, edges: [] });
    localStorage.setItem(
      "skylab:firewall-group-layout:user-a",
      JSON.stringify({ groups: { "class:Class 101": { x: 321, y: 654 } }, gateway: null, members: {} }),
    );

    await renderPage();
    await flush();
    expect(nodePosition("101")).toBe("321,654");

    mocks.userId = "user-b";
    await renderPage();
    await flush();
    expect(nodePosition("101")).toBe("176,80");
    expect(localStorage.getItem("skylab:firewall-group-layout:user-b")).toBeNull();
  });

  test("auto-arranged positions are kept when labels are toggled, searched, or refreshed", async () => {
    mocks.getTopology.mockResolvedValue(topology(101, 102, 103));
    await renderPage();
    await flush();
    expect(nodePosition("101")).toBe("0,101");

    await act(async () => { buttonByText("FirewallPage.autoArrange").click(); });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 80)); });
    await flush();
    expect(nodePosition("101")).toBe("160,80");
    expect(nodePosition("102")).toBe("160,240");
    expect(nodePosition("103")).toBe("160,400");

    await act(async () => { buttonByText("FirewallPage.connectionLabels").click(); });
    await flush();
    expect(nodePosition("101")).toBe("160,80");

    setInputValue(host.querySelector('input[type="search"]'), "102");
    await flush();
    expect(shownNodes()).toEqual(["102"]);
    expect(nodePosition("102")).toBe("160,240");

    setInputValue(host.querySelector('input[type="search"]'), "");
    await flush();
    /* 伺服器已存下自動排列的位置：背景刷新只帶回狀態變化，座標仍是排好的 */
    mocks.getTopology.mockResolvedValueOnce({
      nodes: [
        vmNode(101, { status: "stopped", position_x: 160, position_y: 80 }),
        vmNode(102, { status: "stopped", position_x: 160, position_y: 240 }),
        vmNode(103, { status: "stopped", position_x: 160, position_y: 400 }),
      ],
      edges: [],
    });
    await act(async () => { await backgroundRefresh(); });
    await flush();
    expect(nodePosition("101")).toBe("160,80");
    expect(nodePosition("103")).toBe("160,400");
  });

  test("node selection survives a topology rebuild and clears with the panel", async () => {
    mocks.getTopology.mockResolvedValue(topology(101, 102));
    await renderPage();
    await flush();

    await act(async () => {
      mocks.flowProps.onNodeClick(null, { id: "101", type: "vm", data: { name: "vm-101" } });
    });
    await flush();
    expect(nodeSelected("101")).toBe("true");
    expect(host.textContent).toContain("FirewallPage.focusNote");

    mocks.getTopology.mockResolvedValueOnce({
      nodes: [101, 102].map((id) => vmNode(id, { status: "stopped" })),
      edges: [],
    });
    await act(async () => { await backgroundRefresh(); });
    await flush();
    expect(nodeSelected("101")).toBe("true");
    expect(host.textContent).toContain("FirewallPage.focusNote");

    await act(async () => {
      mocks.flowProps.onNodeClick(null, { id: "101", type: "vm", data: { name: "vm-101" } });
    });
    await flush();
    expect(nodeSelected("101")).not.toBe("true");
    expect(host.textContent).not.toContain("FirewallPage.focusNote");
  });

  test("a status-only background refresh does not refit, but adding a node does", async () => {
    mocks.getTopology.mockResolvedValue(topology(101, 102));
    await renderPage();
    await flush();
    expect(mocks.fitView).toHaveBeenCalledTimes(1);

    mocks.fitView.mockClear();
    mocks.getTopology.mockResolvedValueOnce({
      nodes: [101, 102].map((id) => vmNode(id, { status: "stopped" })),
      edges: [],
    });
    await act(async () => { await backgroundRefresh(); });
    await flush();
    expect(mocks.fitView).not.toHaveBeenCalled();

    mocks.getTopology.mockResolvedValueOnce(topology(101, 102, 103));
    await act(async () => { await backgroundRefresh(); });
    await flush();
    expect(mocks.fitView).toHaveBeenCalledTimes(1);
  });

  test("auto-arrange while filtered arranges and saves every machine, not only the visible ones", async () => {
    mocks.getTopology.mockResolvedValue(topology(101, 102, 103, 104, 105));
    await renderPage();
    await flush();

    setInputValue(host.querySelector('input[type="search"]'), "102");
    await flush();
    expect(shownNodes()).toEqual(["102"]);

    await act(async () => { buttonByText("FirewallPage.autoArrange").click(); });
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 80)); });
    await flush();
    expect(nodePosition("102")).toBe("160,240");
    expect(mocks.saveLayout).toHaveBeenCalledWith([
      { vmid: 101, node_type: "vm", position_x: 160, position_y: 80 },
      { vmid: 102, node_type: "vm", position_x: 160, position_y: 240 },
      { vmid: 103, node_type: "vm", position_x: 160, position_y: 400 },
      { vmid: 104, node_type: "vm", position_x: 160, position_y: 560 },
      { vmid: 105, node_type: "vm", position_x: 160, position_y: 720 },
    ]);
  });
});

describe("FirewallPage layout save failures", () => {
  test("a failed drag save warns once and re-sends the positions on the next drag", async () => {
    mocks.getTopology.mockResolvedValue(topology(101, 102));
    await renderPage();
    await flush();

    mocks.saveLayout.mockRejectedValue(new Error("502"));
    await act(async () => {
      mocks.flowProps.onNodeDragStop(null, null, [{ id: "101", position: { x: 200, y: 300 } }]);
    });
    await waitMs(700);
    await flush();
    expect(mocks.saveLayout).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error).toHaveBeenCalledWith("FirewallPage.layoutSaveFailed");

    /* 連續失敗不重複提示，但上次沒存到的位置要跟這次的一起重送 */
    await act(async () => {
      mocks.flowProps.onNodeDragStop(null, null, [{ id: "102", position: { x: 200, y: 460 } }]);
    });
    await waitMs(700);
    await flush();
    expect(mocks.saveLayout).toHaveBeenCalledTimes(2);
    expect(mocks.saveLayout.mock.calls[1][0]).toEqual([
      { vmid: 101, node_type: "vm", position_x: 200, position_y: 300 },
      { vmid: 102, node_type: "vm", position_x: 200, position_y: 460 },
    ]);
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
  });

  test("a failed auto-arrange save warns instead of failing silently", async () => {
    mocks.getTopology.mockResolvedValue(topology(101, 102));
    mocks.saveLayout.mockRejectedValueOnce(new Error("offline"));
    await renderPage();
    await flush();

    await act(async () => { buttonByText("FirewallPage.autoArrange").click(); });
    await waitMs(100);
    await flush();
    expect(mocks.saveLayout).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error).toHaveBeenCalledWith("FirewallPage.layoutSaveFailed");
  });
});

describe("FirewallPage group frame drag", () => {
  test("dragging a shifted group frame stores the position without the member shift", async () => {
    const nodes = Array.from({ length: 12 }, (_, i) => vmNode(101 + i, { teaching_class_name: "Class A" }));
    mocks.getTopology.mockResolvedValue({ nodes, edges: [] });
    /* 框內機器都比格狀位置往右 200px：框畫在存檔位置 +200，memberShift.x = 200 */
    const members = Object.fromEntries(nodes.map((node, i) => [
      String(node.vmid),
      { x: 216 + (i % 4) * 210, y: 58 + Math.floor(i / 4) * 96 },
    ]));
    localStorage.setItem(
      "skylab:firewall-group-layout:user-a",
      JSON.stringify({ groups: { "class:Class A": { x: 100, y: 100 } }, gateway: null, members: { "class:Class A": members } }),
    );

    await renderPage();
    await flush();
    const frame = mocks.flowProps.nodes.find((node) => node.type === "vmGroup");
    expect(frame.position).toEqual({ x: 300, y: 100 });
    expect(frame.data.memberShift).toEqual({ x: 200, y: 0 });

    await act(async () => {
      mocks.flowProps.onNodeDragStop(null, null, [{ ...frame, position: { x: 320, y: 100 } }]);
    });
    await flush();

    const stored = JSON.parse(localStorage.getItem("skylab:firewall-group-layout:user-a"));
    expect(stored.groups["class:Class A"]).toEqual({ x: 120, y: 100 });
  });
});

describe("FirewallPage edge deletion", () => {
  const twoWayTopology = () => ({
    nodes: [vmNode(101), vmNode(102)],
    edges: [
      { source_vmid: 101, target_vmid: 102, ports: [{ port: 3306, protocol: "tcp" }] },
      { source_vmid: 102, target_vmid: 101, ports: [{ port: 22, protocol: "tcp" }] },
    ],
  });

  async function selectEdge(sourceVmid, targetVmid) {
    const flowEdge = mocks.flowProps.edges.find(
      (edge) => edge.data.edge.source_vmid === sourceVmid && edge.data.edge.target_vmid === targetVmid,
    );
    await act(async () => { flowEdge.data.onSelect(flowEdge.data.edge, flowEdge.id); });
    await flush();
  }

  test("the confirm lists the reverse direction that deletion also removes", async () => {
    mocks.getTopology.mockResolvedValue(twoWayTopology());
    mocks.confirm.mockResolvedValue(true);
    mocks.deleteConnection.mockResolvedValue({});
    await renderPage();
    await flush();
    await selectEdge(101, 102);

    await act(async () => { buttonByText("delete-edge").click(); });
    await flush();

    expect(mocks.confirm).toHaveBeenCalledTimes(1);
    const message = mocks.confirm.mock.calls[0][0].message;
    expect(message).toContain("MySQL (3306)");
    expect(message).toContain("SSH (22)");
    expect(message).toContain("FirewallPage.deleteConnectionReverse");
    expect(mocks.deleteConnection).toHaveBeenCalledWith({ source_vmid: 101, target_vmid: 102, ports: null });
  });

  test("deleting a manual edge lists only manual ports, not managed ones in either direction", async () => {
    mocks.getTopology.mockResolvedValue({
      nodes: [vmNode(100), vmNode(200)],
      edges: [
        { source_vmid: 100, target_vmid: 200, topology_managed: true, ports: [{ port: 3306, protocol: "tcp" }] },
        { source_vmid: 100, target_vmid: 200, ports: [{ port: 8080, protocol: "tcp" }] },
        { source_vmid: 200, target_vmid: 100, topology_managed: true, ports: [{ port: 3306, protocol: "tcp" }] },
        { source_vmid: 200, target_vmid: 100, ports: [{ port: 9090, protocol: "tcp" }] },
      ],
    });
    mocks.confirm.mockResolvedValue(true);
    mocks.deleteConnection.mockResolvedValue({});
    await renderPage();
    await flush();
    const manual = mocks.flowProps.edges.find(
      (edge) => edge.data.edge.ports?.[0]?.port === 8080,
    );
    await act(async () => { manual.data.onSelect(manual.data.edge, manual.id); });
    await flush();

    await act(async () => { buttonByText("delete-edge").click(); });
    await flush();

    const message = mocks.confirm.mock.calls[0][0].message;
    expect(message).toContain("HTTP (8080)");
    /* mock 的 t 只回 key 加參數 JSON，反向那條以 ports 參數列出 */
    expect(message).toContain("9090");
    expect(message).not.toContain("3306");
    expect(mocks.deleteConnection).toHaveBeenCalledWith({ source_vmid: 100, target_vmid: 200, ports: null });
  });

  test("a failed deletion refreshes the topology instead of keeping the stale graph", async () => {
    mocks.getTopology.mockResolvedValue(twoWayTopology());
    mocks.confirm.mockResolvedValue(true);
    mocks.deleteConnection.mockRejectedValueOnce(new Error("timeout"));
    await renderPage();
    await flush();
    await selectEdge(101, 102);
    expect(mocks.getTopology).toHaveBeenCalledTimes(1);

    await act(async () => { buttonByText("delete-edge").click(); });
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledWith("timeout");
    expect(mocks.getTopology).toHaveBeenCalledTimes(2);
  });

  test("while deleting, the panel shows a busy state and finishing does not close a newly selected edge", async () => {
    mocks.getTopology.mockResolvedValue(twoWayTopology());
    mocks.confirm.mockResolvedValue(true);
    const pendingDelete = deferred();
    mocks.deleteConnection.mockReturnValue(pendingDelete.promise);
    await renderPage();
    await flush();
    await selectEdge(101, 102);

    await act(async () => { buttonByText("delete-edge").click(); });
    await flush();
    expect(mocks.detailPanelProps.onDelete).toBeUndefined();
    expect(mocks.detailPanelProps.lockedHint).toBe("FirewallPage.deletingConnection");

    /* 刪除期間點開另一條線：刪除鈕也要停用並顯示忙碌，否則按了會被無聲忽略 */
    await selectEdge(102, 101);
    expect(mocks.detailPanelProps.edge).toMatchObject({ source_vmid: 102, target_vmid: 101 });
    expect(mocks.detailPanelProps.onDelete).toBeUndefined();
    expect(mocks.detailPanelProps.lockedHint).toBe("FirewallPage.deletingOtherConnection");

    /* 刪除完成後不該把那條線的面板關掉，刪除鈕恢復可按 */
    await act(async () => { pendingDelete.resolve({}); });
    await waitMs(300);
    await flush();

    expect(mocks.deleteConnection).toHaveBeenCalledTimes(1);
    expect(mocks.detailPanelProps?.edge).toMatchObject({ source_vmid: 102, target_vmid: 101 });
    expect(typeof mocks.detailPanelProps.onDelete).toBe("function");
  });
});

describe("FirewallPage service editing", () => {
  test("an inbound port opens the connection dialog prefilled for editing", async () => {
    mocks.getTopology.mockResolvedValue({
      nodes: [vmNode(101)],
      edges: [
        { source_vmid: null, target_vmid: 101, ports: [{ port: 80, protocol: "tcp", domain: "app.example.com", enable_https: true }] },
      ],
    });
    await renderPage();
    await flush();
    const flowEdge = mocks.flowProps.edges.find((edge) => edge.data.edge.source_vmid === null);
    await act(async () => { flowEdge.data.onSelect(flowEdge.data.edge, flowEdge.id); });
    await flush();

    await act(async () => { buttonByText("edit-service-80").click(); });
    await flush();

    expect(mocks.dialogProps.fixedVmid).toBe(101);
    expect(mocks.dialogProps.service).toMatchObject({ port: 80, domain: "app.example.com", mode: "domain" });
  });
});

describe("FirewallPage keyboard moves", () => {
  test("arrow-key moves are saved after the debounce, dragging changes are not", async () => {
    mocks.getTopology.mockResolvedValue(topology(101, 102));
    await renderPage();
    await flush();

    await act(async () => {
      mocks.flowProps.onNodesChange([
        { id: "101", type: "position", position: { x: 205, y: 101 }, dragging: true },
      ]);
    });
    await waitMs(700);
    await flush();
    expect(mocks.saveLayout).not.toHaveBeenCalled();

    await act(async () => {
      mocks.flowProps.onNodesChange([
        { id: "101", type: "position", position: { x: 205, y: 101 }, dragging: false },
      ]);
    });
    await waitMs(700);
    await flush();
    expect(mocks.saveLayout).toHaveBeenCalledWith([
      { vmid: 101, node_type: "vm", position_x: 205, position_y: 101 },
    ]);
  });

  test("a keyboard move inside a group stores the member position", async () => {
    const nodes = Array.from({ length: 12 }, (_, i) => vmNode(101 + i, { teaching_class_name: "Class A" }));
    mocks.getTopology.mockResolvedValue({ nodes, edges: [] });
    await renderPage();
    await flush();

    const member = mocks.flowProps.nodes.find((node) => node.id === "101");
    await act(async () => {
      mocks.flowProps.onNodesChange([
        { id: "101", type: "position", position: { x: member.position.x + 5, y: member.position.y }, dragging: false },
      ]);
    });
    await waitMs(700);
    await flush();

    const stored = JSON.parse(localStorage.getItem("skylab:firewall-group-layout:user-a"));
    expect(stored.members["class:Class A"]["101"]).toEqual({ x: member.position.x + 5, y: member.position.y });
  });

  test("keyboard selection survives repeated arrow moves and the final position is saved", async () => {
    mocks.getTopology.mockResolvedValue(topology(101, 102));
    await renderPage();
    await flush();

    await act(async () => {
      mocks.flowProps.onNodesChange([{ id: "101", type: "select", selected: true }]);
    });
    await flush();
    expect(nodeSelected("101")).toBe("true");

    /* 移到空曠處再連按，避免結算時被推開干擾座標斷言 */
    for (let step = 1; step <= 3; step += 1) {
      await act(async () => {
        mocks.flowProps.onNodesChange([
          { id: "101", type: "position", position: { x: 400 + step * 5, y: 400 }, dragging: false },
        ]);
      });
    }
    await waitMs(700);
    await flush();

    expect(nodeSelected("101")).toBe("true");
    expect(mocks.saveLayout).toHaveBeenCalledWith([
      { vmid: 101, node_type: "vm", position_x: 415, position_y: 400 },
    ]);
  });

  test("repeated arrow moves inside a group accumulate on screen before the debounce settles them", async () => {
    const nodes = Array.from({ length: 12 }, (_, i) => vmNode(101 + i, { teaching_class_name: "Class A" }));
    mocks.getTopology.mockResolvedValue({ nodes, edges: [] });
    await renderPage();
    await flush();

    const member = mocks.flowProps.nodes.find((node) => node.id === "105");
    for (let step = 1; step <= 4; step += 1) {
      await act(async () => {
        mocks.flowProps.onNodesChange([
          { id: "105", type: "position", position: { x: member.position.x + step * 5, y: member.position.y }, dragging: false },
        ]);
      });
    }
    await flush();
    /* debounce 結束前不推開重疊：畫面座標持續累加，不被推回原處 */
    expect(nodePosition("105")).toBe(`${member.position.x + 20},${member.position.y}`);
  });

  test("unmounting right after a keyboard move still saves the position", async () => {
    mocks.getTopology.mockResolvedValue(topology(101, 102));
    await renderPage();
    await flush();

    await act(async () => {
      mocks.flowProps.onNodesChange([
        { id: "101", type: "position", position: { x: 405, y: 400 }, dragging: false },
      ]);
    });
    await act(async () => { root.unmount(); });
    await flush();

    expect(mocks.saveLayout).toHaveBeenCalledWith([
      { vmid: 101, node_type: "vm", position_x: 405, position_y: 400 },
    ]);
  });
});
