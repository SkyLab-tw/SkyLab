import { describe, it, expect } from "vitest";
import { NODE_GAP, applyMoves, makeRoomFor, nearestFreeSpot, settleDraggedNodes, settleDroppedNodes } from "./nodeSpacing";

const vm = (id, x, y, extra = {}) => ({
  id, type: "vm", position: { x, y }, measured: { width: 180, height: 68 }, ...extra,
});

/* 兩個範圍之間是否至少隔 gap */
const spaced = (a, b, gap = NODE_GAP) => !(
  a.x < b.x + b.w + gap && b.x - gap < a.x + a.w
  && a.y < b.y + b.h + gap && b.y - gap < a.y + a.h
);

describe("settleDroppedNodes", () => {
  it("放下的位置本來就夠空：不挪", () => {
    const nodes = [vm("a", 0, 0), vm("b", 300, 0)];
    expect(settleDroppedNodes(nodes, ["b"]).size).toBe(0);
  });

  it("緊貼在旁邊（只隔 6px）：往外推到剛好隔 NODE_GAP，另一軸不動", () => {
    const nodes = [vm("nginx", 0, 0), vm("mariadb", 186, 38)];
    const moves = settleDroppedNodes(nodes, ["mariadb"]);
    expect(moves.get("mariadb")).toEqual({ x: 180 + NODE_GAP, y: 38 });
    expect(moves.has("nginx")).toBe(false);
  });

  it("整張疊上去：挪到最近的一側", () => {
    const nodes = [vm("a", 0, 0), vm("b", 0, 0)];
    const spot = settleDroppedNodes(nodes, ["b"]).get("b");
    expect(spot.x).toBe(0);
    expect(Math.abs(spot.y)).toBe(68 + NODE_GAP);
  });

  it("推開時不會推進第三台：找離放下位置最近、跟每台都隔得開的地方", () => {
    const a = vm("a", 0, 0);
    const b = vm("b", 0, 68 + NODE_GAP);
    const dropped = vm("c", 10, 40);
    const spot = settleDroppedNodes([a, b, dropped], ["c"]).get("c");
    expect(spot).toEqual({ x: 10, y: -68 - NODE_GAP });
    const rect = { ...spot, w: 180, h: 68 };
    expect(spaced(rect, { x: 0, y: 0, w: 180, h: 68 })).toBe(true);
    expect(spaced(rect, { x: 0, y: 68 + NODE_GAP, w: 180, h: 68 })).toBe(true);
  });

  it("群組框撐大蓋到下面的群組：下面的讓開，再往下的接著讓（連鎖），框裡的機器不動", () => {
    const grown = vm("grown", 0, 0, { type: "vmGroup", measured: { width: 662, height: 252 } });
    const card = vm("card", 0, 202, { type: "vmGroup", measured: { width: 260, height: 84 } });
    const next = vm("next", 0, 326, { type: "vmGroup", measured: { width: 662, height: 162 } });
    const child = vm("child", 16, 58, { parentId: "grown" });
    const moves = makeRoomFor([grown, card, next, child], ["grown"], { gap: 40 });
    expect(moves.get("card")).toEqual({ x: 0, y: 252 + 40 });
    expect(moves.get("next")).toEqual({ x: 0, y: 252 + 40 + 84 + 40 });
    expect(moves.has("grown")).toBe(false);
    expect(moves.has("child")).toBe(false);
  });

  it("沒蓋到就什麼都不挪", () => {
    const grown = vm("grown", 0, 0, { type: "vmGroup", measured: { width: 662, height: 162 } });
    const below = vm("below", 0, 202, { type: "vmGroup", measured: { width: 260, height: 84 } });
    expect(makeRoomFor([grown, below], ["grown"], { gap: 40 }).size).toBe(0);
  });

  it("touchGap 為 0 時只在真的重疊才推：相距 30px 不動，預設仍以 gap 判斷", () => {
    const fixed = vm("fixed", 0, 0, { type: "vmGroup", measured: { width: 662, height: 162 } });
    const near = vm("near", 0, 192);
    expect(makeRoomFor([fixed, near], ["fixed"], { gap: 40, touchGap: 0 }).size).toBe(0);
    expect(makeRoomFor([fixed, near], ["fixed"], { gap: 40 }).get("near")).toEqual({ x: 0, y: 202 });
  });

  it("touchGap 為 0 時重疊要推到相距 gap", () => {
    const fixed = vm("fixed", 0, 0, { type: "vmGroup", measured: { width: 662, height: 162 } });
    const overlapping = vm("overlapping", 0, 100);
    expect(makeRoomFor([fixed, overlapping], ["fixed"], { gap: 40, touchGap: 0 }).get("overlapping"))
      .toEqual({ x: 0, y: 162 + 40 });
  });

  it("只跟同一層比：最上層的節點不管群組框裡的機器（相對座標），藏起來的節點也不算", () => {
    const nodes = [
      vm("group", 0, 0, { type: "vmGroup", measured: { width: 440, height: 160 } }),
      vm("child", 500, 0, { parentId: "group" }),
      vm("hidden", 500, 0, { hidden: true }),
      vm("dropped", 500, 0),
    ];
    expect(settleDroppedNodes(nodes, ["dropped"]).size).toBe(0);
  });

  it("群組框裡的機器只跟同一個框的機器保持間距，不管框外與別的框", () => {
    const nodes = [
      vm("group", 0, 0, { type: "vmGroup", measured: { width: 662, height: 162 } }),
      vm("sibling", 16, 58, { parentId: "group" }),
      vm("elsewhere", 230, 58, { parentId: "other-group" }),
      vm("top", 230, 58),
      vm("dropped", 200, 58, { parentId: "group" }),
    ];
    /* 只被同框的 sibling 推開到隔 NODE_GAP；座標相同的別框機器、最上層節點都不算 */
    expect(settleDroppedNodes(nodes, ["dropped"]).get("dropped")).toEqual({ x: 16 + 180 + NODE_GAP, y: 58 });
  });

  it("movable 排除的節點（群組框）照放不推，但仍是其他節點的障礙", () => {
    const group = vm("group", 0, 0, { type: "vmGroup", measured: { width: 440, height: 160 } });
    const below = vm("below", 0, 200);
    const gateway = vm("gateway", 450, 0, { type: "gateway", measured: { width: 90, height: 90 } });
    const nodes = [{ ...group, position: { x: 0, y: 60 } }, below, gateway];
    const moves = settleDroppedNodes(nodes, ["group", "gateway"], { movable: (node) => node.type !== "vmGroup" });
    expect(moves.has("group")).toBe(false);
    /* 網際網路節點仍要避開剛放下的群組框 */
    expect(moves.get("gateway")).toEqual({ x: 440 + NODE_GAP, y: 0 });
  });

  it("一次放下好幾台：逐台安置，彼此也隔得開", () => {
    const nodes = [vm("a", 0, 0), vm("b", 10, 10), vm("c", 20, 20)];
    const moves = settleDroppedNodes(nodes, ["b", "c"]);
    const at = (id) => ({ ...(moves.get(id) ?? nodes.find((n) => n.id === id).position), w: 180, h: 68 });
    expect(spaced(at("a"), at("b"))).toBe(true);
    expect(spaced(at("a"), at("c"))).toBe(true);
    expect(spaced(at("b"), at("c"))).toBe(true);
  });

  it("拖曳結束：以拖曳給的最終位置為準（畫布 state 還慢一拍），回傳挪好的拖曳節點", () => {
    const canvas = [vm("nginx", 0, 0), vm("mariadb", 600, 300)]; // 畫布還停在拖之前
    const { moves, dragged } = settleDraggedNodes(canvas, [vm("mariadb", 186, 38)]);
    expect(dragged).toHaveLength(1);
    expect(dragged[0].position).toEqual({ x: 180 + NODE_GAP, y: 38 });
    expect(applyMoves(canvas, moves)[1].position).toEqual({ x: 180 + NODE_GAP, y: 38 });
    /* 沒有要挪的：原陣列照回 */
    expect(applyMoves(canvas, new Map())).toBe(canvas);
  });

  it("小數座標剛好隔 gap 的候選不被浮點誤差誤判成擋住：往左推 32.7px 而不是往上推 82.4px", () => {
    const obstacle = { x: -105.68030355895579, y: 641.18, w: 180, h: 68 };
    const rect = { x: -276.96, y: 631.62, w: 180, h: 68 };
    expect(nearestFreeSpot(rect, [obstacle])).toEqual({
      x: obstacle.x - NODE_GAP - rect.w,
      y: rect.y,
    });
  });

  it("小數座標剛好隔 gap 的原位算夠空，不挪", () => {
    const obstacle = { x: 100.123456789, y: 50.987654321, w: 180, h: 68 };
    const rect = { x: obstacle.x - NODE_GAP - 180, y: obstacle.y, w: 180, h: 68 };
    expect(nearestFreeSpot(rect, [obstacle])).toBeNull();
  });

  it("expandParent 子節點往左拖出父框：畫布已夾到 0 時用畫布位置，不多減一次父框位移", () => {
    const group = vm("group", 70, 100, { type: "vmGroup", measured: { width: 440, height: 160 } });
    const childCanvas = vm("child", 0, 20, { parentId: "group", expandParent: true });
    const childDragged = vm("child", -30, 20, { parentId: "group", expandParent: true });
    const { moves, dragged } = settleDraggedNodes([group, childCanvas], [childDragged]);
    expect(moves.size).toBe(0);
    expect(dragged[0].position).toEqual({ x: 0, y: 20 });
  });

  it("expandParent 子節點往上拖出父框：畫布已夾到 0 時用畫布位置", () => {
    const group = vm("group", 100, 55, { type: "vmGroup", measured: { width: 440, height: 160 } });
    const childCanvas = vm("child", 16, 0, { parentId: "group", expandParent: true });
    const childDragged = vm("child", 16, -45, { parentId: "group", expandParent: true });
    const { moves, dragged } = settleDraggedNodes([group, childCanvas], [childDragged]);
    expect(moves.size).toBe(0);
    expect(dragged[0].position).toEqual({ x: 16, y: 0 });
  });

  it("畫布還停在上一格時保留拖曳給的位置，不拿舊的畫布位置蓋掉最後一段移動", () => {
    const group = vm("group", 100, 100, { type: "vmGroup", measured: { width: 440, height: 160 } });
    const childCanvas = vm("child", 10, 20, { parentId: "group", expandParent: true });
    const childDragged = vm("child", -30, 20, { parentId: "group", expandParent: true });
    const { dragged } = settleDraggedNodes([group, childCanvas], [childDragged]);
    expect(dragged[0].position).toEqual({ x: -30, y: 20 });
  });

  it("不是 expandParent 的子節點可以停在父框外，負座標照放", () => {
    const group = vm("group", 100, 100, { type: "vmGroup", measured: { width: 440, height: 160 } });
    const childCanvas = vm("child", 10, 20, { parentId: "group" });
    const childDragged = vm("child", -30, 20, { parentId: "group" });
    const { dragged } = settleDraggedNodes([group, childCanvas], [childDragged]);
    expect(dragged[0].position).toEqual({ x: -30, y: 20 });
  });

  it("夾正子節點位置後再算間距：用夾正的位置找最近空位", () => {
    const group = vm("group", 70, 100, { type: "vmGroup", measured: { width: 440, height: 160 } });
    const right = vm("right", 200, 20, { parentId: "group", expandParent: true });
    const left = vm("left", -100, 20, { parentId: "group", expandParent: true });
    const childCanvas = vm("child", 0, 20, { parentId: "group", expandParent: true });
    const childDragged = vm("child", -30, 20, { parentId: "group", expandParent: true });
    const { moves } = settleDraggedNodes([group, right, left, childCanvas], [childDragged]);
    expect(moves.get("child")).toEqual({ x: 0, y: 20 - 68 - NODE_GAP });
  });

  it("量到尺寸前用 style 寬高（群組框）或預設卡片大小", () => {
    expect(nearestFreeSpot({ x: 0, y: 0, w: 10, h: 10 }, [])).toBeNull();
    const nodes = [
      { id: "g", position: { x: 0, y: 0 }, style: { width: 400, height: 200 } },
      { id: "d", position: { x: 390, y: 0 } },
    ];
    expect(settleDroppedNodes(nodes, ["d"]).get("d")).toEqual({ x: 400 + NODE_GAP, y: 0 });
  });
});
