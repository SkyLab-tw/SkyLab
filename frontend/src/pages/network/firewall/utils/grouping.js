/**
 * 拓撲的分組、收合與篩選（純函式，不碰 React）。
 *
 * 機器一多，單欄的拓撲會又長又亂：
 * - 分組：有班級的機器依班級、其他依機器類型，包進同一個群組框，框內格狀排列
 * - 收合：群組收成一張摘要卡，群組內往外的連線併成一條並標條數；群組內彼此的連線先不畫
 * - 篩選：搜尋名稱／IP、只看某個群組、只看有規則的機器，被篩掉的台數另外回報
 *
 * 分組模式下機器位置由這裡算，不吃後端存的單機位置（那是不分組時的版面）：
 * 框內預設格狀排列，使用者拖過的機器照拖的位置放，群組框貼著框內機器的外圍算大小。
 * 群組框、框內機器與網際網路節點的拖曳位置由頁面存在瀏覽器本機，透過 positions 傳進來。
 */

import { KIND_META, resolveKind } from "../../../../components/MachineKindBadge/machineKind";
import { GATEWAY_KEY, isOutboundEdge } from "./buildFlow";
import { NODE_GAP, makeRoomFor } from "./nodeSpacing";

/** 機器數達到這個量才預設分組 */
export const GROUP_THRESHOLD = 12;
/** 機器數超過這個量，預設把沒有對外開放的群組收合 */
export const COLLAPSE_THRESHOLD = 20;

const GROUP_PREFIX = "group:";

/* 版面尺寸（與 FirewallPage.module.scss 的 .vmNode／.groupNode 一致） */
export const GROUP_LAYOUT = {
  originX: 160,
  originY: 80,
  gap: 40,
  cols: 4,
  cellW: 210,
  cellH: 96,
  padX: 16,
  header: 58,
  padBottom: 8,
  /* 機器卡（.vmNode）的尺寸：只有一台的群組不畫框，那台直接排在堆疊裡 */
  cardW: 180,
  cardH: 68,
  collapsedW: 260,
  /* 收合卡：標題列（10＋35）＋摘要行（6＋23）＋下內距 10 ≈ 84（實測），原本 96 底下會空一截 */
  collapsedH: 84,
  gatewayGap: 120,
  gatewaySize: 90,
};

/* 群組節點 id 會再被拿去組合併邊的 id，進而變成 ConnectionEdge 的 marker id（`url(#arrow-<id>)`）：
   Chrome 解析 url(#…) 時會先把片段百分號解碼再找元素 id，所以 id 裡不能有 %：
   百分號編碼後的 %3A 會被解成冒號，與留著字面 %3A 的 marker id 對不上，箭頭就畫不出來。
   改用只含英數字元與底線的可逆編碼：非英數字元換成 _ 加四位十六進位（底線本身也編，
   否則解碼分不出原本的底線與編碼標記）；前綴的冒號是字面寫的，不經百分號解碼 */
const encodeKey = (key) => {
  let out = "";
  for (let i = 0; i < String(key).length; i += 1) {
    const ch = String(key)[i];
    out += /[A-Za-z0-9]/.test(ch)
      ? ch
      : `_${ch.charCodeAt(0).toString(16).padStart(4, "0")}`;
  }
  return out;
};
const decodeKey = (encoded) => {
  let out = "";
  for (let i = 0; i < encoded.length; i += 1) {
    if (encoded[i] !== "_") {
      out += encoded[i];
      continue;
    }
    out += String.fromCharCode(Number.parseInt(encoded.slice(i + 1, i + 5), 16));
    i += 4;
  }
  return out;
};
export const groupNodeId = (key) => `${GROUP_PREFIX}${encodeKey(key)}`;
export const isGroupNodeId = (id) => String(id).startsWith(GROUP_PREFIX);
/** 群組節點 id → 群組 key（groupNodeId 的反向） */
export const groupKeyOfId = (id) => decodeKey(String(id).slice(GROUP_PREFIX.length));

