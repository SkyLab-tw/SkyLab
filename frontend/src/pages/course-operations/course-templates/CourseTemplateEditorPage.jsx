import { useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import {
  Background,
  BackgroundVariant,
  Controls,
  Panel,
  ReactFlow,
  useNodesState,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useTranslation } from "react-i18next";
import LoadingState from "../../../components/LoadingState/LoadingState";
import MIcon from "../../../components/MIcon";
import { useConfirm } from "../../../components/ConfirmDialog/ConfirmProvider";
import { CourseEnvironmentsService } from "../../../services/courseEnvironments";
import { downloadBlob, isNotFound } from "../../../services/api";
import { usableZones, useReverseProxySetupContextQuery } from "../../../queries/reverseProxy";
import { useCourseEnvironmentCacheUpdater, useCourseEnvironmentQuery } from "../../../queries/courseEnvironments";
import { useLxcOsImagesQuery, useVmOsTemplatesQuery } from "../../../queries/resources";
import { useTemplatesQuery } from "../../../queries/templates";
import { focusInvalidField } from "../../../utils/focusField";
import { joinList } from "../../../utils/joinList";
import { randomUuid } from "../../../utils/randomUuid";
import { uploadSequentially } from "../../../utils/uploadSequentially";
import { useToast } from "../../../hooks/useToast";
import { useTrashedToast } from "../../../hooks/useTrashedToast";
import { useLoadError } from "../../../hooks/useQueryLoadState";
import useDialogPresence from "../../../hooks/useDialogPresence";
import EmptyState from "../../../components/EmptyState/EmptyState";
import ErrorState from "../../../components/ErrorState/ErrorState";
import FileDropzone from "../../../components/FileDropzone/FileDropzone";
import ConnectionEdge from "../../network/firewall/edges/ConnectionEdge";
import GatewayNode from "../../network/firewall/nodes/GatewayNode";
import ConnectionDetailPanel from "../../network/firewall/ConnectionDetailPanel";
import fwStyles from "../../network/firewall/FirewallPage.module.scss";
import { ThemeContext } from "../../../contexts/ThemeContext";
import NodeHandles from "../../network/firewall/nodes/NodeHandles";
import { routeEdges } from "../../network/firewall/utils/buildFlow";
import { applyMoves, settleDraggedNodes } from "../../network/firewall/utils/nodeSpacing";
import ConnectionDialog, { INTERNET_KEY } from "../../../components/ConnectionDialog/ConnectionDialog";
import { INTENT } from "../../../components/ConnectionDialog/intents";
import { frozenTopologyLayout, peerDetailPort, peerEdgeLabel, publicationDetailPort, publicationLabel } from "../courseTopology";
import styles from "../CourseOperations.module.scss";
import PageHeader from "../../../components/PageHeader/PageHeader";
import Stepper from "../../../components/Stepper/Stepper";
import i18n from "../../../i18n";
import { AuthStorage } from "../../../services/auth";
import { createEnvironmentAutosave } from "./environmentAutosave";
import useAiScreen from "../../../hooks/useAiScreen";
import { useUnsavedChanges, useUnsavedChangesGuard } from "../../../contexts/UnsavedChangesContext";

const TABS = [
  ["basic", "CourseTemplateEditorPage.tabBasicLabel"],
  ["machines", "CourseTemplateEditorPage.tabMachinesLabel"],
];

function makeEmptyTemplate() {
  return { id: "new", name: "", description: "", usageScope: "course", status: "draft", classes: 0, updatedAt: i18n.t("CourseTemplateEditorPage.notSavedYet", { ns: "teaching" }), nodes: [], edges: [], publications: [], peerPolicy: "explicit" };
}

const EMPTY = Object.freeze([]);

/**
 * 一次編輯階段要載入哪個既有環境：路由上的 id，或「新增」頁的暫存草稿已經自動儲存過、拿到的 id。
 * 草稿在階段開始時讀一次就固定，編輯中草稿寫回 sessionStorage 的新 id 不會讓它跟著變。
 */
function createLoadSession(templateId, draft) {
  const existingId = templateId || (draft?.id !== "new" && draft?.id) || null;
  return { templateId, draft, existingId };
}

/* PVE 範本只取已就緒的；沒有就緒的時候說明原因（處理中／失敗）。模組層級的函式讓 select 結果能被快取 */
function selectTemplateSources(result) {
  const rows = result?.data ?? result ?? [];
  const ready = rows.filter((item) => item.status === "ready");
  let state = "ready";
  if (!ready.length) {
    if (rows.some((item) => item.status === "creating" || item.status === "updating")) state = "processing";
    else if (rows.some((item) => item.status === "failed")) state = "failed";
    else state = "none";
  }
  return { ready, state };
}

/* 課程環境只有「開放服務」與「互通」：上網預設全開、自己寫規則沒有可樣板化的語意 */
const COURSE_INTENTS = [INTENT.PUBLISH, INTENT.PEER];
/* 網際網路節點沒有存到版本裡，位置放元件內；預設在三台機器的右側 */
const INTERNET_POSITION = { x: 60 + 3 * 300, y: 120 };

/** 規格滑桿範圍；後端上限為 64 核 / 128 GB RAM / 2000 GB Disk，這裡取教學情境的保守值。 */
const CPU_RANGE = [1, 32];
const MEMORY_RANGE = [1, 64];
const LXC_DISK_RANGE = [1, 1000];
const VM_DISK_RANGE = [10, 1000];

/** 發布時後端 EnvironmentCreate／EnvironmentNodeIn 的上限（backend/app/schemas/course_environment.py）；
    前端先擋，改一邊要改另一邊。 */
const MAX_MACHINES = 3;
const MAX_CONNECTIONS = 6;
const MAX_PUBLICATIONS = 6;
const MACHINE_NAME_MAX_LENGTH = 255;
const MACHINE_ROLE_MAX_LENGTH = 120;
const ENV_NAME_MAX_LENGTH = 255;
const ENV_DESCRIPTION_MAX_LENGTH = 2000;

/** 一條連線實際授予的方向：單向一個，雙向兩個。 */
function edgeGrants(edge) {
  const pairs = [[edge.source, edge.target]];
  if (edge.direction === "bidirectional") pairs.push([edge.target, edge.source]);
  return pairs.map(([source, target]) => ({ source, target, protocol: edge.protocol, port: edge.port }));
}

/**
 * 這條連線是否與既有連線重疊。
 * 比對授予的方向而非欄位組合，才抓得到「A→B 單向」被「A↔B 雙向」涵蓋、
 * 以及「A↔B」與「B↔A」其實是同一件事。舊資料的 "any" 不分協定與 port。
 */
function overlapsExistingEdge(candidate, existingEdges) {
  const wanted = edgeGrants(candidate);
  return existingEdges.some((edge) => edge.id !== candidate.id && edgeGrants(edge).some((granted) => wanted.some((want) => (
    granted.source === want.source
    && granted.target === want.target
    && (granted.protocol === "any" || want.protocol === "any"
      || (granted.protocol === want.protocol && Number(granted.port) === Number(want.port)))
  ))));
}

/** LXC 映像是 tarball，檔名直接當機器名稱又臭又長，去掉封裝副檔名。 */
function stripImageExtension(name) {
  return String(name).replace(/\.tar(\.(gz|xz|zst|bz2|lzo))?$/i, "");
}

/* 節點長得跟防火牆拓撲的 VMNode 一樣：狀態點、名稱、副標、型別圖示、右上角對外數。
   模板機器還沒開出來，狀態點用中性色；副標放規格取代 IP。 */
function TopologyMachineNode({ data, selected }) {
  const node = data.node;
  const exposed = data.exposedCount ?? 0;
  const spec = `${node.cpu} CPU · ${node.memory} GB · ${node.disk} GB`;
  return <div className={`${fwStyles.vmNode} ${styles.courseMachineNode} ${data.frozen ? styles.courseMachineNodeFrozen : ""} ${selected ? fwStyles.nodeSelected : ""}`}>
    <NodeHandles dragStartSide="right" />
    <div className={fwStyles.vmStatus} style={{ background: "var(--color-status-neutral)" }} />
    <div className={fwStyles.vmInfo}>
      <span className={fwStyles.vmName} title={node.name}>{node.name}</span>
      {/* 副標只寫規格；角色與完整規格放滑過提示（規格太長被截斷時也看得到） */}
      <span className={`${fwStyles.vmMeta} ${styles.courseMachineMeta}`} title={node.role ? `${node.role} · ${spec}` : spec}>{spec}</span>
    </div>
    <MIcon name={node.type === "lxc" ? "terminal" : "dns"} size={15} />
    {exposed > 0 && <span className={fwStyles.exposedBadge}><MIcon name="public" size={11} />{exposed}</span>}
  </div>;
}

const TOPOLOGY_NODE_TYPES = { courseMachine: TopologyMachineNode, gateway: GatewayNode };
const TOPOLOGY_EDGE_TYPES = { connection: ConnectionEdge };





function formatFileSize(bytes) {
  const size = Number(bytes ?? 0);
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${Math.round(size / 1024)} KB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

/* locked：暫時不能改（含草稿儲存中）；frozen：已發布、機器設定凍結，畫布當唯讀圖顯示 */
/* focusRequest：發布前檢查擋下時由頁面送來 { nodeId, field: "name" | "role", key }，選中那台並把游標放進該欄位 */
function MachineEditor({ value, edges, publications, onChange, onEdgesChange, onPublicationsChange, pveTemplates, vmImages, lxcImages, zones, sourceNotice, locked = false, frozen = false, actions = null, focusRequest = null, handledFocusKey = null, onFocusHandled = null }) {
  const { t } = useTranslation("teaching");
  const [sourceMode, setSourceMode] = useState("template");
  const [sourceId, setSourceId] = useState("");
  const [customType, setCustomType] = useState("qemu");
  const [selectedNodeId, setSelectedNodeId] = useState("");
  const [selectedEdgeId, setSelectedEdgeId] = useState("");
  const [selectedPublicationId, setSelectedPublicationId] = useState("");
  /* 上網線（機器 → 網際網路）是預設策略，不是規則：每台都有一條，全畫出來會淹掉
     互通與對外服務，所以跟防火牆頁一樣預設藏起來，要看再開 */
  const [selectedOutboundKey, setSelectedOutboundKey] = useState("");
  const [showInternet, setShowInternet] = useState(false);
  const [flowNodes, setFlowNodes, onFlowNodesChange] = useNodesState([]);
  const [internetPosition, setInternetPosition] = useState(INTERNET_POSITION);
  const [topologyNotice, setTopologyNotice] = useState("");
  /* 與防火牆頁同一個連線對話框：拉線帶入兩端，或按「新增連線」從選意圖開始 */
  const [dialog, setDialog] = useState(null); // { initialSource, initialTarget, service, publicationId }
  const dialogPresence = useDialogPresence(dialog);
  /* 畫布配色跟防火牆頁一樣跟著主題；沒有 provider（測試）就當淺色 */
  const theme = useContext(ThemeContext)?.theme ?? "light";
  const sourceOptions = sourceMode === "template" ? pveTemplates : (customType === "lxc" ? lxcImages : vmImages);
  const atLimit = value.length >= MAX_MACHINES;
  /* 連線與對外服務各有上限，共用同一個「新增連線」對話框：滿了的那種在選意圖時就反灰並寫原因，
     兩種都滿才把按鈕整顆停用（比照機器的「已達上限」），不必填完對話框才被擋 */
  const edgesFull = edges.length >= MAX_CONNECTIONS;
  const publicationsFull = publications.length >= MAX_PUBLICATIONS;
  const connectionsAtLimit = edgesFull && publicationsFull;
  const unavailableIntents = useMemo(() => ({
    ...(edgesFull ? { [INTENT.PEER]: t("CourseTemplateEditorPage.tooManyConnections", { max: MAX_CONNECTIONS }) } : {}),
    ...(publicationsFull ? { [INTENT.PUBLISH]: t("CourseTemplateEditorPage.tooManyPublications", { max: MAX_PUBLICATIONS }) } : {}),
  }), [edgesFull, publicationsFull, t]);
  const nameInputRef = useRef(null);
  const roleInputRef = useRef(null);
  /* 對話框的機器清單：模板沒有 vmid，只認 node key */
  const dialogNodes = useMemo(() => value.map((node) => ({ key: String(node.id), vmid: null, name: node.name })), [value]);

  function selectNode(nodeId) { setSelectedNodeId(nodeId); setSelectedEdgeId(""); setSelectedPublicationId(""); setSelectedOutboundKey(""); }
  function selectEdge(edgeId) { setSelectedEdgeId(edgeId); setSelectedNodeId(""); setSelectedPublicationId(""); setSelectedOutboundKey(""); }
  function selectPublication(publicationId) { setSelectedPublicationId(publicationId); setSelectedNodeId(""); setSelectedEdgeId(""); setSelectedOutboundKey(""); }
  function selectOutbound(nodeKey) { setSelectedOutboundKey(nodeKey); setSelectedNodeId(""); setSelectedEdgeId(""); setSelectedPublicationId(""); }
  /* 發布前檢查擋下：先選中那台（檢查器換成它），下一次畫完再把游標放進缺的欄位。
     已處理過的 key 要記在頁面層：切到別的分頁會卸載這個元件，放在這裡的 ref 會跟著消失，
     重新掛載後同一筆要求又會選中、聚焦一次。 */
  const handledFocusKeyRef = useRef(null);
  const isFocusHandled = (key) => handledFocusKeyRef.current === key || handledFocusKey === key;
  useEffect(() => {
    if (!focusRequest || isFocusHandled(focusRequest.key)) return;
    setSelectedNodeId(focusRequest.nodeId);
    setSelectedEdgeId("");
    setSelectedPublicationId("");
    setSelectedOutboundKey("");
  }, [focusRequest, handledFocusKey]);
  useEffect(() => {
    if (!focusRequest || isFocusHandled(focusRequest.key)) return;
    if (selectedNodeId !== focusRequest.nodeId) return;
    handledFocusKeyRef.current = focusRequest.key;
    onFocusHandled?.(focusRequest.key);
    focusInvalidField(focusRequest.field === "role" ? roleInputRef.current : nameInputRef.current);
  }, [focusRequest, selectedNodeId, handledFocusKey, onFocusHandled]);

  function toggleInternet() {
    const next = !showInternet;
    setShowInternet(next);
    if (!next && selectedOutboundKey) selectNode("");
  }

  function addMachine() {
    if (atLimit || !sourceId) return;
    const nodeId = `node-${Date.now()}`;
    if (sourceMode === "template") {
      const source = pveTemplates.find((item) => String(item.id) === sourceId);
      if (!source) return;
      onChange([...value, {
        id: nodeId, sourceType: "template", sourceTemplateId: source.id, name: source.name, role: t("CourseTemplateEditorPage.defaultMachineRole"),
        type: String(source.resource_type).toLowerCase() === "lxc" ? "lxc" : "qemu", image: source.name, cpu: source.default_cores ?? 2,
        memory: Math.max(1, Math.round((source.default_memory ?? 2048) / 1024)), disk: source.default_disk ?? 24,
        network: "lab-net", icon: "dns", positionX: 60 + value.length * 260, positionY: 120,
      }]);
    } else {
      const source = (customType === "lxc" ? lxcImages : vmImages).find((item) => String(item.value) === sourceId);
      if (!source) return;
      onChange([...value, {
        id: nodeId, sourceType: "custom", sourceTemplateId: null, customImageRef: source.value,
        customUsername: "student", customUnprivileged: true,
        name: source.name, role: t("CourseTemplateEditorPage.defaultMachineRole"), type: customType, image: source.label,
        cpu: customType === "lxc" ? 2 : (source.cores ?? 2),
        memory: customType === "lxc" ? 2 : Math.max(1, Math.round((source.memoryMb ?? 2048) / 1024)),
        disk: customType === "lxc" ? 8 : Math.max(VM_DISK_RANGE[0], source.diskGb ?? 20),
        network: "lab-net", icon: "dns",
        positionX: 60 + value.length * 260, positionY: 120,
      }]);
    }
    selectNode(nodeId);
    setSourceId("");
  }

  function removeMachine(nodeId) {
    onChange(value.filter((item) => item.id !== nodeId));
    onEdgesChange(edges.filter((edge) => edge.source !== nodeId && edge.target !== nodeId));
    onPublicationsChange(publications.filter((item) => item.nodeKey !== nodeId));
    selectNode("");
  }

  function removePublication(publicationId) {
    onPublicationsChange(publications.filter((item) => item.id !== publicationId));
    if (selectedPublicationId === publicationId) selectNode("");
  }


  /** 拉線：機器 → 機器是互通；碰到網際網路（不管哪個方向）都是開放服務。 */
  function connect(connection) {
    if (locked || connection.source === connection.target) return;
    const touchesInternet = connection.source === INTERNET_KEY || connection.target === INTERNET_KEY;
    const machine = connection.source === INTERNET_KEY ? connection.target : connection.source;
    const blocked = unavailableIntents[touchesInternet ? INTENT.PUBLISH : INTENT.PEER];
    if (blocked) { setTopologyNotice(blocked); return; }
    setDialog(touchesInternet
      ? { initialSource: INTERNET_KEY, initialTarget: String(machine) }
      : { initialSource: String(connection.source), initialTarget: String(connection.target) });
  }

  /** 對話框送出：不打 API，收進規格陣列；錯誤用對話框自己的訊息列顯示。 */
  function handleDialogSubmit(request) {
    if (request.kind === "inbound") {
      const nodeKey = String(request.vmKey);
      const editingId = dialog?.publicationId ?? null;
      const others = publications.filter((item) => item.id !== editingId);
      const items = request.publish.map((item, index) => ({
        id: editingId ?? `publication-${Date.now()}-${index}`,
        nodeKey,
        mode: item.mode,
        port: item.port,
        protocol: item.protocol,
        hostnamePrefix: item.hostname_prefix ?? "",
        zoneId: item.zone_id ?? "",
        enableHttps: item.enable_https !== false,
      }));
      const duplicatePort = items.find((item, index) => [...others, ...items.slice(0, index)].some((other) => other.nodeKey === item.nodeKey && Number(other.port) === Number(item.port) && other.protocol === item.protocol));
      if (duplicatePort) return { ok: false, error: { text: t("CourseTemplateEditorPage.duplicatePublicationPort", { port: duplicatePort.port }) } };
      if (others.length + items.length > MAX_PUBLICATIONS) return { ok: false, error: { text: t("CourseTemplateEditorPage.tooManyPublications", { max: MAX_PUBLICATIONS }) } };
      /* 網址前綴可以重複：開課時每條發布各自接一串不同的亂碼，不會撞網域 */
      onPublicationsChange([...others, ...items]);
      selectPublication(items[0].id);
      return { ok: true, result: { kind: "publish" } };
    }
    if (request.kind === "edge") {
      /* 課程連線一條一個 port；沒有 port 的協定（icmp）後端不收 */
      if (request.ports.some((port) => !port.port)) {
        return { ok: false, error: { text: t("CourseTemplateEditorPage.portlessUnsupported") } };
      }
      const added = request.ports.map((port, index) => ({
        id: `edge-${Date.now()}-${index}`,
        source: String(request.sourceKey),
        target: String(request.targetKey),
        direction: request.direction,
        protocol: port.protocol,
        port: port.port,
      }));
      const overlapping = added.find((edge, index) => overlapsExistingEdge(edge, [...edges, ...added.slice(0, index)]));
      if (overlapping) return { ok: false, error: { text: t("CourseTemplateEditorPage.overlappingEdgeNotice") } };
      if (edges.length + added.length > MAX_CONNECTIONS) return { ok: false, error: { text: t("CourseTemplateEditorPage.tooManyConnections", { max: MAX_CONNECTIONS }) } };
      setTopologyNotice("");
      onEdgesChange([...edges, ...added]);
      selectEdge(added[0].id);
      return { ok: true, result: { kind: "connection" } };
    }
    return { ok: false, error: { text: t("CourseTemplateEditorPage.dialogUnsupported") } };
  }

  function patchNode(nodeId, patch) {
    onChange(value.map((item) => item.id === nodeId ? { ...item, ...patch } : item));
  }


  function removeEdge(edgeId) {
    onEdgesChange(edges.filter((edge) => edge.id !== edgeId));
    selectNode("");
  }

  const selectedEdge = edges.find((edge) => edge.id === selectedEdgeId);
  const selectedPublication = publications.find((item) => item.id === selectedPublicationId);
  const selectedNode = value.find((node) => node.id === selectedNodeId) ?? value[0];
  const nameOf = (key) => (key === null || key === undefined || key === INTERNET_KEY
    ? t("GatewayNode.internet", { ns: "network" })
    : (value.find((node) => String(node.id) === String(key))?.name ?? String(key)));
  /* 點線就用防火牆頁同一個細節面板：講清楚開了什麼、往哪個方向，刪除收在裡面。
     模板上的線沒有東西可「編輯」——要改就刪掉重拉，跟防火牆頁一樣。 */
  const detail = useMemo(() => {
    if (selectedOutboundKey) {
      return {
        id: `outbound-${selectedOutboundKey}`,
        edge: { source_vmid: String(selectedOutboundKey), target_vmid: null, direction: "one_way", ports: [] },
        remove: null,
      };
    }
    if (selectedEdge) {
      return {
        id: `edge-${selectedEdge.id}`,
        edge: {
          source_vmid: String(selectedEdge.source),
          target_vmid: String(selectedEdge.target),
          direction: selectedEdge.direction,
          ports: [peerDetailPort(selectedEdge)],
        },
        remove: () => removeEdge(selectedEdge.id),
      };
    }
    if (selectedPublication) {
      return {
        id: `publication-${selectedPublication.id}`,
        edge: {
          source_vmid: null,
          target_vmid: String(selectedPublication.nodeKey),
          direction: "one_way",
          ports: [publicationDetailPort(selectedPublication, zones)],
        },
        remove: () => removePublication(selectedPublication.id),
      };
    }
    return null;
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedEdge, selectedPublication, selectedOutboundKey, zones]);
  const detailPanel = useDialogPresence(detail, 220);
  // 規格只在草稿可調：已發布版本不可變（班級釘住版本，要改規格得開新版本）。
  const specLocked = locked;
  // 規格基準：範本來源以範本自身規格為錨，自訂 VM 以來源映像為錨。
  const sourceTemplate = selectedNode?.sourceType === "template"
    ? pveTemplates.find((item) => String(item.id) === String(selectedNode.sourceTemplateId))
    : null;
  const customVmImage = selectedNode?.sourceType === "custom" && selectedNode?.type !== "lxc"
    ? vmImages.find((item) => item.value === String(selectedNode.customImageRef))
    : null;
  // CPU/RAM 上下皆可調；基準值高於預設上限時把上限撐開，以免拉不回原規格。
  const baseCpu = Number(sourceTemplate?.default_cores) || 0;
  const baseMemoryGb = sourceTemplate?.default_memory
    ? Math.max(1, Math.round(Number(sourceTemplate.default_memory) / 1024))
    : 0;
  const cpuRange = [CPU_RANGE[0], Math.max(CPU_RANGE[1], baseCpu)];
  const memoryRange = [MEMORY_RANGE[0], Math.max(MEMORY_RANGE[1], baseMemoryGb)];
  // 磁碟只能往上：克隆機天生就是來源大小，PVE resize 不支援縮小。
  const isLxcNode = selectedNode?.type === "lxc";
  const diskFloor = Math.max(
    isLxcNode ? LXC_DISK_RANGE[0] : VM_DISK_RANGE[0],
    Number(sourceTemplate?.default_disk) || Number(customVmImage?.diskGb) || 0,
  );
  const diskCeiling = isLxcNode ? LXC_DISK_RANGE[1] : VM_DISK_RANGE[1];
  const diskRange = [diskFloor, Math.max(diskCeiling, diskFloor)];


  // 範本清單是非同步載入的，既有節點可能存著低於下限的磁碟值，補正一次。
  useEffect(() => {
    if (specLocked || !selectedNode || selectedNode.disk >= diskRange[0]) return;
    patchNode(selectedNode.id, { disk: diskRange[0] });
  }, [specLocked, selectedNode, diskRange[0]]);
  // 畫布節點交給 ReactFlow 自己維護：拖曳時只更新畫布，不會讓整個編輯器重繪。
  // 已在畫布上的節點沿用當下位置，避免規格變更把拖到一半的節點彈回去。
  useEffect(() => {
    setFlowNodes((previous) => {
      const placed = new Map(previous.map((item) => [item.id, item.position]));
      const exposure = new Map();
      for (const publication of publications) {
        exposure.set(publication.nodeKey, (exposure.get(publication.nodeKey) ?? 0) + 1);
      }
      const machines = value.map((node, index) => {
        const saved = {
          x: Number(node.positionX ?? (60 + index * 300)),
          y: Number(node.positionY ?? (120 + (index % 2) * 45)),
        };
        return {
          id: String(node.id),
          type: "courseMachine",
          // 沿用畫布上的當下位置；已發布的版本第一次畫時從存的座標算（下面再推開）
          position: saved,
          data: { node, exposedCount: exposure.get(node.id) ?? 0, frozen },
          selected: selectedNode?.id === node.id,
        };
      });
      /* 已發布的版本不能改，但節點仍可拖開來看（只影響畫面，不改存的座標）。
         起始位置：機器靠太近、連線標籤被隔壁那台蓋住時先推開（跟班級上課環境的唯讀圖同一套）；
         拖過的沿用畫布上的當下位置 */
      const layout = frozen ? frozenTopologyLayout(machines) : null;
      const shown = machines.map((node) => ({
        ...node,
        position: placed.get(node.id) ?? layout?.positions.get(node.id) ?? node.position,
      }));
      /* 網際網路節點跟防火牆頁一樣常駐：拖線到它就是「開放服務給外部」，
         也讓拓撲圖一眼看得出哪幾台對外 */
      return [...shown, {
        id: INTERNET_KEY,
        type: "gateway",
        position: placed.get(INTERNET_KEY) ?? layout?.internet ?? internetPosition,
        data: {},
        selected: false,
      }];
    });
  }, [value, publications, selectedNode?.id, setFlowNodes, internetPosition, frozen]);

  // 位置只在放開滑鼠時回寫，一次拖曳只產生一筆變更。
  const commitNodePositions = useCallback((_event, _node, droppedNodes) => {
    /* 放得離別台太近（徽章互壓、連線短到放不下標籤）就推開到最近的空處，存推開後的位置（跟防火牆頁同一套） */
    const { moves, dragged: draggedNodes } = settleDraggedNodes(flowNodes, droppedNodes);
    setFlowNodes((previous) => applyMoves(previous, moves));
    /* 已發布的版本：拖曳只是挪開來看，不回寫座標 */
    if (frozen) return;
    const moved = new Map(draggedNodes.map((item) => [item.id, item.position]));
    const internet = moved.get(INTERNET_KEY);
    if (internet) setInternetPosition({ x: Math.round(internet.x), y: Math.round(internet.y) });
    if ([...moved.keys()].every((id) => id === INTERNET_KEY)) return;
    onChange(value.map((node) => {
      const position = moved.get(String(node.id));
      return position
        ? { ...node, positionX: Math.round(position.x), positionY: Math.round(position.y) }
        : node;
    }));
  }, [onChange, value, flowNodes, setFlowNodes, frozen]);

  const graphEdges = useMemo(() => {
    const peerEdges = edges.map((edge) => ({
      id: edge.id,
      source: String(edge.source),
      target: String(edge.target),
      type: "connection",
      data: {
        edge: {
          course_edge_id: edge.id,
          source_vmid: String(edge.source),
          target_vmid: String(edge.target),
          direction: edge.direction,
        },
        label: peerEdgeLabel(edge.direction === "bidirectional" ? t("CourseTemplateEditorPage.directionBidirectional") : t("CourseTemplateEditorPage.directionOneWay"), edge),
        showLabel: true,
        selected: edge.id === selectedEdgeId,
        onSelect: () => selectEdge(edge.id),
        onDelete: locked ? null : () => removeEdge(edge.id),
      },
    }));
    /* 對外服務畫成「網際網路 → 機器」的入站線，與防火牆拓撲同一種語言 */
    const publicationEdges = publications.map((publication) => ({
      id: `publication-edge-${publication.id}`,
      source: INTERNET_KEY,
      target: String(publication.nodeKey),
      type: "connection",
      data: {
        edge: { course_publication_id: publication.id, source_vmid: null, target_vmid: String(publication.nodeKey) },
        label: publicationLabel(t, publication, zones),
        showLabel: true,
        selected: publication.id === selectedPublicationId,
        onSelect: () => selectPublication(publication.id),
        onDelete: locked ? null : () => removePublication(publication.id),
      },
    }));
    /* 上網線：出站綠線、不限通訊埠（標籤留空由 ConnectionEdge 補「不限通訊埠」） */
    const outboundEdges = value.map((node) => ({
      id: `outbound-${node.id}`,
      source: String(node.id),
      target: INTERNET_KEY,
      type: "connection",
      hidden: !showInternet,
      data: {
        edge: { course_outbound: String(node.id), source_vmid: String(node.id), target_vmid: null, direction: "one_way" },
        label: "",
        showLabel: true,
        selected: String(node.id) === selectedOutboundKey,
        onSelect: () => selectOutbound(String(node.id)),
      },
    }));
    return routeEdges([...peerEdges, ...publicationEdges, ...outboundEdges], flowNodes);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [value, edges, publications, zones, locked, t, selectedEdgeId, selectedPublicationId, selectedOutboundKey, showInternet, flowNodes]);

  return <section className={`${styles.card} ${styles.templateMachineWorkspace}`}>
      {sourceNotice && <p className={styles.persistentFeedback}><MIcon name="info" size={17} />{sourceNotice}</p>}
      {topologyNotice && <p className={styles.persistentFeedback}><MIcon name="info" size={17} />{topologyNotice}</p>}
      <div className={styles.machineAddBar} data-guide="course-tpl-editor-add-bar">
        <label className={styles.field}><span>{t("CourseTemplateEditorPage.fieldSourceMode")}</span><select value={sourceMode} disabled={locked || atLimit} onChange={(event) => { setSourceMode(event.target.value); setSourceId(""); }}><option value="template">{t("CourseTemplateEditorPage.sourceModeTemplateOption")}</option><option value="custom">{t("CourseTemplateEditorPage.sourceModeCustomOption")}</option></select></label>
        {sourceMode === "custom" && <label className={styles.field}><span>{t("CourseTemplateEditorPage.fieldMachineType")}</span><select value={customType} disabled={locked || atLimit} onChange={(event) => { setCustomType(event.target.value); setSourceId(""); }}><option value="qemu">VM</option><option value="lxc">LXC</option></select></label>}
        <label className={styles.field}><span>{sourceMode === "template" ? t("CourseTemplateEditorPage.sourceExistingTemplate") : t("CourseTemplateEditorPage.fieldBaseImage")}</span><select value={sourceId} disabled={locked || atLimit} onChange={(event) => setSourceId(event.target.value)}><option value="">{locked ? t("CourseTemplateEditorPage.publishedLockedOption") : atLimit ? t("CourseTemplateEditorPage.atLimitOption") : sourceOptions.length === 0 ? t("CourseTemplateEditorPage.noSourceOption") : t("CourseTemplateEditorPage.pleaseSelectOption")}</option>{sourceMode === "template" ? sourceOptions.map((source) => <option key={source.id} value={source.id}>{source.name} · {source.resource_type ?? "VM"}</option>) : sourceOptions.map((source) => <option key={source.value} value={source.value}>{source.label}</option>)}</select></label>
        <button type="button" className={styles.btnPrimary} disabled={locked || atLimit || !sourceId} onClick={addMachine}><MIcon name={atLimit ? "check" : "add"} size={16} />{atLimit ? t("CourseTemplateEditorPage.atLimitBtn") : t("CourseTemplateEditorPage.addMachineBtn")}</button>
        <button type="button" className={styles.btnSecondary} disabled={locked || value.length === 0 || connectionsAtLimit} onClick={() => setDialog({})}><MIcon name={connectionsAtLimit ? "check" : "add_link"} size={16} />{connectionsAtLimit ? t("CourseTemplateEditorPage.atLimitBtn") : t("CourseTemplateEditorPage.addConnectionBtn")}</button>
      </div>
      {value.length ? <>
        <div className={styles.topologyWorkspace} data-guide="course-tpl-editor-topology">
          {/* 畫布外觀比照防火牆頁：點狀底、Controls、左下圖例 */}
          <div className={`${styles.topologyCanvas} ${frozen ? styles.topologyCanvasFrozen : ""} ${fwStyles.flowWrap}`}><ReactFlow
            nodes={flowNodes}
            edges={graphEdges}
            nodeTypes={TOPOLOGY_NODE_TYPES}
            edgeTypes={TOPOLOGY_EDGE_TYPES}
            onConnect={connect}
            onNodesChange={onFlowNodesChange}
            onNodeDragStop={commitNodePositions}
            onNodeClick={(_, node) => { if (node.id !== INTERNET_KEY) selectNode(node.id); }}
            onEdgeClick={(_, edge) => edge.data?.onSelect?.()}
            onPaneClick={() => selectNode("")}
            isValidConnection={(connection) => Boolean(connection?.source && connection?.target && connection.source !== connection.target)}
            connectionRadius={36}
            nodesDraggable={!locked || frozen}
            nodesConnectable={!locked}
            elementsSelectable
            deleteKeyCode={null}
            minZoom={0.5}
            maxZoom={1.5}
            fitView
            /* 自動置中最多放大到 1 倍：機器少時才不會被放大、卡片比其他拓撲大一圈；手動仍可拉近 */
            fitViewOptions={{ padding: "8.33%", maxZoom: 1 }}
            /* 選到的連線維持原本的層次，不浮到卡片上面 */
            elevateEdgesOnSelect={false}
            forceColorMode={theme}
            proOptions={{ hideAttribution: true }}
          >
            <Background variant={BackgroundVariant.Dots} gap={20} size={1} />
            <Controls />
            <Panel position="top-left">
              <div className={fwStyles.toolbar}>
                <button type="button" className={`${fwStyles.toolbarBtn} ${showInternet ? fwStyles.toolbarBtnActive : ""}`} onClick={toggleInternet}>
                  <MIcon name={showInternet ? "public" : "public_off"} size={16} />
                  {t("FirewallPage.internetLines", { ns: "network" })}
                </button>
              </div>
            </Panel>
            <Panel position="top-right"><span className={styles.nodeLimit}>{t("CourseTemplateEditorPage.nodeLimitLabel", { count: value.length })}</span></Panel>
            <Panel position="bottom-left" style={{ marginLeft: 60 }}>
              <div className={fwStyles.legend}>
                <span className={fwStyles.legendItem}><i className={`${fwStyles.legendLine} ${fwStyles.legendInbound}`} />{t("FirewallPage.legendInbound", { ns: "network" })}</span>
                {/* 上網線藏起來時圖例變淡，提醒圖上少了這種線（與防火牆頁相同） */}
                <span className={`${fwStyles.legendItem} ${showInternet ? "" : fwStyles.legendItemHidden}`}><i className={`${fwStyles.legendLine} ${fwStyles.legendOutbound}`} />{t("FirewallPage.legendOutbound", { ns: "network" })}</span>
                <span className={fwStyles.legendItem}><i className={`${fwStyles.legendLine} ${fwStyles.legendInternal}`} />{t("FirewallPage.legendInternal", { ns: "network" })}</span>
              </div>
            </Panel>
          </ReactFlow>
          {detailPanel.item && <ConnectionDetailPanel
            edge={detailPanel.item.edge}
            resolveName={nameOf}
            allowOpen={false}
            closing={detailPanel.closing}
            onClose={() => selectNode("")}
            onDelete={locked || !detailPanel.item.remove ? undefined : () => detailPanel.item.remove()}
            /* 已發布的環境機器配置凍結：在刪除鈕的位置講原因（儲存中只是暫時鎖住，不講） */
            lockedHint={frozen ? t("ConnectionPanel.lockedPublished", { ns: "network" }) : ""}
          />}
          </div>
          <aside className={styles.topologyInspector}>
            {selectedNode ? <>
              <div className={styles.inspectorTitle}>
                <MIcon name="dns" size={18} />
                <div><strong>{selectedNode.sourceType === "custom" ? t("CourseTemplateEditorPage.sourceCustomSpec") : t("CourseTemplateEditorPage.sourceExistingTemplate")}</strong><small>{selectedNode.type === "lxc" ? t("CourseTemplateEditorPage.typeContainerLxc") : t("CourseTemplateEditorPage.typeVm")}</small></div>
                {!locked && <button type="button" className={styles.inspectorTitleAction} onClick={() => removeMachine(selectedNode.id)}>{t("CourseTemplateEditorPage.removeNodeBtn")}</button>}
              </div>
              {/* 發布前檢查指到這台時，缺的那一欄標紅；填了字就恢復 */}
              {(() => {
                const flagged = focusRequest?.nodeId === selectedNode.id ? focusRequest.field : null;
                const nameMissing = flagged === "name" && !String(selectedNode.name ?? "").trim();
                const roleMissing = flagged === "role" && !String(selectedNode.role ?? "").trim();
                return <>
                  <label>{t("CourseTemplateEditorPage.fieldName")}<input ref={nameInputRef} className={nameMissing ? styles.fieldInvalid : undefined} aria-invalid={nameMissing || undefined} disabled={locked} maxLength={MACHINE_NAME_MAX_LENGTH} value={selectedNode.name} onChange={(event) => patchNode(selectedNode.id, { name: event.target.value })} /></label>
                  <label>{t("CourseTemplateEditorPage.fieldRole")}<input ref={roleInputRef} className={roleMissing ? styles.fieldInvalid : undefined} aria-invalid={roleMissing || undefined} disabled={locked} maxLength={MACHINE_ROLE_MAX_LENGTH} value={selectedNode.role} onChange={(event) => patchNode(selectedNode.id, { role: event.target.value })} /></label>
                </>;
              })()}
              <div className={styles.inspectorSliders}>
                <label><span className={styles.sliderLabel}>CPU<em>{t("CourseTemplateEditorPage.cpuValue", { count: selectedNode.cpu })}</em></span><input disabled={specLocked} type="range" step="1" min={Math.min(cpuRange[0], selectedNode.cpu)} max={Math.max(cpuRange[1], selectedNode.cpu)} value={selectedNode.cpu} onChange={(event) => patchNode(selectedNode.id, { cpu: Number(event.target.value) })} /></label>
                <label><span className={styles.sliderLabel}>RAM<em>{t("CourseTemplateEditorPage.memoryValue", { count: selectedNode.memory })}</em></span><input disabled={specLocked} type="range" step="1" min={Math.min(memoryRange[0], selectedNode.memory)} max={Math.max(memoryRange[1], selectedNode.memory)} value={selectedNode.memory} onChange={(event) => patchNode(selectedNode.id, { memory: Number(event.target.value) })} /></label>
                <label><span className={styles.sliderLabel}>Disk<em>{t("CourseTemplateEditorPage.diskValue", { count: selectedNode.disk })}</em></span><input disabled={specLocked} type="range" step="1" min={Math.min(diskRange[0], selectedNode.disk)} max={Math.max(diskRange[1], selectedNode.disk)} value={selectedNode.disk} onChange={(event) => patchNode(selectedNode.id, { disk: Number(event.target.value) })} /></label>
              </div>
            </> : null}
          </aside>
        </div>
      </> : <EmptyState icon="dns" title={t("CourseTemplateEditorPage.emptyNodesTitle")}
        action={<button type="button" className={styles.btnPrimary} disabled={locked || atLimit || !sourceId} onClick={addMachine}><MIcon name="add" size={16} />{t("CourseTemplateEditorPage.addMachineBtn")}</button>} />}
      {dialogPresence.open && <ConnectionDialog
        key={dialogPresence.item?.publicationId ?? `${dialogPresence.item?.initialSource ?? ""}-${dialogPresence.item?.initialTarget ?? ""}`}
        templateMode
        intents={COURSE_INTENTS}
        unavailableIntents={unavailableIntents}
        nodes={dialogNodes}
        zones={zones}
        initialSource={dialogPresence.item?.initialSource}
        initialTarget={dialogPresence.item?.initialTarget}
        service={dialogPresence.item?.service}
        onSubmit={handleDialogSubmit}
        onDone={() => setDialog(null)}
        onClose={() => setDialog(null)}
        closing={dialogPresence.closing}
      />}
      {actions && <div className={styles.actionFooter}>{actions}</div>}
  </section>;
}

/** 只允許站內相對路徑（以單一 "/" 開頭、不含 scheme 或 "//"），其餘視為無效。 */
function sanitizeReturnTo(value) {
  if (typeof value !== "string" || !value) return null;
  if (!value.startsWith("/") || value.startsWith("//") || value.startsWith("/\\")) return null;
  try {
    const url = new URL(value, window.location.origin);
    if (url.origin !== window.location.origin) return null;
    return `${url.pathname}${url.search}${url.hash}`;
  } catch {
    return null;
  }
}

export default function CourseTemplateEditorPage() {
  const { t } = useTranslation("teaching");
  const confirm = useConfirm();
  const { confirmLeave } = useUnsavedChanges();
  const toast = useToast();
  const trashedToast = useTrashedToast();
  const { templateId } = useParams();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const requestedTab = params.get("tab") ?? "basic";
  // 只接受站內相對路徑（單一斜線開頭）：`//evil.com` 或含 scheme 的值會被
  // react-router 交給 window.location.assign，形成 open redirect
  const returnTo = sanitizeReturnTo(params.get("returnTo"));
  const tab = TABS.some(([key]) => key === requestedTab) ? requestedTab : "basic";
  const [template, setTemplate] = useState(() => makeEmptyTemplate());
  /* 反向代理沒設定好或查詢失敗時是空陣列，發布方式只留「僅開防火牆」 */
  const zones = usableZones(useReverseProxySetupContextQuery().data);
  const [saving, setSaving] = useState(false);
  const [saveState, setSaveState] = useState("idle");
  const [saveError, setSaveError] = useState("");
  const autosaveRef = useRef(null);
  const templateRef = useRef(template);
  const publishingRef = useRef(false);
  /* 返回時先播離場動畫再導航，比照「我的申請」的表單開合 */
  const [closing, setClosing] = useState(false);
  /* 儲存檢查：未填欄位反紅＋聚焦 */
  const [invalidField, setInvalidField] = useState("");
  /* 機器分頁要定位的欄位（發布前檢查擋下時設定），見 MachineEditor 的 focusRequest */
  const [machineFocus, setMachineFocus] = useState(null);
  /* 已定位過的 focusRequest.key：MachineEditor 卸載後也要記得，免得切回機器分頁再定位一次 */
  const handledMachineFocusKeyRef = useRef(null);
  const nameRef = useRef(null);
  const descriptionRef = useRef(null);
  /* 已發布的環境不能自動儲存，基本資訊改完要按按鈕才送出 */
  const [basicsDirty, setBasicsDirty] = useState(false);
  useUnsavedChangesGuard(basicsDirty);
  /* 區分「剛存好的那份」與「儲存期間又打進來的待存編輯」：onSaved 第二個參數
     是待存編輯存在時的那份，否則就是剛存好的那份 */
  const lastScheduledRef = useRef(null);
  const savingSnapshotRef = useRef(null);
  /* 說明文件上傳進度（{ current, total }），null = 沒在上傳 */
  const [uploadProgress, setUploadProgress] = useState(null);
  /* 正在離開時停用返回鈕並擋住重複呼叫：等自動儲存的期間連點會各自排一個導航 */
  const [leaving, setLeaving] = useState(false);
  const leavingRef = useRef(false);
  const leaveTimerRef = useRef(null);
  const mountedRef = useRef(true);
  useEffect(() => () => {
    mountedRef.current = false;
    if (leaveTimerRef.current) { clearTimeout(leaveTimerRef.current); leaveTimerRef.current = null; }
  }, []);
  async function leaveTo(path) {
    if (publishingRef.current || leavingRef.current) return;
    /* 已發布環境的基本資訊只在本地改、沒按儲存就返回會無聲消失：先確認 */
    if (basicsDirty && !(await confirmLeave())) return;
    leavingRef.current = true;
    setLeaving(true);
    await autosaveRef.current?.flush();
    if (!mountedRef.current) return;
    setClosing(true);
    leaveTimerRef.current = setTimeout(() => {
      leaveTimerRef.current = null;
      if (mountedRef.current) navigate(path, { state: { returning: true } });
    }, 180);
  }
  const isNew = !templateId;
  /* 草稿第一次自動儲存後就有真正的 id，那時候就能掛文件了 */
  const hasEnvironmentId = Boolean(template.id) && template.id !== "new";
  const locked = template.status !== "draft" || saving;
  const invalidTopology = (template.edges ?? []).some((edge) => (
    edge.protocol !== "any"
    && (!Number.isInteger(Number(edge.port)) || Number(edge.port) < 1 || Number(edge.port) > 65535)
  ));
  /* 不小心跳離（點側欄、重新整理）時保留未儲存的編輯：
     每次編輯寫入 sessionStorage，進頁還原，成功儲存／發布才清除 */
  const draftKey = `courseTemplateEditorDraft:${AuthStorage.getSnapshot().sessionId ?? "anonymous"}:${templateId ?? "new"}`;
  function readDraft() {
    try { const raw = sessionStorage.getItem(draftKey); return raw ? JSON.parse(raw) : null; }
    catch { return null; }
  }
  function clearDraft() {
    try { sessionStorage.removeItem(draftKey); } catch { /* sessionStorage 不可用就不保留 */ }
  }

  /* 編輯階段：換路由 id 時開新的一段（render 期間調整 state，不多畫一輪舊環境） */
  const [loadSession, setLoadSession] = useState(() => createLoadSession(templateId, readDraft()));
  let session = loadSession;
  if (loadSession.templateId !== templateId) {
    session = createLoadSession(templateId, readDraft());
    setLoadSession(session);
  }
  /* 這段編輯已經用哪一段的資料初始化過（null＝還沒） */
  const [readySession, setReadySession] = useState(null);
  const sessionCtxRef = useRef(null);
  const envCache = useCourseEnvironmentCacheUpdater();

  /* 既有環境走 TanStack Query：每次進頁都拿伺服器最新的一份（不吃快取裡的舊資料），
     之後不輪詢、切回分頁也不重抓；初始化只做一次，存檔回寫快取也不會蓋掉編輯中的內容 */
  const detailQuery = useCourseEnvironmentQuery(session.existingId, { forEditing: true });
  const detailSettled = session.existingId != null && detailQuery.isFetchedAfterMount && !detailQuery.isFetching;
  const detailResult = detailSettled && detailQuery.status === "success" ? detailQuery.data : null;
  /* 新增頁的暫存草稿指到已刪除的環境（404）：清掉草稿、改開空白的新環境，不進錯誤畫面。
     只有沒有路由 id 且 existingId 來自草稿時才這樣處理，路由上的既有環境照舊顯示可重試的錯誤 */
  const draftBackedNew = !templateId && session.draft?.id != null && session.draft.id !== "new" && session.existingId === session.draft.id;
  const staleDraftNotFound = draftBackedNew && detailSettled && detailQuery.status === "error" && readySession !== session && isNotFound(detailQuery.error);
  const loadFailed = detailSettled && detailQuery.status === "error" && readySession !== session && !staleDraftNotFound;
  const loading = session.existingId != null && readySession !== session && !loadFailed;
  const loadErrorMessage = loadFailed ? detailQuery.error?.message ?? t("CourseTemplateEditorPage.loadTemplateFailed") : null;

  /* 機器來源清單：PVE 範本、VM 範本、LXC 映像各自載入，其中一支失敗不拖垮另外兩支。
     很少變動，不輪詢 */
  const templatesQuery = useTemplatesQuery({ refetchInterval: false, select: selectTemplateSources });
  const vmImagesQuery = useVmOsTemplatesQuery();
  const lxcImagesQuery = useLxcOsImagesQuery();
  const pveTemplates = templatesQuery.data?.ready ?? EMPTY;
  /* 自訂 VM 的來源只能是已註冊且 ready 的平台範本：後端發布時以 VMID 反查平台範本表，
     未註冊的 PVE 基礎映像與看不到的範本都會被擋，所以選單只列 ready 的 qemu 範本對應的 VMID */
  const vmImages = useMemo(() => {
    const readyQemuVmids = new Set(pveTemplates.filter((item) => String(item.resource_type ?? "").toLowerCase() !== "lxc" && item.pve_vmid != null).map((item) => String(item.pve_vmid)));
    return (vmImagesQuery.data ?? EMPTY)
      .filter((item) => readyQemuVmids.has(String(item.vmid)))
      .map((item) => ({ value: String(item.vmid), name: item.name, label: t("CourseTemplateEditorPage.vmImageLabel", { name: item.name, vmid: item.vmid, node: item.node }), cores: item.cores, memoryMb: item.memory_mb, diskGb: item.disk_gb }));
  }, [vmImagesQuery.data, pveTemplates, t]);
  const lxcImages = useMemo(() => (lxcImagesQuery.data ?? EMPTY).map((item) => {
    const fileName = item.volid.split("/").pop() ?? item.volid;
    return { value: item.volid, name: stripImageExtension(fileName), label: fileName };
  }), [lxcImagesQuery.data]);
  const templatesState = templatesQuery.data?.state;
  const templatesNotice = templatesState === "processing"
    ? t("CourseTemplateEditorPage.templatesProcessingNotice")
    : templatesState === "failed" ? t("CourseTemplateEditorPage.templatesFailedNotice") : "";
  /* VM 範本讀不到時說明寫在來源區塊（比範本處理中的提示優先），LXC 映像與 PVE 範本讀不到用 toast */
  /* 三份來源清單的首載失敗看 useLoadError：沒資料時 v5 每次重抓（切回視窗）都清掉 error，
     看 isError 的提示會先消失再出現，同一個錯誤每次切回視窗都再跳一次 */
  const vmImagesLoadError = useLoadError(vmImagesQuery).error;
  const lxcImagesLoadError = useLoadError(lxcImagesQuery).error;
  const templatesLoadError = useLoadError(templatesQuery).error;
  const vmImagesError = vmImagesLoadError
    ? vmImagesLoadError?.message ?? t("CourseTemplateEditorPage.loadImagesFailed")
    : "";
  const sourceNotice = vmImagesError || templatesNotice;
  const lxcImagesErrorMessage = lxcImagesLoadError
    ? lxcImagesLoadError?.message ?? t("CourseTemplateEditorPage.loadImagesFailed")
    : null;
  const templatesErrorMessage = templatesLoadError
    ? templatesLoadError?.message ?? t("CourseTemplateEditorPage.loadTemplatesFailedFallback")
    : null;

  useAiScreen(templateId ? "course-template-editor" : "course-template-new", {
    "coursetpl.tab": { value: tab },
    "coursetpl.status": { value: loading ? "loading" : template.status },
    "coursetpl.name": { value: template.name.slice(0, 500), error: invalidField === "name" ? t("CourseTemplateEditorPage.nameRequiredError") : null },
    "coursetpl.usage_scope": { value: template.usageScope ?? "course" },
    "coursetpl.node_count": { value: String(template.nodes?.length ?? 0) },
    "coursetpl.return_to_class": { value: String(Boolean(returnTo)) },
    "coursetpl.publish": { disabled: saving || closing || template.status !== "draft" },
  });

  /* 用環境資料初始化編輯器並建立這段編輯的自動儲存；ctx 是這段編輯的生命週期（離開時 active=false） */
  function initializeEditor(ctx, value, restored) {
    if (value.id === "new" && !value.draftRequestId) value = { ...value, draftRequestId: randomUuid() };
    templateRef.current = value;
    setTemplate(value);
    setSaveState(value.id === "new" ? "idle" : "saved");
    const autosave = createEnvironmentAutosave({
      id: value.id === "new" ? null : value.id,
      save: (id, snapshot) => CourseEnvironmentsService.saveDraft(id, snapshot),
      onState: (state, error) => {
        if (state === "saving") savingSnapshotRef.current = lastScheduledRef.current;
        if (ctx.active) { setSaveState(state); setSaveError(error?.message ?? ""); }
      },
      onSaved: (saved, snapshot) => {
        /* 伺服器那份寫回快取（環境清單那一列跟著換），編輯器自己的內容照下面的規則合併 */
        envCache.update(saved);
        // A response must never replace edits typed while the request ran.
        // 文件清單也不從這份回應併回：上傳或刪除完成後 templateRef 已是最新清單，
        // 回應送出時的舊清單會把剛上傳的文件蓋掉、把剛刪的文件還原。
        const base = ctx.active ? templateRef.current : snapshot;
        const next = { ...base, id: saved.id, versionId: saved.versionId, version: saved.version, updatedAt: saved.updatedAt };
        /* 儲存期間又有新編輯時，第二個參數是那份待存編輯：草稿還得留著，等它存完再清。
           否則這份已經存進伺服器，清掉暫存草稿，免得重新整理時用舊草稿蓋掉較新的
           伺服器內容；新增頁只留已建立的 id，讓重新整理後仍能接回這份環境，但不留內容。 */
        if (snapshot !== savingSnapshotRef.current) {
          if (ctx.active || !autosaveRef.current) {
            try { sessionStorage.setItem(draftKey, JSON.stringify(next)); } catch { /* Server copy is saved. */ }
          }
        } else if (ctx.active) {
          if (templateId) clearDraft();
          else {
            try { sessionStorage.setItem(draftKey, JSON.stringify({ id: saved.id, draftRequestId: next.draftRequestId })); } catch { /* Server copy is saved. */ }
          }
        }
        if (ctx.active) { templateRef.current = next; setTemplate(next); }
      },
    });
    ctx.autosave = autosave;
    autosaveRef.current = autosave;
    if (restored && value.status === "draft") {
      try { sessionStorage.setItem(draftKey, JSON.stringify(value)); } catch { /* Server autosave remains available. */ }
      lastScheduledRef.current = value;
      autosave.schedule(value);
    }
    ctx.ready = true;
    setReadySession(ctx.session);
  }

  /* 編輯階段的生命週期：新環境（沒有既有 id）直接初始化；離開或換環境時把自動儲存送完再釋放 */
  useEffect(() => {
    const ctx = { session, active: true, ready: false, autosave: null };
    sessionCtxRef.current = ctx;
    if (!session.existingId) initializeEditor(ctx, session.draft ?? makeEmptyTemplate(), Boolean(session.draft));
    return () => {
      ctx.active = false;
      const { autosave } = ctx;
      if (autosaveRef.current === autosave) autosaveRef.current = null;
      if (autosave) void autosave.flush().then((saved) => {
        if (saved && !autosaveRef.current) clearDraft();
        autosave.dispose();
      });
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [session]);

  /* 新增頁草稿指到的環境已被刪除：清掉草稿，改開空白的新一段，不讓錯誤畫面一直重現 */
  useEffect(() => {
    if (!staleDraftNotFound) return;
    clearDraft();
    setLoadSession(createLoadSession(templateId, null));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [staleDraftNotFound, templateId]);

  /* 既有環境：這次進頁抓到的那一份回來後初始化一次；之後快取再變（存檔回寫）都不理 */
  useEffect(() => {
    const ctx = sessionCtxRef.current;
    if (!detailResult || !ctx || ctx.session !== session || ctx.ready) return;
    /* 新增頁的草稿指到的環境已不是草稿（例如在別的分頁發布了）：清掉草稿、改開空白的新環境，
       不把已發布的版本當成這次要新建的環境 */
    if (!templateId && session.draft && detailResult.status !== "draft") {
      clearDraft();
      setLoadSession(createLoadSession(templateId, null));
      return;
    }
    /* 只有草稿可編輯；已發布版本忽略殘留草稿。還原時只取草稿裡可編輯的欄位，
       伺服器欄位（id、版本、更新時間、文件清單）一律採用剛抓到的那份：
       上傳或刪除文件後留在草稿裡的舊清單不能蓋掉伺服器上的新清單 */
    if (session.draft && detailResult.status === "draft") {
      if (Array.isArray(session.draft.nodes)) {
        initializeEditor(ctx, { ...session.draft, id: detailResult.id, versionId: detailResult.versionId, version: detailResult.version, updatedAt: detailResult.updatedAt, files: detailResult.files, status: detailResult.status, classes: detailResult.classes }, true);
        toast.success(t("CourseTemplateEditorPage.draftRestoredMsg"));
      } else {
        /* 自動儲存成功後只留 id 的指標（沒有 nodes 等內容）：用伺服器那份初始化，
           不跳還原提示、不排自動儲存，免得把缺欄位的草稿寫回去再送出 */
        initializeEditor(ctx, { ...detailResult, draftRequestId: session.draft.draftRequestId ?? detailResult.draftRequestId }, false);
      }
    } else {
      initializeEditor(ctx, detailResult, false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [detailResult, session]);

  /* 讀取失敗的提示：依訊息字串觸發，每次重試失敗各提示一次（重試中訊息會先清掉） */
  useEffect(() => {
    if (loadErrorMessage) toast.error(loadErrorMessage);
  }, [loadErrorMessage, toast]);
  useEffect(() => {
    if (templatesErrorMessage) toast.error(templatesErrorMessage);
  }, [templatesErrorMessage, toast]);
  useEffect(() => {
    if (lxcImagesErrorMessage) toast.error(lxcImagesErrorMessage);
  }, [lxcImagesErrorMessage, toast]);
  function update(patch) {
    if (locked || publishingRef.current) return;
    const next = { ...templateRef.current, ...patch };
    templateRef.current = next;
    setTemplate(next);
    try { sessionStorage.setItem(draftKey, JSON.stringify(next)); } catch { /* Autosave still persists to the server. */ }
    lastScheduledRef.current = next;
    autosaveRef.current?.schedule(next);
  }
  /* 名稱、用途與套用方式存在環境身分上，不在版本裡：發布凍結的是機器設定，不是
     這組環境叫什麼、提供給誰。草稿照原本的自動儲存走；已發布的先改在本地，按
     「儲存基本資訊」才送出，免得每打一個字就打一次 API。 */
  function updateBasics(patch) {
    if (publishingRef.current || saving) return;
    if (template.status === "draft") { update(patch); return; }
    const next = { ...templateRef.current, ...patch };
    templateRef.current = next;
    setTemplate(next);
    setBasicsDirty(true);
  }

  /* 後端 EnvironmentCreate／EnvironmentBasicsIn 的長度上限：maxLength 擋住
     一般輸入，舊草稿或已存入的內容可能已經超長，送出前再檢查一次 */
  function checkBasicsLength(value) {
    if (String(value.name ?? "").length > ENV_NAME_MAX_LENGTH) {
      setInvalidField("nameTooLong");
      setTimeout(() => focusInvalidField(nameRef.current), 60);
      return false;
    }
    if (String(value.description ?? "").length > ENV_DESCRIPTION_MAX_LENGTH) {
      setInvalidField("description");
      setTimeout(() => focusInvalidField(descriptionRef.current), 60);
      return false;
    }
    return true;
  }

  async function saveBasics() {
    if (publishingRef.current) return;
    const next = templateRef.current;
    if (!next.name.trim()) {
      setInvalidField("name");
      setTimeout(() => focusInvalidField(nameRef.current), 60);
      return;
    }
    if (!checkBasicsLength(next)) return;
    setSaving(true);
    try {
      const saved = await CourseEnvironmentsService.saveBasics(next.id, next);
      envCache.update(saved);
      templateRef.current = saved;
      setTemplate(saved);
      setBasicsDirty(false);
      toast.success(t("CourseTemplateEditorPage.basicsSaved"));
    } catch (reason) {
      toast.error(reason?.message ?? t("CourseTemplateEditorPage.basicsSaveFailed"));
    } finally { setSaving(false); }
  }

  /* 文件掛在環境身分上，上傳與刪除立即生效，不跟著基本資訊那顆儲存鈕走。
     環境還沒建立（草稿沒有 id）時不給上傳，否則檔案會沒有歸屬。
     可一次選多個：後端一次收一個檔，依序上傳，傳完一個清單就先更新 */
  async function uploadFiles(files) {
    if (saving) return;
    setSaving(true);
    const { failed, lastError } = await uploadSequentially(
      files,
      async (file) => {
        const saved = await CourseEnvironmentsService.uploadFile(template.id, file);
        envCache.update(saved);
        templateRef.current = { ...templateRef.current, files: saved.files };
        setTemplate(templateRef.current);
      },
      setUploadProgress,
    );
    setUploadProgress(null);
    setSaving(false);
    if (failed.length === 0) {
      toast.success(files.length === 1
        ? t("CourseTemplateEditorPage.fileUploaded", { name: files[0].name })
        : t("CourseTemplateEditorPage.filesUploaded", { count: files.length }));
    } else if (files.length === 1) {
      toast.error(lastError?.message ?? t("Error.generic", { ns: "common" }));
    } else {
      toast.error(t("CourseTemplateEditorPage.filesUploadPartialFail", { files: joinList(failed) }));
    }
  }

  /* 檔案端點要帶 Bearer token，不能直接當 <a href> 開（會 401）：抓成 Blob 再存檔 */
  async function openFile(file) {
    try {
      const blob = await CourseEnvironmentsService.downloadFile(template.id, file.id);
      downloadBlob(blob, file.filename);
    } catch (reason) {
      toast.error(reason?.message ?? t("CourseTemplateEditorPage.fileDownloadFailed"));
    }
  }

  async function removeFile(file) {
    if (saving) return;
    /* 文件刪掉會移到資源回收桶（30 天後永久刪除）：先確認 */
    const ok = await confirm({
      title: t("CourseTemplateEditorPage.fileDeleteConfirmTitle"),
      message: t("CourseTemplateEditorPage.fileDeleteConfirmMessage", { name: file.filename }),
      confirmText: t("CourseTemplateEditorPage.fileDeleteConfirmAction"),
      danger: true,
    });
    if (!ok) return;
    setSaving(true);
    try {
      const saved = await CourseEnvironmentsService.removeFile(template.id, file.id);
      envCache.update(saved);
      templateRef.current = { ...templateRef.current, files: saved.files };
      setTemplate(templateRef.current);
      /* 復原後只把伺服器的文件清單併回編輯中的內容，其他還沒存的修改不動 */
      const environmentId = template.id;
      trashedToast({
        items: [{ kind: "course_environment_file", id: file.id }],
        name: file.filename,
        onRestored: async () => {
          try {
            const fresh = await CourseEnvironmentsService.get(environmentId);
            if (templateRef.current?.id !== environmentId) return;
            templateRef.current = { ...templateRef.current, files: fresh.files };
            setTemplate(templateRef.current);
          } catch { /* 清單下次進頁就會是最新的 */ }
        },
      });
    } catch (reason) {
      toast.error(reason?.message ?? t("CourseTemplateEditorPage.fileDeleteFailed"));
    } finally {
      setSaving(false);
    }
  }

  function changeTab(nextTab) { setParams(returnTo ? { tab: nextTab, returnTo } : { tab: nextTab }); }

  /* 儲存前檢查：欄位類問題直接反紅＋聚焦（比照 ClassSetupPage），
     機器配置類問題切到該分頁並 toast 說明 */
  function validateBeforeSave() {
    if (!template.name.trim()) {
      setInvalidField("name");
      changeTab("basic");
      setTimeout(() => focusInvalidField(nameRef.current), 60);
      return false;
    }
    if (!checkBasicsLength(template)) { changeTab("basic"); return false; }
    if (template.nodes.length === 0) { changeTab("machines"); toast.error(t("CourseTemplateEditorPage.needAtLeastOneMachineReason")); return false; }
    if (template.nodes.length > MAX_MACHINES) { changeTab("machines"); toast.error(t("CourseTemplateEditorPage.maxThreeMachinesReason")); return false; }
    /* 以下幾項後端發布時也會擋；先在這裡說清楚是哪一台、哪一項 */
    const unnamedIndex = template.nodes.findIndex((node) => !String(node.name ?? "").trim());
    /* 缺名稱／角色：切到機器分頁時選中那台、游標放進缺的欄位並標紅（見 MachineEditor 的 focusRequest） */
    if (unnamedIndex >= 0) {
      changeTab("machines");
      setMachineFocus({ nodeId: template.nodes[unnamedIndex].id, field: "name", key: Date.now() });
      toast.error(t("CourseTemplateEditorPage.machineNameRequiredReason", { index: unnamedIndex + 1 }));
      return false;
    }
    const roleless = template.nodes.find((node) => !String(node.role ?? "").trim());
    if (roleless) {
      changeTab("machines");
      setMachineFocus({ nodeId: roleless.id, field: "role", key: Date.now() });
      toast.error(t("CourseTemplateEditorPage.machineRoleRequiredReason", { name: String(roleless.name).trim() }));
      return false;
    }
    if ((template.edges ?? []).length > MAX_CONNECTIONS) { changeTab("machines"); toast.error(t("CourseTemplateEditorPage.tooManyConnections", { max: MAX_CONNECTIONS })); return false; }
    if ((template.publications ?? []).length > MAX_PUBLICATIONS) { changeTab("machines"); toast.error(t("CourseTemplateEditorPage.tooManyPublications", { max: MAX_PUBLICATIONS })); return false; }
    if (invalidTopology) { changeTab("machines"); toast.error(t("CourseTemplateEditorPage.fixPortReason")); return false; }
    return true;
  }

  async function publish() {
    /* 卸載清理會把 autosaveRef.current 設成 null：開始時先存成區域變數，
       之後一律用它，免得 flush 完成後讀到 null 拋出 TypeError */
    const autosave = autosaveRef.current;
    if (publishingRef.current || !autosave || !validateBeforeSave()) return;
    publishingRef.current = true;
    setSaving(true);
    try {
      const ok = await confirm({
        title: t("CourseTemplateEditorPage.publishConfirmTitle"),
        message: t("CourseTemplateEditorPage.publishConfirmMessage"),
        confirmText: t("CourseTemplateEditorPage.publishLabel"),
      });
      if (!ok || !mountedRef.current) return;
      lastScheduledRef.current = templateRef.current;
      autosave.schedule(templateRef.current);
      if (!(await autosave.flush())) return;
      if (!mountedRef.current) return;
      const environmentId = autosave.getId();
      if (!environmentId) return;
      const published = await CourseEnvironmentsService.publish(environmentId);
      /* 發布其實成功了：先更新快取再檢查是否還在頁面，離開途中也不會讓清單一直顯示草稿 */
      envCache.update(published);
      if (!mountedRef.current) return;
      clearDraft();
      templateRef.current = published;
      setTemplate(published);
      const destination = templateRef.current.usageScope === "quick_practice"
        ? t("CourseTemplateEditorPage.destQuickPractice")
        : templateRef.current.usageScope === "both"
          ? t("CourseTemplateEditorPage.destBoth")
          : t("CourseTemplateEditorPage.destClassManagement");
      toast.success(t("CourseTemplateEditorPage.publishedMsg", { destination }));
      if (returnTo) navigate(returnTo, { state: { createdTemplateId: published.id } });
      else if (isNew) navigate(`/course-template-management/${published.id}`, { replace: true });
    } catch (reason) { toast.error(reason?.message ?? t("CourseTemplateEditorPage.publishFailed")); }
    finally { publishingRef.current = false; if (mountedRef.current) setSaving(false); }
  }
  if (loading) return <LoadingState fullPage text={t("CourseTemplateEditorPage.loadingTemplateText")} />;
  /* 讀不到既有環境時不畫空白編輯器：在空白表單上打的字會寫進這個環境的暫存草稿，
     下次進來還原時會連同空的機器清單一起自動儲存，蓋掉伺服器上的草稿 */
  if (loadFailed) return <div className={styles.page}>
    <PageHeader title={t("CourseTemplateEditorPage.loadTemplateFailed")}><div className={styles.pageActions}><button type="button" className={`${styles.btnSecondary} ${styles.backBtn}`} disabled={leaving} onClick={() => leaveTo(returnTo ?? "/course-template-management")}><MIcon name="arrow_back" size={18} />{t("CourseTemplateEditorPage.backBtn")}</button></div></PageHeader>
    <section className={styles.card}><ErrorState onRetry={() => detailQuery.refetch()} /></section>
  </div>;
  return <div className={`${styles.page} ${tab === "machines" ? styles.editorPageLocked : ""} ${closing ? styles.animSlideOutRight : styles.animSlideInRight}`}>
    <PageHeader title={isNew ? t("CourseTemplateEditorPage.createTemplateTitle") : (template.name.trim() || t("CourseTemplateEditorPage.unnamedEnv"))} subtitle={isNew ? undefined : `v${template.version} · ${template.updatedAt}`}><div className={styles.pageActions}><button type="button" className={`${styles.btnSecondary} ${styles.backBtn}`} disabled={leaving} onClick={() => leaveTo(returnTo ?? "/course-template-management")}><MIcon name="arrow_back" size={18} />{t("CourseTemplateEditorPage.backBtn")}</button></div></PageHeader>
    {template.status === "draft" && saveState === "error" && <p className={styles.saveErrorNotice} role="alert">
      <MIcon name="cloud_off" size={17} />
      <span>{t("CourseTemplateEditorPage.autosave.error")}{saveError && ` ${saveError}`}</span>
      <button type="button" className={styles.btnSecondary} disabled={saving} onClick={() => autosaveRef.current?.flush()}>{t("CourseTemplateEditorPage.retryAutosave")}</button>
    </p>}
    {returnTo && <p className={`${styles.persistentFeedback} ${styles.pageNotice}`}><MIcon name="bookmark_added" size={17} /><span><strong>{t("CourseTemplateEditorPage.classDraftSavedTitle")}</strong>{t("CourseTemplateEditorPage.classDraftSavedDesc")}</span></p>}
    <Stepper
      ariaLabel={t("CourseTemplateEditorPage.stepperAriaLabel")}
      steps={TABS.map(([key, labelKey], index) => ({ key, label: t(labelKey), done: index < TABS.findIndex(([k]) => k === tab) }))}
      activeKey={tab}
      onSelect={changeTab}
    />
    {tab === "basic" && <section className={styles.card}><div className={styles.formGrid}><label className={styles.field} data-guide="course-tpl-editor-name"><span>{t("CourseTemplateEditorPage.fieldEnvName")}</span><input ref={nameRef} className={invalidField === "name" || invalidField === "nameTooLong" ? styles.fieldInvalid : undefined} aria-invalid={invalidField === "name" || invalidField === "nameTooLong" || undefined} aria-errormessage={invalidField === "name" || invalidField === "nameTooLong" ? "env-name-error" : undefined} disabled={saving} maxLength={ENV_NAME_MAX_LENGTH} value={template.name} onChange={(event) => { updateBasics({ name: event.target.value }); if (invalidField === "name" || invalidField === "nameTooLong") setInvalidField(""); }} placeholder={t("CourseTemplateEditorPage.envNamePlaceholder")} />{invalidField === "name" && <em id="env-name-error" className={styles.fieldError}>{t("CourseTemplateEditorPage.nameRequiredError")}</em>}{invalidField === "nameTooLong" && <em id="env-name-error" className={styles.fieldError}>{t("CourseTemplateEditorPage.nameTooLongError")}</em>}</label><label className={styles.field} data-guide="course-tpl-editor-usage"><span>{t("CourseTemplateEditorPage.fieldUsageScope")}</span><select disabled={saving} value={template.usageScope ?? "course"} onChange={(event) => updateBasics({ usageScope: event.target.value })}><option value="course">{t("CourseTemplateEditorPage.usageScopeCourseOnly")}</option><option value="quick_practice">{t("CourseTemplateEditorPage.usageScopeQuickPracticeOnly")}</option><option value="both">{t("CourseTemplateEditorPage.usageScopeBoth")}</option></select></label><label className={`${styles.field} ${styles.fieldFull}`}><span>{t("CourseTemplateEditorPage.fieldEnvDescription")}</span><textarea ref={descriptionRef} className={invalidField === "description" ? styles.fieldInvalid : undefined} aria-invalid={invalidField === "description" || undefined} aria-errormessage={invalidField === "description" ? "env-description-error" : undefined} disabled={saving} maxLength={ENV_DESCRIPTION_MAX_LENGTH} rows={6} value={template.description ?? ""} onChange={(event) => { updateBasics({ description: event.target.value }); if (invalidField === "description") setInvalidField(""); }} />{invalidField === "description" && <em id="env-description-error" className={styles.fieldError}>{t("CourseTemplateEditorPage.descriptionTooLongError")}</em>}</label>

      {/* 說明文件是基本資訊的一個滿寬欄位：放在 formGrid 裡才吃得到卡片內距、跟上面的欄位對齊 */}
      <div className={`${styles.fileSection} ${styles.fieldFull}`} data-guide="course-tpl-editor-files">
        <span className={styles.fileHeading}>{t("CourseTemplateEditorPage.fieldFiles")}</span>
        {(template.files ?? []).length > 0 && <ul className={styles.fileList}>
          {(template.files ?? []).map((file) => <li key={file.id}>
            <MIcon name="description" size={16} />
            <button type="button" className={styles.fileLink} title={file.filename} onClick={() => openFile(file)}>{file.filename}</button>
            <small>{formatFileSize(file.sizeBytes)}</small>
            <button type="button" className={styles.fileRemove} disabled={saving} aria-label={t("CourseTemplateEditorPage.removeFileAria", { name: file.filename })} onClick={() => removeFile(file)}><MIcon name="close" size={15} /></button>
          </li>)}
        </ul>}
        {/* 環境還沒建立時整塊停用，說明直接寫在上傳區塊裡。
            用單行精簡版：說明文件是選填附件，不該比上面的環境用途還搶版面 */}
        <FileDropzone
          multiple
          compact
          disabled={saving || !hasEnvironmentId}
          uploading={uploadProgress !== null}
          progress={uploadProgress}
          hint={hasEnvironmentId ? undefined : t("CourseTemplateEditorPage.filesNeedSaveHint")}
          onFiles={uploadFiles}
        />
      </div>
      {template.status !== "draft" && <p className={`${styles.inspectorHint} ${styles.fieldFull}`}>{t("CourseTemplateEditorPage.basicsEditableHint")}</p>}
      </div>
<div className={styles.actionFooter}>{template.status !== "draft" && <button type="button" className={styles.btnPrimary} data-guide="course-tpl-editor-save-basics" disabled={saving || !basicsDirty} onClick={saveBasics}><MIcon name="save" size={16} />{t("CourseTemplateEditorPage.saveBasicsBtn")}</button>}<button type="button" className={template.status === "draft" ? styles.btnPrimary : styles.btnSecondary} {...(template.status === "draft" ? { "data-guide": "course-tpl-editor-to-machines" } : { "data-guide": "course-tpl-editor-view-machines" })} onClick={() => changeTab("machines")}>{t("CourseTemplateEditorPage.viewMachineConfigBtn")}<MIcon name="arrow_forward" size={16} /></button></div></section>}
    {tab === "machines" && <MachineEditor value={template.nodes} edges={template.edges ?? []} publications={template.publications ?? []} onChange={(nodes) => update({ nodes })} onEdgesChange={(edges) => update({ edges })} onPublicationsChange={(publications) => update({ publications })} pveTemplates={pveTemplates} vmImages={vmImages} lxcImages={lxcImages} zones={zones} sourceNotice={sourceNotice} locked={locked} frozen={template.status !== "draft"} focusRequest={machineFocus} handledFocusKey={handledMachineFocusKeyRef.current} onFocusHandled={(key) => { handledMachineFocusKeyRef.current = key; }} actions={template.status === "draft" && <button type="button" className={styles.btnPrimary} data-guide="course-tpl-editor-publish" disabled={saving || closing} onClick={publish}><MIcon name="publish" size={16} />{saving ? t("CourseTemplateEditorPage.publishing") : t("CourseTemplateEditorPage.publishLabel")}</button>} />}
  </div>;
}
