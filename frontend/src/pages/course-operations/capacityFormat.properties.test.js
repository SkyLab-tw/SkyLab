import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { bytesToGb, capacityNodeRows, mbToGb } from "./capacityFormat";

const GIB = 1024 ** 3;

const nodeName = fc.stringMatching(/^pve-?[a-z0-9]{1,6}$/);
const bytes = fc.integer({ min: 0, max: 512 * GIB });
const cores = fc.double({ min: 0, max: 256, noNaN: true });

/* 可用量有時與需要量無關、有時就在需要量附近（判斷不足的邊界才是會出事的地方） */
const plan = fc
  .record({
    machines: fc.integer({ min: 0, max: 60 }),
    cpu_cores: fc.integer({ min: 0, max: 256 }),
    memory_bytes: bytes,
    cpuNear: fc.double({ min: -2, max: 2, noNaN: true }),
    memoryNear: fc.integer({ min: -2 * GIB, max: 2 * GIB }),
    cpuMode: fc.constantFrom("missing", "independent", "near"),
    memoryMode: fc.constantFrom("missing", "independent", "near"),
    independentCpu: cores,
    independentMemory: bytes,
  })
  .map((raw) => ({
    machines: raw.machines,
    cpu_cores: raw.cpu_cores,
    memory_bytes: raw.memory_bytes,
    available_cpu_cores: { missing: null, independent: raw.independentCpu, near: Math.max(0, raw.cpu_cores + raw.cpuNear) }[raw.cpuMode],
    available_memory_bytes: {
      missing: null,
      independent: raw.independentMemory,
      near: Math.max(0, raw.memory_bytes + raw.memoryNear),
    }[raw.memoryMode],
  }));

const placementPlan = fc.dictionary(nodeName, plan, { maxKeys: 6 });

describe("capacityFormat properties", () => {
  it("shows GB with at most one decimal and never drops more than 0.05 GB", async () => {
    await fc.assert(
      fc.property(bytes, (value) => {
        const shown = bytesToGb(value);
        expect(Math.round(shown * 10)).toBeCloseTo(shown * 10, 9);
        expect(Math.abs(shown - value / GIB)).toBeLessThanOrEqual(0.05 + 1e-9);
      }),
    );
  });

  it("agrees between the MB and bytes paths for the same amount", async () => {
    await fc.assert(
      fc.property(fc.integer({ min: 0, max: 512 * 1024 }), (mb) => {
        expect(mbToGb(mb)).toBe(bytesToGb(mb * 1024 * 1024));
      }),
    );
  });

  it("is monotone: more bytes never display as fewer GB", async () => {
    await fc.assert(
      fc.property(bytes, bytes, (a, b) => {
        const [low, high] = a <= b ? [a, b] : [b, a];
        expect(bytesToGb(high)).toBeGreaterThanOrEqual(bytesToGb(low));
      }),
    );
  });

  it("lists every node exactly once, sorted, whatever order the keys arrive in", async () => {
    await fc.assert(
      fc.property(placementPlan, fc.integer(), (planByNode, seed) => {
        const entries = Object.entries(planByNode);
        // 換一個插入順序
        const shuffled = Object.fromEntries(
          entries.map((entry, index) => [entry, (index * 7919 + seed) % 1009]).sort((a, b) => a[1] - b[1]).map(([entry]) => entry),
        );
        const rows = capacityNodeRows(planByNode);
        expect(rows.map((row) => row.node)).toEqual(Object.keys(planByNode).sort((a, b) => a.localeCompare(b)));
        expect(capacityNodeRows(shuffled)).toEqual(rows);
      }),
    );
  });

  it("flags a shortage exactly when the node reports less than it needs, never when availability is unknown", async () => {
    await fc.assert(
      fc.property(placementPlan, (planByNode) => {
        for (const row of capacityNodeRows(planByNode)) {
          const source = planByNode[row.node];
          const availableCpu = source.available_cpu_cores ?? null;
          const availableMemory = source.available_memory_bytes ?? null;
          if (availableCpu == null) expect([row.cpuAvailable, row.shortCpu]).toEqual(["—", false]);
          else expect(row.shortCpu).toBe(availableCpu < (source.cpu_cores ?? 0));
          if (availableMemory == null) expect([row.memoryAvailable, row.shortMemory]).toEqual(["—", false]);
          else expect(row.shortMemory).toBe(availableMemory < (source.memory_bytes ?? 0));
        }
      }),
    );
  });

  it("never shows the available amount above the need on a row flagged short", async () => {
    await fc.assert(
      fc.property(placementPlan, (planByNode) => {
        for (const row of capacityNodeRows(planByNode)) {
          if (row.shortMemory) expect(row.memoryAvailable).toBeLessThanOrEqual(row.memoryNeed);
          if (row.shortCpu) expect(row.cpuAvailable).toBeLessThanOrEqual(row.cpuNeed);
        }
      }),
    );
  });

  /* 檔頭註解：「取整數會把『需要 7.5 GB、可用 7.9 GB』顯示成『7 / 7』，老師看到兩邊一樣卻被判不足，
     會以為計算錯了」。改成一位小數後同樣的事仍會在 0.1 GB／0.1 核的尺度發生：
     可用量四捨五入（不是無條件捨去），差不到 0.05 時兩邊顯示一樣、卻標成不足 */
  // Regression: 560dd7e3 「需要 7、可用 7」卻判不足；一位小數只把問題縮小，沒有消除
  // 修正前的反例：可用 3.96 核、需要 4 核顯示成「4 / 4」並標不足（記憶體同理）
  it("never shows equal need and availability on a row flagged short", async () => {
    await fc.assert(
      fc.property(placementPlan, (planByNode) => {
        for (const row of capacityNodeRows(planByNode)) {
          if (row.shortMemory) expect(row.memoryAvailable).toBeLessThan(row.memoryNeed);
          if (row.shortCpu) expect(row.cpuAvailable).toBeLessThan(row.cpuNeed);
        }
      }),
    );
  });

  it("returns no rows for a missing plan and tolerates plans without optional fields", async () => {
    await fc.assert(
      fc.property(fc.constantFrom(undefined, null, {}), fc.dictionary(nodeName, fc.constant({}), { maxKeys: 4 }), (empty, bare) => {
        expect(capacityNodeRows(empty)).toEqual([]);
        for (const row of capacityNodeRows(bare)) {
          expect(row).toMatchObject({ machines: 0, cpuNeed: 0, memoryNeed: 0, shortCpu: false, shortMemory: false });
        }
      }),
    );
  });
});