/* 班級 key 的分段分隔符：班級名稱沒有唯一限制，分組要靠 id，
   顯示用的名稱、代碼與學期也一起編進 key，groupLabelOf 只拿到 key 也能消歧 */
const CLASS_KEY_SEP = "\u001f";

/** 機器所屬群組：有班級依班級 id，否則依機器類型（與 MachineKindBadge 同一套分類）。
 *  後端沒帶 id 時退回只用名稱（舊資料），同名班級仍會併在一起 */
export function groupKeyOf(node) {
  if (node?.teaching_class_id) {
    return `class:${[
      String(node.teaching_class_id),
      node.teaching_class_name ?? "",
      node.teaching_class_code ?? "",
      node.teaching_class_term ?? "",
    ].join(CLASS_KEY_SEP)}`;
  }
  if (node?.teaching_class_name) return `class:${node.teaching_class_name}`;
  return `kind:${resolveKind({ kind: node?.machine_kind, classRelation: node?.class_relation })}`;
}

/** 群組 key → 顯示用描述：班級用名稱（有 id 時附上代碼／學期，分得清同名班級）；類型給翻譯 key（components 命名空間的 MachineKind.*）與圖示 */
export function groupLabelOf(key) {
  if (key.startsWith("class:")) {
    const rest = key.slice("class:".length);
    if (rest.includes(CLASS_KEY_SEP)) {
      const [id, name, code, term] = rest.split(CLASS_KEY_SEP);
      const disambiguator = [code, term].filter(Boolean).join(" · ");
      return {
        type: "class",
        id,
        name: disambiguator ? `${name || id} (${disambiguator})` : name || id,
        code: code || undefined,
        term: term || undefined,
        icon: "school",
      };
    }
    return { type: "class", name: rest, icon: "school" };
  }
  const kind = key.slice("kind:".length);
  const meta = KIND_META[kind] ?? KIND_META.personal;
  return { type: "kind", kind, labelKey: meta.labelKey, icon: meta.icon };
}

/** 拓撲裡出現過的群組 key（篩選下拉選單用），排序同群組框 */
export function listGroupKeys(topologyNodes) {
  const keys = new Set();
  for (const node of topologyNodes ?? []) {
    if (node.node_type === "gateway") continue;
    keys.add(groupKeyOf(node));
  }
  return [...keys].sort(compareGroupKeys);
}

/** 有沒有「規則」：不算每台幾乎都有的上網線（機器 → 網際網路），其餘任何一條都算 */
export function vmidsWithRules(edges) {
  const set = new Set();
  for (const edge of edges ?? []) {
    if (isOutboundEdge(edge)) continue;
    if (edge.source_vmid !== null && edge.source_vmid !== undefined) set.add(String(edge.source_vmid));
    if (edge.target_vmid !== null && edge.target_vmid !== undefined) set.add(String(edge.target_vmid));
  }
  return set;
}

/** 依 key 排序：班級在前（依顯示名稱），類型在後；id 只是 tie-breaker */
function compareGroupKeys(a, b) {
  const ca = a.startsWith("class:") ? 0 : 1;
  const cb = b.startsWith("class:") ? 0 : 1;
  return ca - cb
    || (groupLabelOf(a).name ?? "").localeCompare(groupLabelOf(b).name ?? "", "zh-Hant")
    || a.localeCompare(b, "zh-Hant");
}

/**
 * 把 VM 節點分組並算出摘要。
 * @param {Array} vmNodes buildFlow 產出的 VM 節點（data 為拓撲節點）
 * @returns {Array<{ key, vmNodes, total, running, exposed }>}
 */
