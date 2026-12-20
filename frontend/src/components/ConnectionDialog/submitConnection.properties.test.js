/**
 * submitConnection 的性質測試（fast-check）：入站多筆發布途中失敗、使用者照對話框的流程重送，
 * 不管在哪一筆失敗、失敗幾次，最後每一筆都剛好發布一次，不會撞上「此 port 已發布」。
 * 範例測試在 submitConnection.regressions.test.js。
 */

import * as fc from "fast-check";
import { beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("../../services/firewall", () => ({
  createConnection: vi.fn(),
  createVmRule: vi.fn(),
  publishService: vi.fn(),
}));

import { createConnection, publishService } from "../../services/firewall";
import { buildInboundPayload, removePublishedRows } from "./connectionPayload";
import { submitInbound } from "./submitConnection";

beforeEach(() => {
  vi.clearAllMocks();
});

/* 假後端：同一個 port/協定只能發布一次（真的後端也擋），另外照排程在第 n 次呼叫時失敗 */
function fakeBackend(failSchedule) {
  const published = new Set();
  let call = 0;
  let duplicateHits = 0;
  let rawSent = 0;
  const fails = new Set(failSchedule);
  publishService.mockImplementation(async (_vmid, payload) => {
    call += 1;
    if (fails.has(call)) throw new Error(`boom #${call}`);
    const key = `${payload.port}/${payload.protocol}`;
    if (published.has(key)) {
      duplicateHits += 1;
      throw new Error(`${key} already published`);
    }
    published.add(key);
  });
  createConnection.mockImplementation(async () => {
    call += 1;
    if (fails.has(call)) throw new Error(`boom #${call}`);
    rawSent += 1;
  });
  return { published, stats: () => ({ duplicateHits, rawSent }) };
}

/* ConnectionDialog 失敗後的處理：已成功的從表單拿掉，拿光了補一列空白 */
function afterFailure(rows, res, mode) {
  if (!res.published?.length) return rows;
  const field = mode === "port_forward" ? "internalPort" : "port";
  const left = removePublishedRows(rows, res.published, field);
  if (left.length) return left;
  return [mode === "port_forward" ? { externalPort: "", internalPort: "", protocol: "tcp" } : { port: "", protocol: "tcp" }];
}

async function submitUntilDone(mode, rows) {
  let current = rows;
  for (let attempt = 0; attempt < 20; attempt++) {
    const built = buildInboundPayload(mode === "port_forward"
      ? { mode, forwardRows: current }
      : { mode, firewallRows: current });
    if (built.error) return { built, attempt };
    const res = await submitInbound({ vmid: 101, publish: built.publish, raw: built.raw });
    if (res.ok) return { res, attempt };
    expect(res.partialDone).toBe(res.published?.length ?? 0);
    current = afterFailure(current, res, mode);
  }
  throw new Error("never finished");
}

/* 每列的 port/協定不重複（同一個 port 填兩次本來就會被後端擋） */
const portRowsArb = fc.uniqueArray(
  fc.record({ port: fc.integer({ min: 1, max: 65535 }), protocol: fc.constantFrom("tcp", "udp", "icmp", "icmpv6") }),
  { minLength: 1, maxLength: 7, selector: (r) => (r.protocol.startsWith("icmp") ? r.protocol : `${r.port}/${r.protocol}`) },
).map((rows) => rows.map((r) => ({ port: r.protocol.startsWith("icmp") ? "" : String(r.port), protocol: r.protocol })));

const forwardRowsArb = fc.uniqueArray(
  fc.record({ external: fc.integer({ min: 1, max: 65535 }), internal: fc.integer({ min: 1, max: 65535 }), protocol: fc.constantFrom("tcp", "udp") }),
  { minLength: 1, maxLength: 7, selector: (r) => `${r.internal}/${r.protocol}` },
).map((rows) => rows.map((r) => ({ externalPort: String(r.external), internalPort: String(r.internal), protocol: r.protocol })));

const failScheduleArb = fc.uniqueArray(fc.integer({ min: 1, max: 30 }), { maxLength: 5 });

describe("retrying a partially failed publish", () => {
  // Regression: 3c4c25ac 途中失敗後已成功的列留在表單，重送先撞上「此 port 已發布」而永遠到不了後面的列
  it("firewall_only: every row ends up published exactly once, and the portless rule is sent once", async () => {
    await fc.assert(
      fc.asyncProperty(portRowsArb, failScheduleArb, async (rows, schedule) => {
        vi.clearAllMocks();
        const backend = fakeBackend(schedule);
        const expected = buildInboundPayload({ mode: "firewall_only", firewallRows: rows });
        const { res } = await submitUntilDone("firewall_only", rows);
        expect(res.ok).toBe(true);
        expect(backend.stats().duplicateHits).toBe(0);
        expect([...backend.published].sort()).toEqual(expected.publish.map((p) => `${p.port}/${p.protocol}`).sort());
        expect(backend.stats().rawSent).toBe(expected.raw.length > 0 ? 1 : 0);
      }),
    );
  });

  // Regression: 3c4c25ac 同上，對外 port 轉發
  it("port_forward: every row ends up published exactly once", async () => {
    await fc.assert(
      fc.asyncProperty(forwardRowsArb, failScheduleArb, async (rows, schedule) => {
        vi.clearAllMocks();
        const backend = fakeBackend(schedule);
        const expected = buildInboundPayload({ mode: "port_forward", forwardRows: rows });
        const { res } = await submitUntilDone("port_forward", rows);
        expect(res.ok).toBe(true);
        expect(backend.stats().duplicateHits).toBe(0);
        expect([...backend.published].sort()).toEqual(expected.publish.map((p) => `${p.port}/${p.protocol}`).sort());
      }),
    );
  });

  it("reports exactly the publishes that went through before the failure, in order", async () => {
    await fc.assert(
      fc.asyncProperty(portRowsArb, fc.integer({ min: 1, max: 8 }), async (rows, failAt) => {
        vi.clearAllMocks();
        fakeBackend([failAt]);
        const built = buildInboundPayload({ mode: "firewall_only", firewallRows: rows });
        const res = await submitInbound({ vmid: 101, publish: built.publish, raw: built.raw });
        const total = built.publish.length + (built.raw.length ? 1 : 0);
        if (failAt > total) {
          expect(res).toEqual({ ok: true, result: { kind: "publish", vmid: 101, count: built.publish.length + built.raw.length } });
          return;
        }
        const done = Math.min(failAt - 1, built.publish.length);
        expect(res.ok).toBe(false);
        expect(res.partialDone).toBe(done);
        expect(res.published).toEqual(built.publish.slice(0, done).map((p) => `${p.port}/${p.protocol}`));
      }),
    );
  });
});
