/**
 * FirewallPage
 * 防火牆拓撲頁面，使用 @xyflow/react 繪製互動式節點圖。
 */

import { useState, useEffect, useMemo, useRef, useCallback, useDeferredValue } from "react";
import { useTranslation } from "react-i18next";
import { useQueryClient } from "@tanstack/react-query";
import {
  ReactFlow,
  useNodesState,
  useEdgesState,
  Background,
  BackgroundVariant,
  Controls,
  MiniMap,
  Panel,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";

import {
  deleteConnection,
  saveLayout,
  setServiceIndexing,
} from "../../../services/firewall";
import { firewallKeys, useFirewallCacheUpdater, useFirewallTopologyQuery } from "../../../queries/firewall";
import { useAuth } from "../../../contexts/AuthContext";
import RulesPanel       from "../../../components/RulesPanel/RulesPanel";
import EmptyState       from "../../../components/EmptyState/EmptyState";
import ConnectionDialog from "../../../components/ConnectionDialog/ConnectionDialog";
import { canManageNode, readOnlyNodeMessageKey, toDialogNodes } from "../../../components/ConnectionDialog/topologyNodes";
import GatewayNode      from "./nodes/GatewayNode";
import VMNode           from "./nodes/VMNode";
import GroupNode        from "./nodes/GroupNode";
import ConnectionEdge   from "./edges/ConnectionEdge";
import ConnectionDetailPanel from "./ConnectionDetailPanel";
import { GATEWAY_KEY, buildFlow, focusEdges, isOutboundEdge, portLabel, portMode, routeEdges, withPortIndexing } from "./utils/buildFlow";
import { mergePendingLayout, toLayoutEntry, topologyView } from "./utils/pageState";
import { applyMoves, makeRoomFor, settleDraggedNodes } from "./utils/nodeSpacing";
import {
  GROUP_LAYOUT,
  GROUP_THRESHOLD,
  applyGroupRefits,
  applyView,
  defaultCollapsed,
  groupKeyOf,
  groupLabelOf,
  isGroupNodeId,
  listGroupKeys,
  refitGroup,
} from "./utils/grouping";
import { useTheme } from "../../../contexts/ThemeContext";
import LoadingState from "../../../components/LoadingState/LoadingState";
import useDialogPresence from "../../../hooks/useDialogPresence";
import { useToast } from "../../../hooks/useToast";
import { useQueryView } from "../../../hooks/useQueryLoadState";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import styles from "./FirewallPage.module.scss";
import MIcon from "../../../components/MIcon";
import PageHeader from "../../../components/PageHeader/PageHeader";

/* ─── 常數 ──────────────────────────────────────────────── */
const SAVE_DEBOUNCE = 600;
const VM_COL_X      = 160;
const ROW_H         = 160;
const GATEWAY_X     = VM_COL_X + 520;

const NODE_TYPES = { gateway: GatewayNode, vm: VMNode, vmGroup: GroupNode };

/* 縮放到全貌時上下多留空間：畫布左上有兩排工具列、左下有圖例與提示，不留會蓋住最上面的群組標題與最底下的機器 */
const FIT_PADDING = { top: "104px", bottom: "120px", x: "48px" };
/* 篩到只剩一兩台時不要放大到比原尺寸大太多 */
const FIT_MAX_ZOOM = 1.1;
/* 右上篩選列與左上工具列之間至少要留的距離 */
const FILTER_PANEL_GAP = 12;
/* 畫布（不是視窗）窄到這個寬度以下算窄版：小地圖預設不顯示、操作提示收成一行。
   1440 寬開著 AI 助手時畫布約 567px，仍算桌機版。
   SCSS 的 @container firewall-canvas (max-width: 520px) 是同一個門檻，要一起改 */
const NARROW_CANVAS = 520;

/* 分組模式的群組框、框內機器、網際網路節點位置：自動排好的版面只是預設，
   使用者拖過的位置存在瀏覽器本機（後端只存不分組時的單機位置，分組框是純前端的檢視） */
const GROUP_LAYOUT_STORAGE_PREFIX = "skylab:firewall-group-layout";

const emptyGroupLayout = () => ({ groups: {}, gateway: null, members: {} });

/* 分組版面含班級名稱與機器編號，依帳號分開存：同一台電腦換帳號登入時，
   不套用前一位使用者的位置、也不會把別人的版面清掉 */
const groupLayoutStorageKey = (userId) => `${GROUP_LAYOUT_STORAGE_PREFIX}:${encodeURIComponent(String(userId))}`;

function loadGroupLayout(userId) {
  if (userId == null) return emptyGroupLayout();
  try {
    const parsed = JSON.parse(localStorage.getItem(groupLayoutStorageKey(userId)) ?? "{}");
    return { groups: parsed.groups ?? {}, gateway: parsed.gateway ?? null, members: parsed.members ?? {} };
  } catch {
    return emptyGroupLayout();
  }
}

function storeGroupLayout(layout, userId) {
  if (userId == null) return;
  try {
    localStorage.setItem(groupLayoutStorageKey(userId), JSON.stringify(layout));
  } catch {
    /* 無痕模式等存不了：只影響下次進來的位置 */
  }
}
const EDGE_TYPES = { connection: ConnectionEdge };

/** ReactFlow 節點 id → ConnectionDialog 的選項 key（網關節點對應 "internet"） */
const toDialogKey = (nodeId) => (nodeId === GATEWAY_KEY ? "internet" : String(nodeId));

/** 連線 → 刪除進行中要比對用的 key：同一對機器可以同時有受管與手動兩條線，要分辨 */
const edgeKeyOf = (edge) => (edge
  ? `${edge.source_vmid}->${edge.target_vmid}${edge.topology_managed ? ":managed" : ""}`
  : null);

/* ─── 主頁面 ─────────────────────────────────────────────── */
export default function FirewallPage() {
  const { t } = useTranslation("network");
  const { t: tc } = useTranslation("components");
  const { user } = useAuth();
  const userId = user?.id ?? null;
  const queryClient = useQueryClient();
  const [guideActive, setGuideActive] = useState(false);
  const { theme } = useTheme();
  const toast = useToast();
  const confirm = useConfirm();
  const [nodes, setNodes, onNodesChange] = useNodesState([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState([]);
  /* 拓撲走 TanStack Query：背景 30 秒刷新、分頁隱藏時暫停；刪線、改規則後 refetch 會取消在途的舊請求，
     舊拓撲（例如已刪的線）不會蓋回來。只有「還沒有任何拓撲」時才顯示 spinner／錯誤畫面，
     背景刷新失敗沿用上一份（原本就是靜默），首載失敗後按重試會回到 spinner */
  const topologyQuery = useFirewallTopologyQuery();
  const topology = topologyQuery.data ?? null;
  /* 錯誤畫面在背景重試期間不閃回 spinner（見 useQueryView） */
  const topologyLoad = useQueryView(topologyQuery);
  const loading = topologyLoad.loading;
  const error = topologyLoad.error
    ? (topologyLoad.error?.message ?? t("FirewallPage.loadTopologyFailed"))
    : "";
  /* 連線增刪後不只重抓拓撲：受管規則會插進兩端機器的規則表，後面的位置跟著位移。各機器的規則快取也要
     標成過期，否則之後打開規則面板會先顯示舊清單，依位置的停用／刪除可能打到別條規則 */
  const firewallCache = useFirewallCacheUpdater();
  const refreshTopology = () => firewallCache.invalidate();
  /* 拖曳／自動排列後先把新座標寫進拓撲快取：下一次重建（切標籤、搜尋、篩選、
     背景刷新）就用新座標，不會跳回後端還沒回來的舊位置。重建 effect 另以
     localPositionsRef 擋住取消在途刷新之前的重建 */
  const patchTopologyCache = useCallback((entries) => {
    if (!entries?.length) return;
    void queryClient.cancelQueries({ queryKey: firewallKeys.topology });
    queryClient.setQueryData(firewallKeys.topology, (prev) => {
      if (!prev?.nodes) return prev;
      const byKey = new Map(entries.map((entry) => [
        entry.vmid === null ? GATEWAY_KEY : String(entry.vmid),
        entry,
      ]));
      let changed = false;
      const nodes = prev.nodes.map((node) => {
        const key = node.node_type === "gateway" ? GATEWAY_KEY : String(node.vmid);
        const entry = byKey.get(key);
        if (!entry || (node.position_x === entry.position_x && node.position_y === entry.position_y)) return node;
        changed = true;
        return { ...node, position_x: entry.position_x, position_y: entry.position_y };
      });
      return changed ? { ...prev, nodes } : prev;
    });
  }, [queryClient]);
  const [selectedNode, setSelectedNode] = useState(null);
  const [selectedEdge, setSelectedEdge] = useState(null); // { id, edge }
  const [showDialog,   setShowDialog]   = useState(false);
  const [dialogPreset, setDialogPreset] = useState(null); // 拉線帶入的來源/目標
  /* 編輯既有對外服務：{ vmid, service }，對話框預填這條 port 改走替換端點 */
  const [editTarget, setEditTarget] = useState(null);
  /* 刪除連線進行中：避免確認後又被按第二次而送出兩筆刪除 */
  const deletingEdgeRef = useRef(false);
  /* 刪除中是哪一條線（兩端 key）：任何一條線刪除中，細節面板的刪除鈕都停用，
     避免同時送出兩筆刪除、Gateway 清理互相干擾 */
  const [deletingEdgeKey, setDeletingEdgeKey] = useState(null);
  /* 切換網址的搜尋引擎收錄送出中：開關先停用，等回應再放開 */
  const [indexingBusy, setIndexingBusy] = useState(false);
  /* 預設開啟：標籤本身就是「這條線在開什麼」的答案，不該要使用者自己去翻開 */
  const [showLabels,   setShowLabels]   = useState(true);
  /* 小地圖：null＝照預設（桌機顯示、窄版不顯示，窄畫布上它會蓋住圖例）；
     使用者按過工具列的開關後記住那個選擇，之後畫布變寬變窄都不蓋回去 */
  const [miniMapPref, setMiniMapPref] = useState(null);
  const [narrow, setNarrow] = useState(false);
  const showMiniMap = miniMapPref ?? !narrow;
  /* 窄版的操作提示收成一行，點一下展開全文 */
  const [hintOpen, setHintOpen] = useState(false);
  /* 工具列放不下時會折成兩三行：篩選列排在它下方時要跟著實際高度往下讓 */
  const [toolbarHeight, setToolbarHeight] = useState(0);
  /* 篩選列放不放得進右上角要看實際寬度：工具列與篩選列的字串長度隨語言變（英文工具列比中文寬近 200px），
     固定的 container query 門檻在 1440 寬的英文畫面會讓搜尋框蓋住 Mini Map／Exposed only */
  const [flowWrapEl, setFlowWrapEl] = useState(null);
  const [toolbarEl, setToolbarEl] = useState(null);
  const [filterBarEl, setFilterBarEl] = useState(null);
  const [filterCramped, setFilterCramped] = useState(false);
  /* 上網線（機器 → 網際網路的出站線）預設隱藏：幾乎每台機器都有一條，
     全畫出來會蓋掉內部互通與對外開放；對外開放是暴露面，不藏 */
  const [showInternet, setShowInternet] = useState(false);
  const [connecting,   setConnecting]   = useState(false);
  useEffect(() => {
    if (!flowWrapEl || typeof ResizeObserver === "undefined") return undefined;
    const check = () => {
      /* 量不到寬度（還沒排版）時不當成窄版 */
      const canvasWidth = flowWrapEl.clientWidth;
      setNarrow(canvasWidth > 0 && canvasWidth <= NARROW_CANVAS);
      if (!toolbarEl) return;
      const toolbar = toolbarEl.getBoundingClientRect();
      setToolbarHeight(Math.round(toolbar.height));
      if (!filterBarEl) return;
      const wrap = flowWrapEl.getBoundingClientRect();
      /* 工具列右緣＋間距＋篩選列寬＋右側留白（react-flow panel 的 15px 外距）超過畫布寬就排到工具列下方 */
      const needed = toolbar.right - wrap.left + FILTER_PANEL_GAP + filterBarEl.getBoundingClientRect().width + 15;
      setFilterCramped(needed > wrap.width);
    };
    check();
    const observer = new ResizeObserver(check);
    [flowWrapEl, toolbarEl, filterBarEl].filter(Boolean).forEach((el) => observer.observe(el));
    return () => observer.disconnect();
  }, [flowWrapEl, toolbarEl, filterBarEl]);
  const connDialog    = useDialogPresence(showDialog);
  const editDialog    = useDialogPresence(editTarget);
  /* 關閉細項面板時先播 0.22s 滑出動畫再卸載，時長需與 SCSS 的 panelOut 一致 */
  const rulesPanel    = useDialogPresence(selectedNode, 220);
  const detailPanel   = useDialogPresence(selectedEdge, 220);
  const rfInstance = useRef(null);
  const saveTimer  = useRef(null);
  const pendingLayout = useRef(new Map());
  /* 佈局存檔連續失敗只提示一次，成功一次才重新允許提示（免得每拖一次就跳一則） */
  const layoutSaveErrorShownRef = useRef(false);
  /* 滑鼠拖曳進行中：拖曳結束的 position 變更由 onNodeDragStop 存檔，
     鍵盤移動沒有這段，handleNodesChange 據此分開處理 */
  const mouseDragRef = useRef(false);
  /* 鍵盤移動只先改畫面、停手後才結算（推開重疊、貼合、存檔）；記下被動過的節點與待結算計時器 */
  const pendingKeyboardIdsRef = useRef(new Set());
  const keyboardSettleTimerRef = useRef(null);
  /* 自動排列在 persistDroppedNodes 定義之前：結算鍵盤移動的函式先存進 ref，
     自動排列與分組切換呼叫時再取用 */
  const keyboardSettleRef = useRef(null);
  /* 鍵盤移動要比對節點的舊位置，state 更新還沒套用時先用 ref 讀目前的畫布狀態 */
  const nodesRef = useRef(nodes);
  nodesRef.current = nodes;
  /* 重建拓撲時要沿用目前選取的邊，但選取本身不該讓整張圖重排，所以走 ref */
  const selectedEdgeIdRef = useRef(null);
  selectedEdgeIdRef.current = selectedEdge?.id ?? null;
  const selectedNodeRef = useRef(null);
  selectedNodeRef.current = selectedNode;
  /* 上網線開關同理：切換由下方的同步 effect 就地套用，不重排、不 fitView */
  const showInternetRef = useRef(showInternet);
  showInternetRef.current = showInternet;
  /* 連線標籤開關同理：切換由上方的同步 effect 就地改邊，不重排、不 fitView */
  const showLabelsRef = useRef(showLabels);
  showLabelsRef.current = showLabels;

  /* 取消選取要同時清掉頁面狀態與節點上的 selected，否則規則面板關了、外框還留著 */
  const clearNodeSelection = useCallback(() => {
    setSelectedNode(null);
    setNodes((prev) => (prev.some((node) => node.selected)
      ? prev.map((node) => (node.selected ? { ...node, selected: false } : node))
      : prev));
  }, [setNodes]);

  /* ── 分組／收合／篩選 ──
     分組：null 代表沒手動切過，機器數達門檻就預設分組；
     收合：只記使用者手動切過的群組，其餘照預設（機器多時收、有對外開放的不收），自動刷新不會重設 */
  const [groupedPref, setGroupedPref] = useState(null);
  const [collapsedOverrides, setCollapsedOverrides] = useState(() => new Map());
  const [query, setQuery] = useState("");
  const deferredQuery = useDeferredValue(query);
  const [groupFilter, setGroupFilter] = useState("");
  const [onlyExposed, setOnlyExposed] = useState(false);
  const [viewSummary, setViewSummary] = useState({ total: 0, visible: 0 });
  /* 群組框位置改了不需要重排整張圖，所以走 ref；「自動排列」才遞增 layoutVersion 重建 */
  const groupLayoutRef = useRef(loadGroupLayout(userId));
  const [layoutVersion, setLayoutVersion] = useState(0);
  const groupLayoutLoadedForRef = useRef(userId);
  /* 換帳號時換成那個帳號存的版面，遞增 layoutVersion 讓重建套用新版面 */
  useEffect(() => {
    if (groupLayoutLoadedForRef.current === userId) return;
    groupLayoutLoadedForRef.current = userId;
    groupLayoutRef.current = loadGroupLayout(userId);
    setLayoutVersion((v) => v + 1);
  }, [userId]);
  /* 最近一次畫出來時各群組是否收合，切換按鈕據此取反 */
  const collapsedNowRef = useRef(new Map());
  /* 重建節點後要縮放到全貌，但得等尺寸量好 */
  const pendingFitRef = useRef(false);
  /* 不分組時拖過或自動排列過的座標：重建時優先用本地的，後端回來對上之後才清掉 */
  const localPositionsRef = useRef(new Map());
  /* 上一次重建的檢視簽章：只有結構或檢視真的改變才縮放到全貌，單純資料刷新保留視角 */
  const rebuildSeenRef = useRef(false);
  const rebuildGroupedRef = useRef(undefined);
  const rebuildFilterRef = useRef(undefined);
  const rebuildCollapsedRef = useRef(undefined);
  const rebuildLayoutVersionRef = useRef(undefined);
  const rebuildNodeIdsRef = useRef(undefined);

  const vmCount = useMemo(
    () => (topology?.nodes ?? []).filter((n) => n.node_type !== "gateway").length,
    [topology],
  );
  const grouped = groupedPref ?? vmCount >= GROUP_THRESHOLD;
  const groupOptions = useMemo(() => listGroupKeys(topology?.nodes), [topology]);
  /* 篩選的群組已經不在了（機器刪光）就當作沒篩 */
  const activeGroupFilter = groupOptions.includes(groupFilter) ? groupFilter : "";
  const filtersActive = Boolean(query.trim() || activeGroupFilter || onlyExposed);

  const groupName = useCallback((key) => {
    const label = groupLabelOf(key);
    return label.type === "class" ? label.name : tc(label.labelKey);
  }, [tc]);

  const toggleGroup = useCallback((key) => {
    setCollapsedOverrides((prev) => new Map(prev).set(key, !collapsedNowRef.current.get(key)));
  }, []);
  const expandGroup = useCallback((key) => {
    setCollapsedOverrides((prev) => new Map(prev).set(key, false));
  }, []);
  const clearFilters = useCallback(() => {
    setQuery("");
    setGroupFilter("");
    setOnlyExposed(false);
  }, []);

  /* ── 點選邊：開啟連線細節面板（與節點面板互斥） ── */
  const handleSelectEdge = useCallback((edge, id) => {
    clearNodeSelection();
    setSelectedEdge((prev) => (prev?.id === id ? null : { id, edge }));
  }, [clearNodeSelection]);

  /* 導覽開啟時讓連接點常駐可見，步驟聚光才有東西可看 */
  useEffect(() => {
    const handleGuideState = (event) => setGuideActive(Boolean(event.detail?.open && event.detail?.id === "firewall"));
    window.addEventListener("skylab:user-guide-state", handleGuideState);
    return () => window.removeEventListener("skylab:user-guide-state", handleGuideState);
  }, []);

  /* ── 標籤／上網線開關、選取狀態變更時同步更新所有邊 ── */
  useEffect(() => {
    setEdges((prev) =>
      prev.map((e) => ({
        ...e,
        hidden: !showInternet && isOutboundEdge(e.data.edge),
        data: { ...e.data, showLabel: showLabels, selected: e.id === selectedEdge?.id },
      }))
    );
  }, [showLabels, showInternet, selectedEdge, setEdges]);

  /* ── 切換上網線：藏起來時，若正開著某條上網線的細節面板，一併關掉 ── */
  const toggleInternet = useCallback(() => {
    const next = !showInternet;
    setShowInternet(next);
    if (!next) {
      setSelectedEdge((sel) => (sel && isOutboundEdge(sel.edge) ? null : sel));
    }
  }, [showInternet]);

  useEffect(() => {
    if (!topology) return;
    const flow = buildFlow(topology, {
      onSelectEdge: handleSelectEdge,
      showLabel: showLabelsRef.current,
      showInternet: showInternetRef.current,
      selectedEdgeId: selectedEdgeIdRef.current,
    });
    const view = applyView(flow, topology.edges ?? [], {
      grouped,
      isCollapsed: (group) => (collapsedOverrides.has(group.key)
        ? collapsedOverrides.get(group.key)
        : defaultCollapsed(group, vmCount)),
      filter: { query: deferredQuery, groupKey: activeGroupFilter, onlyExposed },
      positions: groupLayoutRef.current,
      onExpandGroup: expandGroup,
      onToggleGroup: toggleGroup,
    });
    collapsedNowRef.current = new Map(view.groups.map((group) => [group.key, group.collapsed]));
    setViewSummary({ total: view.totalVms, visible: view.visibleVms });
    /* 一台機器都沒有時連網際網路節點也不畫：它會孤零零落在畫布正中央，跟空狀態疊在一起 */
    const baseNodes = view.totalVms === 0 ? [] : view.nodes;
    const nextEdges = view.totalVms === 0 ? [] : view.edges;
    /* 不分組時拖過或自動排列過的座標優先於拓撲裡的舊座標（後端回來對上之後才清掉） */
    let positionedNodes = baseNodes;
    if (!grouped) {
      const topologyIds = new Set((topology.nodes ?? []).map((node) =>
        node.node_type === "gateway" ? GATEWAY_KEY : String(node.vmid)));
      for (const id of [...localPositionsRef.current.keys()]) {
        if (!topologyIds.has(id)) localPositionsRef.current.delete(id);
      }
      positionedNodes = baseNodes.map((node) => {
        const local = localPositionsRef.current.get(node.id);
        if (!local) return node;
        if (node.position.x === local.x && node.position.y === local.y) {
          localPositionsRef.current.delete(node.id);
          return node;
        }
        return { ...node, position: { ...local } };
      });
    }
    /* 以 selectedNode 為選取的唯一來源：重建後仍選中的節點帶 selected，
       其餘節點一律清掉，面板與外框不會各說各話。沒有 selectedNode 時
       （鍵盤方向鍵只改 React Flow 自己的選取、沒有經過 onNodeClick），
       沿用目前畫布上同 id 節點的 selected，讓方向鍵連按不會在第一次後就
       失去選取；clearNodeSelection 已主動清掉 selected，不會把舊選取帶回來 */
    const selectedId = selectedNodeRef.current?.id ?? null;
    const nextNodes = positionedNodes.map((node) => {
      const shouldSelect = selectedId
        ? node.id === selectedId
        : Boolean(nodesRef.current.find((current) => current.id === node.id)?.selected);
      return node.selected === shouldSelect ? node : { ...node, selected: shouldSelect };
    });
    /* 拓撲刷新時保留仍存在的選取節點：規則面板可就地操作後，
       不能被 30 秒自動刷新或連線變更關掉 */
    setSelectedNode((prev) =>
      prev ? nextNodes.find((n) => n.id === prev.id) ?? null : null
    );
    /* 連線面板同理；連線被刪掉或改掉時才關閉 */
    setSelectedEdge((prev) => {
      if (!prev) return null;
      const match = nextEdges.find((e) => e.id === prev.id);
      return match ? { id: match.id, edge: match.data.edge } : null;
    });
    setNodes(nextNodes);
    setEdges(nextEdges);
    /* 只在第一次載入、切換分組或收合、篩選改變、版面重排或節點集合增減時
       縮放到全貌；單純資料刷新（狀態、IP、座標）保留目前的縮放與平移 */
    const nodeIdsKey = [...(topology.nodes ?? []).map((node) =>
      node.node_type === "gateway" ? GATEWAY_KEY : String(node.vmid))].sort().join("|");
    const filterKey = JSON.stringify([deferredQuery, activeGroupFilter, onlyExposed]);
    const collapsedKey = JSON.stringify(
      [...collapsedOverrides.entries()].sort(([a], [b]) => a.localeCompare(b)),
    );
    const shouldFit = !rebuildSeenRef.current
      || grouped !== rebuildGroupedRef.current
      || filterKey !== rebuildFilterRef.current
      || collapsedKey !== rebuildCollapsedRef.current
      || layoutVersion !== rebuildLayoutVersionRef.current
      || nodeIdsKey !== rebuildNodeIdsRef.current;
    rebuildSeenRef.current = true;
    rebuildGroupedRef.current = grouped;
    rebuildFilterRef.current = filterKey;
    rebuildCollapsedRef.current = collapsedKey;
    rebuildLayoutVersionRef.current = layoutVersion;
    rebuildNodeIdsRef.current = nodeIdsKey;
    if (shouldFit) {
      /* 新節點要等 ReactFlow 量好尺寸才縮放得準（立刻縮會被當成還沒初始化而略過），交給下面的 effect */
      pendingFitRef.current = true;
    }
  }, [
    handleSelectEdge, setEdges, setNodes, topology,
    grouped, collapsedOverrides, vmCount, deferredQuery, activeGroupFilter, onlyExposed,
    expandGroup, toggleGroup, layoutVersion,
  ]);

  /* 重建後全部節點都量到尺寸（dimension 變更回填 measured）才縮放到全貌 */
  useEffect(() => {
    if (!pendingFitRef.current || nodes.length === 0) return;
    if (!nodes.every((n) => n.hidden || (n.measured?.width && n.measured?.height))) return;
    pendingFitRef.current = false;
    rfInstance.current?.fitView({ padding: FIT_PADDING, maxZoom: FIT_MAX_ZOOM, duration: 250 });
  }, [nodes]);

  /* 佈局存檔失敗不能靜默：位置先併回待存清單（已有更新位置的節點不覆蓋），
     下一次拖曳或自動排列送出時一起重送；連續失敗只提示一次 */
  const reportLayoutSaveFailure = useCallback((entries) => {
    for (const entry of entries) {
      const key = entry.vmid === null ? GATEWAY_KEY : String(entry.vmid);
      if (!pendingLayout.current.has(key)) pendingLayout.current.set(key, entry);
    }
    if (!layoutSaveErrorShownRef.current) {
      layoutSaveErrorShownRef.current = true;
      toast.error(t("FirewallPage.layoutSaveFailed"));
    }
  }, [t, toast]);

  const saveLayoutEntries = useCallback(async (entries) => {
    try {
      await saveLayout(entries);
      layoutSaveErrorShownRef.current = false;
    } catch {
      reportLayoutSaveFailure(entries);
    }
  }, [reportLayoutSaveFailure]);

  /* ── 自動排列 ── */
  const autoArrange = useCallback(() => {
    /* 還沒結算的鍵盤移動先結算，免得計時器晚一步把排好的位置蓋回去 */
    keyboardSettleRef.current?.();
    /* 分組模式：丟掉拖過的群組框與框內機器位置，回到依序堆疊、框內格狀的預設版面 */
    if (grouped) {
      groupLayoutRef.current = emptyGroupLayout();
      storeGroupLayout(groupLayoutRef.current, userId);
      setLayoutVersion((v) => v + 1);
      return;
    }
    if (!topology) return;
    /* 依拓撲的全部機器排位置（不只畫面上通過篩選的），被篩掉的機器也要排到同一欄，
       否則清掉篩選後會跟沒排到的機器疊在一起；畫面只套用看得到的節點 */
    const vmTopoNodes = (topology.nodes ?? []).filter((node) => node.node_type !== "gateway");
    const startY = 80;
    const totalH = vmTopoNodes.length * ROW_H;
    const arrangedById = new Map();
    const layoutEntries = vmTopoNodes.map((node, i) => {
      const position = { x: VM_COL_X, y: startY + i * ROW_H };
      arrangedById.set(String(node.vmid), position);
      return { vmid: node.vmid, node_type: "vm", position_x: position.x, position_y: position.y };
    });
    if ((topology.nodes ?? []).some((node) => node.node_type === "gateway")) {
      const position = { x: GATEWAY_X, y: Math.round(startY + (totalH - ROW_H) / 2) };
      arrangedById.set(GATEWAY_KEY, position);
      layoutEntries.push({ vmid: null, node_type: "gateway", position_x: position.x, position_y: position.y });
    }
    for (const [id, position] of arrangedById) {
      localPositionsRef.current.set(id, { ...position });
    }
    patchTopologyCache(layoutEntries);
    setNodes((prev) => prev.map((node) => {
      const position = arrangedById.get(node.id);
      return position ? { ...node, position: { ...position } } : node;
    }));
    setTimeout(() => {
      /* 自動排列涵蓋所有節點：丟掉還沒送出的拖曳位置，避免晚一步把排好的位置蓋回去 */
      clearTimeout(saveTimer.current);
      pendingLayout.current.clear();
      void saveLayoutEntries(layoutEntries);
      rfInstance.current?.fitView({ padding: FIT_PADDING, maxZoom: FIT_MAX_ZOOM, duration: 400 });
    }, 50);
  }, [grouped, setNodes, topology, userId, patchTopologyCache, saveLayoutEntries]);

  /* ── 節點拖曳結束 → debounce 儲存佈局 ── */
  /* debounce 期間累積所有被拖過的節點，計時到了一次送出，前一次拖曳的位置不會被丟掉 */
  const flushPendingLayout = useCallback(async () => {
    clearTimeout(saveTimer.current);
    saveTimer.current = null;
    if (pendingLayout.current.size === 0) return;
    const layoutNodes = [...pendingLayout.current.values()];
    pendingLayout.current.clear();
    await saveLayoutEntries(layoutNodes);
  }, [saveLayoutEntries]);

  /* 放下節點（滑鼠拖曳結束、鍵盤移動）後統一處理：推開重疊、存佈局、群組貼合。
     鍵盤移動不會觸發 onNodeDragStop，所以方向鍵也要走這裡才存得進去 */
  const persistDroppedNodes = useCallback((droppedNodes) => {
    /* 放得離別台太近（徽章互壓、連線短到放不下標籤）就推開到最近的空處，存的是推開後的位置。
       群組框（展開或收合）不推：它是大容器、上下只隔 40px 堆疊，往下拖一點就碰到下一個群組，
       「最近的空處」常常就是原位，放開後被拉回去會像拖不動；群組框照放，但仍算網際網路節點的障礙。
       框內的機器只跟同一框的機器比（見 settleDroppedNodes） */
    const canvasNodes = rfInstance.current?.getNodes() ?? [];
    const { moves, dragged: draggedNodes } = settleDraggedNodes(
      canvasNodes,
      droppedNodes,
      { movable: (node) => node.type !== "vmGroup" },
    );
    /* 分組模式：群組框、框內機器、單機群組、網際網路都能拖，位置存本機 */
    if (grouped) {
      const layout = groupLayoutRef.current;
      const finalById = new Map((draggedNodes ?? []).map((node) => [node.id, node]));
      const settled = canvasNodes.map((node) => finalById.get(node.id) ?? node);
      const frameIds = new Set();
      const saveTopLevel = (node, position) => {
        if (node.type === "vmGroup") {
          /* 畫布上的框位置是「存檔位置 + memberShift」：applyView 依框內最左／最上那台
             換人時會把框挪開，存檔要扣回去，否則下次重建又加一次，整框每次拖都多偏一次。
             經 refit 的框 memberShift 已歸零、position 已是存檔座標，這裡扣 0 不影響 */
          const shift = node.data?.memberShift ?? { x: 0, y: 0 };
          layout.groups[node.data.groupKey] = {
            x: position.x - (shift.x ?? 0),
            y: position.y - (shift.y ?? 0),
          };
        }
        else if (node.id === GATEWAY_KEY) layout.gateway = { ...position };
        /* 只有一台的群組不畫框，那台機器本身就是這個群組 */
        else layout.groups[groupKeyOf(node.data)] = { ...position };
      };
      for (const node of draggedNodes ?? []) {
        if (node.parentId) frameIds.add(node.parentId);
        else saveTopLevel(node, node.position);
      }
      /* 拖過框內機器的群組：框重新貼合機器，框與框內每一台的位置一起存（沒拖的那幾台也釘住，之後不會被補位擠動） */
      const refits = [...frameIds].map((id) => refitGroup(settled, id)).filter(Boolean);
      for (const refit of refits) {
        layout.groups[refit.groupKey] = refit.position;
        /* 篩選中沒畫出來的機器存的位置跟著框一起挪，相對位置才不會走樣 */
        const previous = Object.entries(layout.members[refit.groupKey] ?? {}).map(([id, p]) => (
          [id, { x: p.x - refit.savedOffset.x, y: p.y - refit.savedOffset.y }]
        ));
        layout.members[refit.groupKey] = { ...Object.fromEntries(previous), ...Object.fromEntries(refit.members) };
      }
      /* 框撐大後蓋到下面的群組、單機或網際網路：被蓋到的讓開（連鎖），讓開後的位置也存起來 */
      const refitted = applyGroupRefits(settled, refits);
      const room = makeRoomFor(refitted, refits.map((refit) => refit.id), { gap: GROUP_LAYOUT.gap });
      for (const [id, position] of room) {
        const node = refitted.find((n) => n.id === id);
        if (node) saveTopLevel(node, position);
      }
      setNodes((prev) => applyMoves(applyGroupRefits(applyMoves(prev, moves), refits), room));
      storeGroupLayout(layout, userId);
      return;
    }
    setNodes((prev) => applyMoves(prev, moves));
    mergePendingLayout(pendingLayout.current, draggedNodes, GATEWAY_KEY);
    for (const node of draggedNodes ?? []) {
      localPositionsRef.current.set(node.id, {
        x: Math.round(node.position.x),
        y: Math.round(node.position.y),
      });
    }
    patchTopologyCache((draggedNodes ?? []).map((node) => toLayoutEntry(node, GATEWAY_KEY)));
    clearTimeout(saveTimer.current);
    saveTimer.current = setTimeout(flushPendingLayout, SAVE_DEBOUNCE);
  }, [flushPendingLayout, grouped, setNodes, userId, patchTopologyCache]);

  /* 鍵盤移動停手後才結算：用當下的節點位置呼叫 persistDroppedNodes，
     推開重疊、群組貼合、存檔都在這時做；連按方向鍵中間不推開，畫面座標才會
     持續累加，不會每次 5px 就被推回原處。結算後立即送出存檔，不再多等一個 debounce */
  const settleKeyboardMoves = useCallback(() => {
    clearTimeout(keyboardSettleTimerRef.current);
    keyboardSettleTimerRef.current = null;
    if (pendingKeyboardIdsRef.current.size === 0) return;
    const ids = pendingKeyboardIdsRef.current;
    pendingKeyboardIdsRef.current = new Set();
    const dropped = nodesRef.current.filter((node) => ids.has(node.id));
    if (dropped.length) {
      persistDroppedNodes(dropped);
      void flushPendingLayout();
    }
  }, [flushPendingLayout, persistDroppedNodes]);

  /* 自動排列／分組切換在定義 persistDroppedNodes 之前，經 ref 取用最新函式 */
  useEffect(() => {
    keyboardSettleRef.current = settleKeyboardMoves;
  });

  const scheduleKeyboardMoves = useCallback((ids) => {
    for (const id of ids) pendingKeyboardIdsRef.current.add(id);
    clearTimeout(keyboardSettleTimerRef.current);
    keyboardSettleTimerRef.current = setTimeout(settleKeyboardMoves, SAVE_DEBOUNCE);
  }, [settleKeyboardMoves]);

  const onNodeDragStart = useCallback(() => {
    /* 滑鼠開始拖曳前先結算待處理的鍵盤移動，免得拖曳結算時把它們遺失 */
    settleKeyboardMoves();
    mouseDragRef.current = true;
  }, [settleKeyboardMoves]);

  const onNodeDragStop = useCallback((_, __, droppedNodes) => {
    mouseDragRef.current = false;
    persistDroppedNodes(droppedNodes);
  }, [persistDroppedNodes]);

  /* 鍵盤方向鍵只走 onNodesChange（dragging 為 false），不觸發 onNodeDragStop：
     只先讓畫面移動並記下被動過的節點，停手後才結算存檔；拖曳過程中的變更
     （dragging 為 true）與滑鼠放下那一刻交給 onNodeDragStop，避免存兩次 */
  const handleNodesChange = useCallback((changes) => {
    onNodesChange(changes);
    if (mouseDragRef.current) return;
    const movedIds = [];
    for (const change of changes ?? []) {
      if (change.type !== "position" || !change.position || change.dragging) continue;
      if (nodesRef.current.some((node) => node.id === change.id)) movedIds.push(change.id);
    }
    if (movedIds.length) scheduleKeyboardMoves(movedIds);
  }, [onNodesChange, scheduleKeyboardMoves]);

  /* 切換分組前先結算待處理的鍵盤移動，重建版面時不遺失 */
  const handleGroupedToggle = useCallback(() => {
    settleKeyboardMoves();
    setGroupedPref(!grouped);
  }, [grouped, settleKeyboardMoves]);

  /* 離開頁面時把還沒送出的佈局存掉：先結算鍵盤移動，再送出待存的佈局 */
  useEffect(() => () => {
    settleKeyboardMoves();
    void flushPendingLayout();
  }, [settleKeyboardMoves, flushPendingLayout]);

  /* ── 點擊節點：開啟規則面板（與連線面板互斥） ── */
  const onNodeClick = useCallback((_, node) => {
    setSelectedEdge(null);
    /* 群組框本身沒有規則可看；收合切換由標題上的按鈕負責 */
    if (node.type === "gateway" || isGroupNodeId(node.id)) { clearNodeSelection(); return; }
    if (selectedNodeRef.current?.id === node.id) { clearNodeSelection(); return; }
    setSelectedNode(node);
    setNodes((prev) => prev.map((current) => {
      const shouldSelect = current.id === node.id;
      return current.selected === shouldSelect ? current : { ...current, selected: shouldSelect };
    }));
  }, [clearNodeSelection, setNodes]);

  /* ── 點擊空白處：取消選取 ── */
  const onPaneClick = useCallback(() => {
    clearNodeSelection();
    setSelectedEdge(null);
  }, [clearNodeSelection]);

  /* ── 拉線前驗證：禁止自連（網關只有一個，自連即網關對網關） ── */
  const isValidConnection = useCallback(
    (conn) => Boolean(conn?.source && conn?.target && conn.source !== conn.target),
    []
  );

  /* ── 拉線完成：帶入來源/目標，開啟新增連線對話框 ──
     連線會同時寫兩端的規則，任一端是唯讀的課堂機（學生視角）就擋在這裡，
     不讓人填完表單才吃 403 */
  const onConnect = useCallback((conn) => {
    if (!conn?.source || !conn?.target || conn.source === conn.target) return;
    const byId = new Map((topology?.nodes ?? []).map((n) => [String(n.vmid), n]));
    const readOnly = [conn.source, conn.target]
      .map((id) => byId.get(id))
      .find((n) => n && !canManageNode(n));
    if (readOnly) {
      toast.error(t(readOnlyNodeMessageKey(readOnly), { name: readOnly.name }));
      return;
    }
    setDialogPreset({ source: toDialogKey(conn.source), target: toDialogKey(conn.target) });
    setShowDialog(true);
  }, [topology, toast, t]);

  /* ── VM 節點列表（供 ConnectionDialog 使用）：只有可管理的機器 ── */
  const vmNodes = toDialogNodes(topology?.nodes);

  /* ── 選中單台機器時只畫跟它相關的線：在畫之前套，自動刷新重建邊時才不會被蓋回全部 ── */
  const focusNodeId = selectedNode?.id ?? null;
  const focusedEdges = useMemo(() => focusEdges(edges, focusNodeId), [edges, focusNodeId]);

  /* ── 依目前節點位置決定每條線走哪一側：拖動節點時線會即時改走最短路徑 ── */
  const routedEdges = useMemo(() => routeEdges(focusedEdges, nodes), [focusedEdges, nodes]);

  /* ── 連線面板顯示兩端名稱；vmid 為 null 代表網際網路 ── */
  const resolveName = useCallback(
    (vmid) => {
      if (vmid === null || vmid === undefined) return t("GatewayNode.internet");
      const hit = (topology?.nodes ?? []).find((n) => n.vmid === vmid);
      return hit?.name ?? `vmid:${vmid}`;
    },
    [t, topology],
  );

  /* ── 對話框送出成功（連線或自訂規則都由對話框自己呼叫 API）── */
  const handleDialogDone = () => {
    setShowDialog(false);
    refreshTopology();
  };

  /* ── 刪除邊：先確認再送出；送出期間上鎖，連按兩下不會送兩筆 ── */
  const requestDeleteEdge = async (edge) => {
    if (!edge || deletingEdgeRef.current) return;
    const ports = edge.ports?.length > 0 ? portLabel(edge.ports) : "";
    /* 後端刪 VM 對 VM 的連線會把反方向的規則一起刪（ports: null 是全部），
       圖上卻是兩條各標「單向」的線：確認框要把反方向的 port 一併列出，
       免得使用者以為只刪點到的那一條 */
    const reverse = edge.source_vmid !== null && edge.source_vmid !== undefined
      && edge.target_vmid !== null && edge.target_vmid !== undefined
      ? (topology?.edges ?? []).find((candidate) => (
        !candidate.topology_managed
        && candidate.source_vmid === edge.target_vmid && candidate.target_vmid === edge.source_vmid
      ))
      : null;
    const lines = [t("FirewallPage.deleteConnectionConfirm")];
    if (ports) lines.push(ports);
    if (reverse) {
      const reversePorts = reverse.ports?.length > 0 ? portLabel(reverse.ports) : "";
      lines.push(reversePorts
        ? t("FirewallPage.deleteConnectionReverse", {
          source: resolveName(reverse.source_vmid),
          target: resolveName(reverse.target_vmid),
          ports: reversePorts,
        })
        : t("FirewallPage.deleteConnectionReverseAll", {
          source: resolveName(reverse.source_vmid),
          target: resolveName(reverse.target_vmid),
        }));
    }
    const ok = await confirm({
      title: t("FirewallPage.deleteConnectionTitle"),
      message: lines.join("\n"),
      confirmText: t("FirewallPage.delete"),
      cancelText: t("FirewallPage.cancel"),
      danger: true,
    });
    if (!ok) return;
    deletingEdgeRef.current = true;
    setDeletingEdgeKey(edgeKeyOf(edge));
    try {
      await deleteConnection({
        source_vmid: edge.source_vmid,
        target_vmid: edge.target_vmid,
        ports: null,
      });
      /* 只在目前選的還是這條線時才關面板，使用者等刪除期間點開的另一條線不該被關掉；
         同一對機器可能同時有受管與手動兩條線，比對要用分辨受管的 key */
      setSelectedEdge((prev) => (
        prev && prev.edge && edgeKeyOf(prev.edge) === edgeKeyOf(edge) ? null : prev
      ));
      refreshTopology();
    } catch (err) {
      toast.error(err?.message ?? t("FirewallPage.deleteFailed"));
      /* 失敗或逾時時前半的清理可能已經生效：重抓拓撲與規則快取，
         免得畫面停在刪除前的舊狀態 */
      refreshTopology();
    } finally {
      deletingEdgeRef.current = false;
      setDeletingEdgeKey(null);
    }
  };

  /* 刪線要同時改兩端的規則：任一端是不能管的機器（學生自己的課堂機）就不給刪除鈕，
     在面板上講原因，不必等按下去才吃 403 */
  const edgeLockedHint = (edge) => {
    if (!edge || edge.topology_managed) return "";
    const locked = [edge.source_vmid, edge.target_vmid]
      .filter((vmid) => vmid !== null && vmid !== undefined)
      .map((vmid) => (topology?.nodes ?? []).find((n) => n.vmid === vmid))
      .find((node) => node && !canManageNode(node));
    return locked ? t("FirewallPage.readOnlyEdge", { name: locked.name }) : "";
  };

  /* 編輯對外服務：入站、非環境模板管理、而且能管理目標機器才給（課堂機對學生唯讀） */
  const canEditService = (edge) => {
    if (!edge || edge.source_vmid !== null || edge.target_vmid == null || edge.topology_managed) return false;
    const target = (topology?.nodes ?? []).find((n) => n.vmid === edge.target_vmid);
    return Boolean(target) && canManageNode(target);
  };

  /* ── 對外網址的搜尋引擎收錄：只有網際網路入站、而且能管理目標機器才給開關（課堂機對學生唯讀） ── */
  const canToggleIndexing = (edge) => {
    if (!edge || edge.source_vmid !== null) return false;
    const target = (topology?.nodes ?? []).find((n) => n.vmid === edge.target_vmid);
    return Boolean(target) && canManageNode(target);
  };

  /* 一切換就送出；成功後就地改掉面板上的值（面板拿的是點選當下的快照），再重抓拓撲 */
  const toggleIndexing = async (port, next) => {
    const edge = selectedEdge?.edge;
    if (!edge || indexingBusy) return;
    setIndexingBusy(true);
    try {
      await setServiceIndexing(edge.target_vmid, port.port, next);
      setSelectedEdge((sel) => (sel?.edge === edge ? { ...sel, edge: withPortIndexing(edge, port, next) } : sel));
      toast.success(t(next ? "FirewallPage.indexingAllowed" : "FirewallPage.indexingBlocked"));
      refreshTopology();
    } catch (err) {
      toast.error(err?.message ?? t("FirewallPage.indexingFailed"));
      /* 失敗時後端可能已經改了一半：重抓拓撲，面板不要停在送出前的狀態 */
      refreshTopology();
    } finally {
      setIndexingBusy(false);
    }
  };

  /* 已有拓撲時重新載入不卸載整張圖（規則面板、連線面板一併保留） */
  const contentView = topologyView({ loading, error, topology });

  return (
    <div className={styles.page}>
      {/* ── Header ── */}
      <PageHeader title={t("FirewallPage.title")}>
        <div className={styles.headerActions}>
          <button
            type="button"
            className={styles.btnPrimary}
            onClick={() => { setDialogPreset(null); setShowDialog(true); }}
            data-guide="firewall-create"
          >
            <MIcon name="add" size={16} />
            {t("FirewallPage.addConnection")}
          </button>
        </div>
      </PageHeader>

      {/* ── Content ── */}
      <div className={styles.content}>
        {contentView === "spinner" && (
          <div className={styles.centerState}>
            <LoadingState text={t("FirewallPage.loadingTopology")} />
          </div>
        )}

        {contentView === "error" && (
          <div className={styles.centerState}>
            <MIcon name="error_outline" size={36} />
            <span>{error}</span>
            {/* 不直接綁 refetch：它會把 MouseEvent 當成選項物件 */}
            <button type="button" className={styles.btnSecondary} onClick={() => topologyLoad.retry()}>
              {t("FirewallPage.retry")}
            </button>
          </div>
        )}

        {contentView === "graph" && (
          <div
            ref={setFlowWrapEl}
            className={`${styles.flowWrap} ${connecting || guideActive ? styles.connecting : ""}`}
            data-guide="firewall-map"
            /* 小地圖在畫布右下角時，左下的圖例與提示要讓出那一塊（見 .bottomStack） */
            data-minimap={showMiniMap && !narrow && nodes.length > 0 ? "corner" : undefined}
            style={toolbarHeight > 0 ? { "--firewall-toolbar-h": `${toolbarHeight}px` } : undefined}
          >
            {guideActive && nodes.length === 0 && (
              <div className={styles.guideTopologyDemo} aria-label={t("FirewallPage.guideDemoAriaLabel")}>
                <div className={`${styles.guideDemoNode} ${styles.guideDemoNodeA}`}>
                  <span className={styles.guideDemoHandleIn} data-firewall-handle="target" />
                  <MIcon name="terminal" size={23} /><strong>demo-web-01</strong><small>10.20.0.24</small>
                  <span className={styles.guideDemoHandleOut} data-firewall-handle="source" data-guide="firewall-drag-start" />
                </div>
                <div className={`${styles.guideDemoNode} ${styles.guideDemoNodeB}`}>
                  <span className={styles.guideDemoHandleIn} data-firewall-handle="target" data-guide="firewall-drag-end" />
                  <MIcon name="storage" size={23} /><strong>demo-db-01</strong><small>10.20.0.31</small>
                  <span className={styles.guideDemoHandleOut} data-firewall-handle="source" />
                </div>
                <span className={styles.guideDemoBadge}>{t("FirewallPage.guideDemoBadge")}</span>
              </div>
            )}
            <ReactFlow
              nodes={nodes}
              edges={routedEdges}
              onNodesChange={handleNodesChange}
              onEdgesChange={onEdgesChange}
              onNodeDragStart={onNodeDragStart}
              onNodeDragStop={onNodeDragStop}
              onNodeClick={onNodeClick}
              onPaneClick={onPaneClick}
              onConnect={onConnect}
              onConnectStart={() => setConnecting(true)}
              onConnectEnd={() => setConnecting(false)}
              isValidConnection={isValidConnection}
              connectionRadius={36}
              onInit={(instance) => { rfInstance.current = instance; }}
              nodeTypes={NODE_TYPES}
              edgeTypes={EDGE_TYPES}
              deleteKeyCode={null}
              fitView
              fitViewOptions={{ padding: FIT_PADDING, maxZoom: FIT_MAX_ZOOM }}
              /* 選到的連線維持原本的層次，不浮到卡片上面 */
              elevateEdgesOnSelect={false}
              forceColorMode={theme}
              proOptions={{ hideAttribution: true }}
            >
              <Background variant={BackgroundVariant.Dots} gap={20} size={1} />
              <Controls />
              {/* 桌機：小地圖在右下角。窄版手動打開時改排在圖例上方（見左下的 bottomStack） */}
              {showMiniMap && !narrow && nodes.length > 0 && <MiniMap zoomable pannable />}


              <Panel position="top-left">
                <div className={styles.toolbarStack} ref={setToolbarEl}>
                  <div className={styles.toolbar} data-guide="firewall-tools">
                    <button
                      type="button"
                      className={styles.toolbarBtn}
                      onClick={autoArrange}
                    >
                      {/* 分組模式位置由程式算，這顆只是丟掉拖過的群組位置 */}
                      <MIcon name={grouped ? "restart_alt" : "dashboard"} size={16} />
                      {t(grouped ? "FirewallPage.resetLayout" : "FirewallPage.autoArrange")}
                    </button>
                    {/* 分組：班級／機器類型各包成一個群組框，可收合（機器多時預設分組） */}
                    <button
                      type="button"
                      className={`${styles.toolbarBtn} ${grouped ? styles.toolbarBtnActive : ""}`}
                      aria-pressed={grouped}
                      onClick={handleGroupedToggle}
                    >
                      <MIcon name={grouped ? "workspaces" : "scatter_plot"} size={16} />
                      {t("FirewallPage.groupToggle")}
                    </button>
                    <button
                      type="button"
                      className={`${styles.toolbarBtn} ${showLabels ? styles.toolbarBtnActive : ""}`}
                      onClick={() => setShowLabels((v) => !v)}
                    >
                      <MIcon name={showLabels ? "label" : "label_off"} size={16} />
                      {t("FirewallPage.connectionLabels")}
                    </button>
                    <button
                      type="button"
                      className={`${styles.toolbarBtn} ${showInternet ? styles.toolbarBtnActive : ""}`}
                      onClick={toggleInternet}
                    >
                      <MIcon name={showInternet ? "public" : "public_off"} size={16} />
                      {t("FirewallPage.internetLines")}
                    </button>
                    <button
                      type="button"
                      className={`${styles.toolbarBtn} ${showMiniMap ? styles.toolbarBtnActive : ""}`}
                      aria-pressed={showMiniMap}
                      onClick={() => setMiniMapPref(!showMiniMap)}
                    >
                      <MIcon name={showMiniMap ? "map" : "location_off"} size={16} />
                      {t("FirewallPage.miniMap")}
                    </button>
                    {/* 只看有暴露面的機器（網際網路開進來的）：防火牆頁真正該盯的就是這些 */}
                    <button
                      type="button"
                      className={`${styles.toolbarBtn} ${onlyExposed ? styles.toolbarBtnActive : ""}`}
                      aria-pressed={onlyExposed}
                      onClick={() => setOnlyExposed((v) => !v)}
                    >
                      <MIcon name={onlyExposed ? "filter_alt" : "filter_alt_off"} size={16} />
                      {t("FirewallPage.onlyExposed")}
                    </button>
                  </div>

                </div>
              </Panel>

              {/* 篩選列放右上角，跟左上的工具列分開；選了機器時規則面板會佔住右上，
                  篩選列改排到工具列下方（往左讓位會跟工具列撞在一起） */}
              <Panel
                position="top-right"
                className={`${styles.filterPanel} ${rulesPanel.open || filterCramped ? styles.filterPanelBelow : ""}`}
              >
                {/* 篩選列：搜尋名稱／IP、只看某個群組，兩個控制項各自成框 */}
                <div className={styles.filterBar} role="search" ref={setFilterBarEl}>
                  <label className={styles.filterSearch}>
                    <MIcon name="search" size={16} />
                    <input
                      type="search"
                      value={query}
                      onChange={(e) => setQuery(e.target.value)}
                      placeholder={t("FirewallPage.searchPlaceholder")}
                      aria-label={t("FirewallPage.searchPlaceholder")}
                    />
                  </label>
                  {groupOptions.length > 1 && (
                    <select
                      className={styles.filterSelect}
                      value={activeGroupFilter}
                      onChange={(e) => setGroupFilter(e.target.value)}
                      aria-label={t("FirewallPage.groupFilterLabel")}
                    >
                      <option value="">{t("FirewallPage.groupFilterAll")}</option>
                      {groupOptions.map((key) => (
                        <option key={key} value={key}>{groupName(key)}</option>
                      ))}
                    </select>
                  )}
                </div>
              </Panel>

              <Panel position="bottom-left" style={{ marginLeft: 60 }}>
                <div className={styles.bottomStack}>
                  {/* 窄版手動打開的小地圖：排在圖例上方，跟圖例、提示同一疊，不互相遮住 */}
                  {showMiniMap && narrow && nodes.length > 0 && (
                    <MiniMap zoomable pannable className={styles.miniMapInline} />
                  )}
                  {/* 有機器被篩掉時講出台數，不然會以為機器不見了 */}
                  {filtersActive && viewSummary.visible > 0 && viewSummary.visible < viewSummary.total && (
                    <div className={styles.canvasNote}>
                      <MIcon name="filter_alt" size={14} />
                      {t("FirewallPage.hiddenCount", { count: viewSummary.total - viewSummary.visible })}
                      <button type="button" onClick={clearFilters}>{t("FirewallPage.clearFilters")}</button>
                    </div>
                  )}
                  {/* 選中機器時其他線被藏起來了，講明原因，不然會以為連線不見了 */}
                  {selectedNode && (
                    <div className={styles.canvasNote}>
                      <MIcon name="filter_center_focus" size={14} />
                      {t("FirewallPage.focusNote", { name: selectedNode.data.name })}
                      <button type="button" onClick={clearNodeSelection}>{t("FirewallPage.clearFocus")}</button>
                    </div>
                  )}
                  {/* 線的顏色本來只寫在程式碼註解裡，圖上沒有任何地方解釋 */}
                  <div className={styles.legend}>
                    <span className={styles.legendItem}>
                      <i className={`${styles.legendLine} ${styles.legendInbound}`} />
                      {t("FirewallPage.legendInbound")}
                    </span>
                    {/* 上網線藏起來時，圖例的「對外連線」變淡，提醒圖上少了這種線 */}
                    <span className={`${styles.legendItem} ${showInternet ? "" : styles.legendItemHidden}`}>
                      <i className={`${styles.legendLine} ${styles.legendOutbound}`} />
                      {t("FirewallPage.legendOutbound")}
                    </span>
                    <span className={styles.legendItem}>
                      <i className={`${styles.legendLine} ${styles.legendInternal}`} />
                      {t("FirewallPage.legendInternal")}
                    </span>
                  </div>
                  {narrow ? (
                    /* 窄版：提示收成一行、寫不下的截掉，點一下展開全文，再點收起 */
                    <button
                      type="button"
                      className={`${styles.hint} ${styles.hintToggle} ${hintOpen ? styles.hintOpen : ""}`}
                      aria-expanded={hintOpen}
                      onClick={() => setHintOpen((open) => !open)}
                    >
                      <span className={styles.hintText}>{t("FirewallPage.hint")}</span>
                      <MIcon name="expand_more" size={16} />
                    </button>
                  ) : (
                    <p className={styles.hint}>
                      {t("FirewallPage.hint")}
                    </p>
                  )}
                </div>
              </Panel>
            </ReactFlow>

            {/* 畫布空狀態：共用 EmptyState 置中浮在畫布上（放在 ReactFlow 外，才不會跟工具列擠在頂端） */}
            {viewSummary.total > 0 && viewSummary.visible === 0 && (
              <div className={styles.emptyOverlay}>
                <EmptyState
                  icon="filter_alt_off"
                  title={t("FirewallPage.noMatch")}
                  action={<button type="button" className={styles.btnSecondary} onClick={clearFilters}><MIcon name="filter_alt_off" size={16} />{t("FirewallPage.clearFilters")}</button>}
                />
              </div>
            )}
            {/* 看全部機器是不是零台，不看畫面上的節點數（篩光時節點也是零，但那是上面那個空狀態） */}
            {viewSummary.total === 0 && !guideActive && (
              <div className={styles.emptyOverlay}>
                <EmptyState icon="security" title={t("FirewallPage.emptyTitle")} description={t("FirewallPage.emptyDesc")} />
              </div>
            )}

            {rulesPanel.open && (
              <RulesPanel
                key={rulesPanel.item.id}
                node={{
                  vmid: Number(rulesPanel.item.id),
                  name: rulesPanel.item.data.name,
                  machine_kind: rulesPanel.item.data.machine_kind,
                  teaching_class_name: rulesPanel.item.data.teaching_class_name,
                  /* 拓撲標了讀取失敗就帶進面板：面板自行重抓選項與規則，
                     失敗時顯示錯誤而不是把預設值當成防火牆關閉 */
                  firewall_read_failed: rulesPanel.item.data.firewall_read_failed === true,
                }}
                canManage={canManageNode(rulesPanel.item.data)}
                closing={rulesPanel.closing}
                onClose={clearNodeSelection}
                onChanged={() => refreshTopology()}
              />
            )}

            {detailPanel.open && (
              <ConnectionDetailPanel
                edge={detailPanel.item.edge}
                resolveName={resolveName}
                closing={detailPanel.closing}
                onClose={() => setSelectedEdge(null)}
                onDelete={edgeLockedHint(detailPanel.item.edge) || deletingEdgeKey !== null
                  ? undefined
                  : requestDeleteEdge}
                onEditService={canEditService(detailPanel.item.edge)
                  ? (port) => setEditTarget({
                    vmid: detailPanel.item.edge.target_vmid,
                    service: { ...port, mode: portMode(port) },
                  })
                  : undefined}
                lockedHint={deletingEdgeKey !== null
                  ? (deletingEdgeKey === edgeKeyOf(detailPanel.item.edge)
                    ? t("FirewallPage.deletingConnection")
                    : t("FirewallPage.deletingOtherConnection"))
                  : edgeLockedHint(detailPanel.item.edge)
                    || (detailPanel.item.edge.topology_managed ? t("ConnectionPanel.lockedManaged") : "")}
                onToggleIndexing={canToggleIndexing(detailPanel.item.edge) ? toggleIndexing : undefined}
                indexingBusy={indexingBusy}
              />
            )}
          </div>
        )}
      </div>

      {/* ── 新增連線／自訂規則 Dialog（與資源頁共用同一份） ── */}
      {connDialog.open && (
        <ConnectionDialog
          key={dialogPreset ? `${dialogPreset.source}->${dialogPreset.target}` : "manual"}
          nodes={vmNodes}
          initialSource={dialogPreset?.source}
          initialTarget={dialogPreset?.target}
          onDone={handleDialogDone}
          onChanged={() => refreshTopology()}
          onClose={() => setShowDialog(false)}
          closing={connDialog.closing}
        />
      )}

      {/* ── 編輯既有對外服務（預填該 port，送出走替換端點） ── */}
      {editDialog.open && editDialog.item && (
        <ConnectionDialog
          key={`edit-${editDialog.item.vmid}-${editDialog.item.service.port}-${editDialog.item.service.protocol ?? "tcp"}`}
          fixedVmid={editDialog.item.vmid}
          service={editDialog.item.service}
          onDone={() => { setEditTarget(null); refreshTopology(); }}
          onChanged={() => refreshTopology()}
          onClose={() => setEditTarget(null)}
          closing={editDialog.closing}
        />
      )}

    </div>
  );
}