export function buildGroups(vmNodes, rawEdges = []) {
  const map = new Map();
  for (const node of vmNodes) {
    const key = groupKeyOf(node.data);
    if (!map.has(key)) map.set(key, []);
    map.get(key).push(node);
  }
  return [...map.keys()].sort(compareGroupKeys).map((key) => {
    const members = map.get(key).sort((a, b) => String(a.data.name).localeCompare(String(b.data.name), "zh-Hant"));
    const ids = new Set(members.map((n) => n.id));
    return {
      key,
      vmNodes: members,
      total: members.length,
      running: members.filter((n) => n.data.status === "running").length,
      exposed: members.reduce((sum, n) => sum + (n.data.exposed_count ?? 0), 0),
      /* 規則數：扣掉上網線，群組內任一台沾到的連線都算（跟「只看有規則」同一套定義） */
      rules: rawEdges.filter((e) => !isOutboundEdge(e)
        && (ids.has(String(e.source_vmid)) || ids.has(String(e.target_vmid)))).length,
    };
  });
}

/** 預設要不要收合：機器夠多時收起來，但有對外開放（暴露面）的群組保持展開 */
export function defaultCollapsed(group, totalVms) {
  return totalVms > COLLAPSE_THRESHOLD && group.exposed === 0;
}

/** 搜尋字串比對名稱或 IP（不分大小寫）；班級機卡片主標題是擁有者姓名，也要比對得著 */
function matchesQuery(node, query) {
  if (!query) return true;
  const q = query.trim().toLowerCase();
  if (!q) return true;
  return [node.data.name, node.data.ip_address, String(node.data.vmid ?? ""), node.data.owner_name, node.data.teaching_class_name, node.data.teaching_class_code, node.data.teaching_class_term]
    .some((value) => String(value ?? "").toLowerCase().includes(q));
}

/** 依篩選條件留下要顯示的 VM 節點；onlyExposed＝只留有對外開放（暴露面）的機器 */
export function filterVmNodes(vmNodes, _rawEdges, { query = "", groupKey = "", onlyExposed = false } = {}) {
  return vmNodes.filter((node) =>
    (!groupKey || groupKeyOf(node.data) === groupKey)
    && (!onlyExposed || (node.data.exposed_count ?? 0) > 0)
    && matchesQuery(node, query),
  );
}

/** 同一對節點之間的多條邊重新編號，畫的時候各走一側（與 buildFlow 的 parallelLanes 同一套） */
function relane(edges) {
  const counts = new Map();
  const keyed = edges.map((edge) => {
    const key = edge.source < edge.target ? `${edge.source}|${edge.target}` : `${edge.target}|${edge.source}`;
    const index = counts.get(key) ?? 0;
    counts.set(key, index + 1);
    return { edge, key, index };
  });
  return keyed.map(({ edge, key, index }) => ({
    ...edge,
    data: { ...edge.data, laneIndex: index, laneCount: counts.get(key) ?? 1 },
  }));
}

/* 框內機器卡到框右緣／下緣的距離：格狀排列的最後一欄、最後一列外面還留著格距（格寬−卡寬、格高−卡高），
   框照內容算大小時沿用同樣的留白，沒拖過的群組才會跟格狀版面一模一樣 */
const FRAME_PAD_RIGHT = GROUP_LAYOUT.padX + GROUP_LAYOUT.cellW - GROUP_LAYOUT.cardW;
const FRAME_PAD_BOTTOM = GROUP_LAYOUT.padBottom + GROUP_LAYOUT.cellH - GROUP_LAYOUT.cardH;
/* 框最窄是一欄格子寬，標題列（名稱、台數、對外開放數）才放得下 */
const FRAME_MIN_W = GROUP_LAYOUT.padX * 2 + GROUP_LAYOUT.cellW;

/** 框內第 i 格的位置（相對於群組框） */
function gridSlot(i) {
  const L = GROUP_LAYOUT;
  return {
    x: L.padX + (i % L.cols) * L.cellW,
    y: L.header + Math.floor(i / L.cols) * L.cellH,
  };
}

/**
 * 框內每台機器的位置（相對於群組框）：拖過的用存下來的位置，
 * 其他的依序補進下一個沒被佔走的格子。都沒拖過就是原本的格狀排列。
 *
 * 補位要避開存檔裡所有仍存在的機器的位置，不只這次要畫的：篩選中沒畫出來的機器
 * 雖然不在 vmNodes 裡，它的存檔位置仍佔著那格，補進去等於兩台疊在同一格。
 * existingIds 給了就只認裡面的機器（已刪除的機器不擋格子），沒給就認 saved 裡的全部。
 *
 * @param {Array<{ id: string }>} vmNodes 群組內要畫的機器（已排序）
 * @param {Record<string, { x: number, y: number }>} [saved] 這個群組存下來的機器位置
 * @param {Set<string> | string[]} [existingIds] 這個群組仍存在的機器 id
 * @returns {Map<string, { x: number, y: number }>}
 */
export function placeGroupMembers(vmNodes, saved = {}, existingIds = null) {
  const L = GROUP_LAYOUT;
  const placed = new Map();
  const taken = [];
  const existing = existingIds ? new Set(existingIds) : null;
  for (const [id, position] of Object.entries(saved ?? {})) {
    if (!position || typeof position.x !== "number" || typeof position.y !== "number") continue;
    if (existing && !existing.has(id)) continue;
    taken.push(position);
  }
  for (const vm of vmNodes) {
    const position = saved?.[vm.id];
    if (!position) continue;
    placed.set(vm.id, { x: position.x, y: position.y });
  }
  const blocked = (slot) => taken.some((p) => (
    slot.x < p.x + L.cardW + NODE_GAP && p.x - NODE_GAP < slot.x + L.cardW
    && slot.y < p.y + L.cardH + NODE_GAP && p.y - NODE_GAP < slot.y + L.cardH
  ));
  let index = 0;
  for (const vm of vmNodes) {
    if (placed.has(vm.id)) continue;
    while (blocked(gridSlot(index))) index += 1;
    placed.set(vm.id, gridSlot(index));
    index += 1;
  }
  return placed;
}

/**
 * 依框內機器的位置算群組框：左邊留 padX、上面留標題列、右下留格距，
 * 機器拖到框外框就長大、往內收框就跟著縮。
 *
 * @param {Iterable<{ x: number, y: number }>} memberPositions 機器相對於框的位置
 * @returns {{ shift: { x: number, y: number }, width: number, height: number }}
 *   shift：機器位置都要減掉、框位置要加上的量（最左上那台回到 padX／標題列下方，畫面上機器原地不動）
 */
export function fitGroupFrame(memberPositions) {
  const L = GROUP_LAYOUT;
  const list = [...memberPositions];
  if (!list.length) {
    return { shift: { x: 0, y: 0 }, width: FRAME_MIN_W, height: L.header + L.cardH + FRAME_PAD_BOTTOM };
  }
  const xs = list.map((p) => p.x);
  const ys = list.map((p) => p.y);
  const shift = {
    x: Math.round(Math.min(...xs) - L.padX),
    y: Math.round(Math.min(...ys) - L.header),
  };
  return {
    shift,
    width: Math.max(FRAME_MIN_W, Math.round(Math.max(...xs) - shift.x + L.cardW + FRAME_PAD_RIGHT)),
    height: Math.round(Math.max(...ys) - shift.y + L.cardH + FRAME_PAD_BOTTOM),
  };
}

/**
 * 拖完框內機器後，把群組框重新貼合框內機器（頁面的 onNodeDragStop 用）。
 * 拖曳中 expandParent 只會把框撐大、而且框邊緊貼著卡片；放開時照 fitGroupFrame 補回留白，往內收的也縮回來。
 *
 * @param {Array} nodes 畫布上所有節點（拖曳結束、推開後的位置）
 * @param {string} groupId 群組框節點 id
 * @returns {{ id: string, groupKey: string, position: { x: number, y: number },
 *   width: number, height: number, savedOffset: { x: number, y: number },
 *   members: Map<string, { x: number, y: number }> } | null}
 *   框的新位置與大小、框內每台機器的新位置（相對於框）；
 *   savedOffset：篩選中沒畫出來的機器，存的位置要減掉這個量才會跟新的框對得上
 */
export function refitGroup(nodes, groupId) {
  const frame = nodes.find((node) => node.id === groupId);
  const children = nodes.filter((node) => node.parentId === groupId && !node.hidden);
  if (!frame || !children.length) return null;
  const { shift, width, height } = fitGroupFrame(children.map((node) => node.position));
  /* 存的位置畫出來時已減過 memberShift，這次貼合再減 shift */
  const drawn = frame.data?.memberShift ?? { x: 0, y: 0 };
  return {
    id: groupId,
    groupKey: frame.data.groupKey,
    position: { x: Math.round(frame.position.x + shift.x), y: Math.round(frame.position.y + shift.y) },
    width,
    height,
    savedOffset: { x: drawn.x + shift.x, y: drawn.y + shift.y },
    members: new Map(children.map((node) => [node.id, {
      x: Math.round(node.position.x - shift.x),
      y: Math.round(node.position.y - shift.y),
    }])),
  };
}

/** 把 refitGroup 的結果套到畫布節點上；沒有要改的就原陣列照回 */
export function applyGroupRefits(nodes, refits) {
  if (!refits.length) return nodes;
  const frames = new Map(refits.map((refit) => [refit.id, refit]));
  const members = new Map(refits.flatMap((refit) => [...refit.members]));
  return nodes.map((node) => {
    const frame = frames.get(node.id);
    if (frame) {
      /* width／height 也要寫：拖曳中 expandParent 寫進去的屬性比 style 優先，不覆蓋框會停在撐大的尺寸 */
      /* measured 也先換成新尺寸：接著要拿它算讓位（makeRoomFor），ReactFlow 量到後會再覆蓋 */
      /* memberShift 換算已算進這次的 savedOffset，套完就歸零：不歸零的話，沒重建畫布時
         連續拖第二次會把同一筆位移再減一次，沒畫出來的機器存的位置就偏掉 */
      return {
        ...node,
        position: frame.position,
        width: frame.width,
        height: frame.height,
        measured: { width: frame.width, height: frame.height },
        style: { ...node.style, width: frame.width, height: frame.height },
        data: { ...node.data, memberShift: { x: 0, y: 0 } },
      };
    }
    const position = members.get(node.id);
    return position ? { ...node, position } : node;
  });
}

/**
 * 依分組／收合／篩選，把 buildFlow 的結果轉成畫面上要畫的節點與邊。
 *
 * @param {{ nodes, edges }} flow buildFlow 的輸出
 * @param {Array} rawEdges 拓撲原始邊（篩「只看有規則」用）
 * @param {object} options
 * @param {boolean} options.grouped
 * @param {(group) => boolean} options.isCollapsed 群組是否收合（搜尋中由這裡強制展開）
 * @param {object} options.filter { query, groupKey, onlyExposed }
 * @param {object} options.positions 分組模式的拖曳位置
 *   { groups: { [key]: {x,y} }, gateway: {x,y}, members: { [key]: { [vm id]: {x,y} } } }
 *   groups 是群組框（只有一台、不畫框的群組就是那台機器）的位置；members 是框內機器相對於框的位置
 * @param {(key) => void} options.onExpandGroup 點收合後的合併連線時展開群組
 * @param {(key) => void} options.onToggleGroup 群組標題的收合切換
 * @returns {{ nodes, edges, groups, totalVms, visibleVms }}
 */
export function applyView(flow, rawEdges, {
  grouped = false,
  isCollapsed = () => false,
  filter = {},
  positions = {},
  onExpandGroup,
  onToggleGroup,
} = {}) {
  const vmNodes = flow.nodes.filter((n) => n.type === "vm");
  const gateway = flow.nodes.find((n) => n.type === "gateway");
  const visible = filterVmNodes(vmNodes, rawEdges, filter);
  const visibleIds = new Set(visible.map((n) => n.id));
  const summary = { totalVms: vmNodes.length, visibleVms: visible.length };

  /* 篩光了：網際網路節點也一起收掉，畫布讓給「沒有符合條件的機器」的空狀態 */
  if (vmNodes.length > 0 && visible.length === 0) {
    return { ...summary, groups: [], nodes: [], edges: [] };
  }

  /* 不分組：沿用後端存的單機位置，只把篩掉的機器與它們的線拿掉 */
  if (!grouped) {
    const keep = (id) => id === GATEWAY_KEY || visibleIds.has(id);
    return {
      ...summary,
      groups: [],
      nodes: [...(gateway ? [gateway] : []), ...visible],
      edges: flow.edges.filter((e) => keep(e.source) && keep(e.target)),
    };
  }

  const L = GROUP_LAYOUT;
  /* 搜尋中：命中的機器一定要看得到，所在群組強制展開 */
  const searching = Boolean(filter.query?.trim());
  /* 本來就只有一台的群組（看全部機器，不看篩選後）不畫框：框只會多佔一層、沒有分組意義。
     篩選後只剩一台的仍保留框，才看得出它屬於哪個班級 */
  const allGroups = buildGroups(vmNodes);
  const singleKeys = new Set(allGroups.filter((g) => g.total === 1).map((g) => g.key));
  /* 未篩選時每個群組的全部成員：補位要避開被篩掉但仍存在的機器的存檔位置 */
  const allMemberIds = new Map(allGroups.map((g) => [g.key, new Set(g.vmNodes.map((n) => n.id))]));
  const groups = buildGroups(visible, rawEdges).map((group) => ({
    ...group,
    single: singleKeys.has(group.key),
    collapsed: searching || singleKeys.has(group.key) ? false : Boolean(isCollapsed(group)),
  }));

  let nodes = [];
  const owner = new Map(); // vm id → 收合時代表它的群組節點 id
  const expandedFrameIds = [];
  let cursorY = L.originY;
  let maxWidth = 0;

  for (const group of groups) {
    if (group.single) {
      /* 單機：預設對齊群組框內第一欄的卡片位置；拖過就照拖的位置（存在 groups，它就是這個群組） */
      nodes.push({
        ...group.vmNodes[0],
        position: positions.groups?.[group.key] ?? { x: L.originX + L.padX, y: cursorY },
      });
      cursorY += L.cardH + L.gap;
      maxWidth = Math.max(maxWidth, FRAME_MIN_W);
      continue;
    }
    const id = groupNodeId(group.key);
    /* 展開：框內機器先定位，框再貼著它們算大小；收合只是一張固定大小的摘要卡 */
    const members = group.collapsed ? null : placeGroupMembers(
      group.vmNodes, positions.members?.[group.key], allMemberIds.get(group.key),
    );
    if (!group.collapsed) expandedFrameIds.push(id);
    const frame = members
      ? fitGroupFrame(members.values())
      : { shift: { x: 0, y: 0 }, width: L.collapsedW, height: L.collapsedH };
    const { width, height, shift } = frame;
    const saved = positions.groups?.[group.key];
    /* 機器被篩掉、刪掉後最左上那台換人，框要跟著挪才包得住、機器才不會跟著跳；
       沒拖過的框照堆疊位置排（存檔時框與機器一起存，所以自動排的框不會有位移） */
    const position = saved
      ? { x: saved.x + shift.x, y: saved.y + shift.y }
      : { x: L.originX, y: cursorY };
    cursorY += height + L.gap;
    maxWidth = Math.max(maxWidth, width);

    /* 父節點必須排在子節點前面（ReactFlow 的規定） */
    nodes.push({
      id,
      type: "vmGroup",
      position,
      style: { width, height },
      data: {
        groupKey: group.key,
        label: groupLabelOf(group.key),
        total: group.total,
        running: group.running,
        exposed: group.exposed,
        rules: group.rules,
        collapsed: group.collapsed,
        /* 存下來的機器位置畫出來時減掉的量：篩選中沒畫出來的機器，存的位置要靠它換算（見 refitGroup） */
        memberShift: shift,
        /* 搜尋中群組被強制展開，這時切收合只會寫進覆寫、清掉搜尋後才突然收起：先不給切 */
        onToggle: searching ? undefined : onToggleGroup,
      },
      selectable: false,
      zIndex: -1,
    });

    for (const vm of group.vmNodes) {
      if (!members) {
        owner.set(vm.id, id);
        continue;
      }
      const member = members.get(vm.id);
      nodes.push({
        ...vm,
        /* 框標題已寫明班級／類型，框內的卡不再掛來源徽章 */
        data: { ...vm.data, inGroup: true },
        parentId: id,
        /* 可以拖到框外：拖的當下框就跟著長大，放開後頁面再用 fitGroupFrame 把框貼回機器外圍 */
        expandParent: true,
        position: { x: member.x - shift.x, y: member.y - shift.y },
      });
    }
  }

  if (gateway) {
    const totalHeight = Math.max(cursorY - L.gap - L.originY, L.gatewaySize);
    nodes.push({
      ...gateway,
      position: positions.gateway ?? {
        x: L.originX + maxWidth + L.gatewayGap,
        y: L.originY + (totalHeight - L.gatewaySize) / 2,
      },
    });
  }

  /* 展開的框比收合卡寬很多，照存的座標放的單機、其他群組與網際網路節點可能被蓋住：
     逐個展開框讓位（只改這次畫出來的畫面，不寫回存檔）。自動堆疊的位置彼此間隔
     剛好是 gap，makeRoomFor 不會動它們，只有存檔位置落在展開框裡的才會被推開 */
  if (expandedFrameIds.length) {
    /* 網際網路節點還沒量到尺寸：給 makeRoomFor 正確的尺寸，否則會用機器卡的備援尺寸判斷 */
    let sized = nodes.map((node) => (node.id === GATEWAY_KEY
      ? { ...node, width: L.gatewaySize, height: L.gatewaySize }
      : node));
    for (const frameId of expandedFrameIds) {
      const moves = makeRoomFor(sized, [frameId], { gap: L.gap });
      if (!moves.size) continue;
      sized = sized.map((node) => (moves.has(node.id) ? { ...node, position: moves.get(node.id) } : node));
      nodes = nodes.map((node) => (moves.has(node.id) ? { ...node, position: moves.get(node.id) } : node));
    }
  }

  /* 邊：端點落在收合群組裡就改接到群組節點；同一對端點的併成一條並記條數 */
  const resolve = (id) => (id === GATEWAY_KEY ? id : visibleIds.has(id) ? owner.get(id) ?? id : null);
  const merged = new Map();
  const edges = [];
  for (const edge of flow.edges) {
    const source = resolve(edge.source);
    const target = resolve(edge.target);
    if (!source || !target) continue; // 一端被篩掉
    if (source === target) continue; // 同一個收合群組內部的連線
    if (!isGroupNodeId(source) && !isGroupNodeId(target)) {
      edges.push(edge);
      continue;
    }
    const key = `${source}->${target}`;
    const hit = merged.get(key);
    if (hit) {
      hit.members.push(edge);
      continue;
    }
    merged.set(key, { source, target, members: [edge] });
  }

  for (const { source, target, members } of merged.values()) {
    const first = members[0];
    const groupId = isGroupNodeId(source) ? source : target;
    const groupKey = groupKeyOfId(groupId);
    edges.push({
      ...first,
      id: `agg-${source}-${target}`,
      source,
      target,
      /* 只有每一條都是上網線時才跟著上網線開關藏起來 */
      hidden: members.every((m) => m.hidden),
      data: {
        ...first.data,
        /* 代表邊：方向（入站／出站／內部）與第一條相同，顏色與箭頭照舊 */
        edge: { ...first.data.edge, ports: members.length === 1 ? first.data.edge.ports : [] },
        aggregateCount: members.length,
        selected: false,
        onSelect: onExpandGroup ? () => onExpandGroup(groupKey) : undefined,
      },
    });
  }

  return { ...summary, groups, nodes, edges: relane(edges) };
}
