/**
 * connectionPayload 的性質測試（fast-check）：連線對話框的 payload 組裝與驗證規則。
 * 範例測試在 connectionPayload.test.js。
 */

import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import {
  HOSTNAME_PREFIX_MAX_LENGTH,
  SAMPLE_HOSTNAME_SUFFIX,
  buildInboundPayload,
  buildPeerPortsPayload,
  buildRulePayload,
  isPortless,
  previewTemplateHostname,
  removePublishedRows,
  validPort,
} from "./connectionPayload";

/* ── 產生器 ── */

const validPortText = fc.oneof(
  fc.integer({ min: 1, max: 65535 }).map(String),
  /* 使用者打得出來、Number() 也讀得懂的寫法 */
  fc.integer({ min: 1, max: 65535 }).map((n) => ` ${n} `),
  fc.integer({ min: 1, max: 9999 }).map((n) => `0${n}`),
);
const anyPortText = fc.oneof(
  validPortText,
  fc.constantFrom("", "0", "65536", "70000", "abc", "22.5", "-1", "1e3", " "),
  fc.string({ maxLength: 6 }),
);

const protocolArb = fc.constantFrom("tcp", "udp", "icmp", "icmpv6");

const fwRowArb = (portText) => fc.record({ port: portText, protocol: protocolArb });

/* 一份一定送得出去的「僅開放防火牆」表單：每列不是空白就是合法 port，至少有一列有填 */
const validFwRowsArb = fc.tuple(
  fc.array(fwRowArb(fc.oneof(validPortText, fc.constant(""))), { maxLength: 8 }),
  fwRowArb(validPortText),
  fc.nat(),
).map(([rows, filled, at]) => {
  const list = [...rows];
  list.splice(at % (list.length + 1), 0, filled);
  return list;
});

/* 一份一定送得出去的「對外 port 轉發」表單：每列兩格都合法、或兩格都空白，至少一列有填 */
const fwdRowArb = fc.record({ externalPort: validPortText, internalPort: validPortText, protocol: fc.constantFrom("tcp", "udp") });
const validFwdRowsArb = fc.tuple(
  fc.array(fc.oneof(fwdRowArb, fc.constant({ externalPort: "", internalPort: "", protocol: "tcp" })), { maxLength: 8 }),
  fwdRowArb,
  fc.nat(),
).map(([rows, filled, at]) => {
  const list = [...rows];
  list.splice(at % (list.length + 1), 0, filled);
  return list;
});

const keyOf = (payload) => `${payload.port}/${payload.protocol}`;

describe("removePublishedRows", () => {
  // Regression: 3c4c25ac 多筆發布途中失敗後已成功的列還留在表單，重送先撞上「此 port 已發布」而永遠到不了修好的那一列
  it("firewall_only: after the first k publishes succeed, the form rebuilds to exactly the remaining publishes", async () => {
    await fc.assert(
      fc.property(validFwRowsArb, fc.nat(), (rows, kSeed) => {
        const first = buildInboundPayload({ mode: "firewall_only", firewallRows: rows });
        expect(first.error).toBeUndefined();
        const k = kSeed % (first.publish.length + 1);
        const left = removePublishedRows(rows, first.publish.slice(0, k).map(keyOf), "port");
        const retry = buildInboundPayload({ mode: "firewall_only", firewallRows: left });
        if (first.publish.length - k + first.raw.length === 0) {
          expect(retry.error.key).toBe("ConnectionDialog.portsRequired");
          return;
        }
        expect(retry.publish).toEqual(first.publish.slice(k));
        /* 無 port 協定要等全部發布完才送，所以一列都不能少 */
        expect(retry.raw).toEqual(first.raw);
      }),
    );
  });

  // Regression: 3c4c25ac 同上，對外 port 轉發的列以內部 port 對應
  it("port_forward: after the first k publishes succeed, the form rebuilds to exactly the remaining publishes", async () => {
    await fc.assert(
      fc.property(validFwdRowsArb, fc.nat(), (rows, kSeed) => {
        const first = buildInboundPayload({ mode: "port_forward", forwardRows: rows });
        expect(first.error).toBeUndefined();
        const k = kSeed % (first.publish.length + 1);
        const left = removePublishedRows(rows, first.publish.slice(0, k).map(keyOf), "internalPort");
        const retry = buildInboundPayload({ mode: "port_forward", forwardRows: left });
        if (k === first.publish.length) {
          expect(retry.error.key).toBe("ConnectionDialog.portsRequired");
          return;
        }
        expect(retry.publish).toEqual(first.publish.slice(k));
      }),
    );
  });

  it("removes at most one row per published key and never touches portless or blank rows", async () => {
    await fc.assert(
      fc.property(
        fc.array(fwRowArb(anyPortText), { maxLength: 10 }),
        fc.array(fc.tuple(fc.integer({ min: 0, max: 70000 }), protocolArb).map(([p, proto]) => `${p}/${proto}`), { maxLength: 6 }),
        (rows, published) => {
          const left = removePublishedRows(rows, published, "port");
          expect(rows.length - left.length).toBeLessThanOrEqual(published.length);
          /* 剩下的列保持原本的順序（是原清單的子序列） */
          let cursor = 0;
          for (const row of left) {
            cursor = rows.indexOf(row, cursor) + 1;
            expect(cursor).toBeGreaterThan(0);
          }
          for (const row of rows) {
            if (isPortless(row.protocol) || !row.port) expect(left).toContain(row);
          }
        },
      ),
    );
  });
});

describe("buildInboundPayload / buildPeerPortsPayload", () => {
  const filledRows = (rows) => rows.filter((r) => r.port || isPortless(r.protocol));

  it("firewall_only: accepts exactly when some row is filled and every filled port is 1..65535", async () => {
    await fc.assert(
      fc.property(fc.array(fwRowArb(anyPortText), { maxLength: 8 }), (rows) => {
        const res = buildInboundPayload({ mode: "firewall_only", firewallRows: rows });
        const filled = filledRows(rows);
        const allValid = filled.every((r) => isPortless(r.protocol) || validPort(Number(r.port)));
        if (filled.length === 0) {
          expect(res).toEqual({ invalid: true, error: { key: "ConnectionDialog.portsRequired" } });
        } else if (!allValid) {
          expect(res).toEqual({ invalid: true, error: { key: "ConnectionDialog.portRangeError" } });
        } else {
          /* 每一列有填的都送出去：有 port 的走發布，無 port 協定走一般規則，順序照表單 */
          expect(res.publish).toEqual(filled.filter((r) => !isPortless(r.protocol))
            .map((r) => ({ port: Number(r.port), protocol: r.protocol, mode: "firewall_only" })));
          expect(res.raw).toEqual(filled.filter((r) => isPortless(r.protocol)).map((r) => ({ port: 0, protocol: r.protocol })));
        }
      }),
    );
  });

  /* 機器對機器與「僅開放防火牆」用的是同一種列，驗證與組出來的 port 要一致 */
  it("peer ports agree with the firewall_only split on the same rows", async () => {
    await fc.assert(
      fc.property(fc.array(fwRowArb(anyPortText), { maxLength: 8 }), (rows) => {
        const peer = buildPeerPortsPayload(rows);
        const inbound = buildInboundPayload({ mode: "firewall_only", firewallRows: rows });
        if (inbound.error) {
          expect(peer).toEqual({ invalid: true, error: inbound.error });
          return;
        }
        expect(peer.ports.filter((p) => !isPortless(p.protocol)))
          .toEqual(inbound.publish.map(({ port, protocol }) => ({ port, protocol })));
        expect(peer.ports.filter((p) => isPortless(p.protocol))).toEqual(inbound.raw);
      }),
    );
  });

  it("port_forward: any half-filled or out-of-range row blocks the whole form", async () => {
    await fc.assert(
      fc.property(
        fc.array(fc.record({ externalPort: anyPortText, internalPort: anyPortText, protocol: fc.constantFrom("tcp", "udp") }), { maxLength: 6 }),
        (rows) => {
          const res = buildInboundPayload({ mode: "port_forward", forwardRows: rows });
          const filled = rows.filter((r) => r.externalPort || r.internalPort);
          const ok = filled.length > 0 && filled.every((r) => validPort(Number(r.externalPort)) && validPort(Number(r.internalPort)));
          expect(res.error === undefined).toBe(ok);
          if (ok) {
            expect(res.publish).toEqual(filled.map((r) => ({
              port: Number(r.internalPort), protocol: r.protocol, mode: "port_forward", external_port: Number(r.externalPort),
            })));
          }
        },
      ),
    );
  });

  it("domain: never lets indexing through in template mode, and only ever publishes one tcp entry", async () => {
    await fc.assert(
      fc.property(
        fc.record({
          domainPort: anyPortText,
          fullDomain: fc.constantFrom("", "lab.example.edu"),
          enableHttps: fc.boolean(),
          allowIndexing: fc.anything(),
          domainTaken: fc.boolean(),
          templateMode: fc.boolean(),
          hostnamePrefix: fc.constantFrom("", "app", " My-App ", "-bad"),
          zoneId: fc.constantFrom("", "zone-1"),
        }),
        (input) => {
          const res = buildInboundPayload({ mode: "domain", ...input });
          if (res.error) return;
          expect(res.publish).toHaveLength(1);
          expect(res.raw).toEqual([]);
          expect(res.publish[0].protocol).toBe("tcp");
          expect(validPort(res.publish[0].port)).toBe(true);
          if (input.templateMode) expect(res.publish[0]).not.toHaveProperty("allow_indexing");
          else expect(res.publish[0].allow_indexing).toBe(Boolean(input.allowIndexing));
          if (!input.templateMode) expect(input.domainTaken).toBe(false);
        },
      ),
    );
  });
});

describe("template hostname prefix", () => {
  const hostChars = fc.constantFrom(..."abcxyz0189-", "A", "Z", ".", "_", " ", "{", "}", "é");
  const prefixArb = fc.oneof(
    fc.string({ unit: hostChars, maxLength: 45 }),
    fc.string({ unit: fc.constantFrom(..."abz09-"), minLength: 38, maxLength: 42 }),
    fc.string({ unit: "binary", maxLength: 8 }),
  ).chain((core) => fc.tuple(fc.constant(core), fc.constantFrom("", " ", "\t", "  ")))
    .map(([core, pad]) => `${pad}${core}${pad}`);

  /* 一段主機名（RFC 1123 的 LDH label），頭尾不是連字號 */
  const isLabel = (s, max) => s.length >= 1 && s.length <= max && /^[a-z0-9-]+$/.test(s) && !s.startsWith("-") && !s.endsWith("-");

  it("accepts a prefix exactly when its trimmed lower-case form is a hostname label of at most 40 characters", async () => {
    await fc.assert(
      fc.property(prefixArb, (prefix) => {
        const res = buildInboundPayload({
          mode: "domain", domainPort: "443", enableHttps: true, templateMode: true, hostnamePrefix: prefix, zoneId: "zone-1",
        });
        const clean = prefix.trim().toLowerCase();
        if (!clean) {
          expect(res.error.key).toBe("ConnectionDialog.domainRequired");
          return;
        }
        expect(res.error === undefined).toBe(isLabel(clean, HOSTNAME_PREFIX_MAX_LENGTH));
        if (!res.error) expect(res.publish[0].hostname_prefix).toBe(clean);
      }),
      { numRuns: 300 },
    );
  });

  /* 開課時前綴後面接「-」加 16 碼亂碼，接起來仍要是一段合法的網址（最長 63 字） */
  it("any accepted prefix plus the random suffix is still a valid DNS label", async () => {
    await fc.assert(
      fc.property(prefixArb, fc.constantFrom("lab.example.edu", "", undefined), (prefix, zone) => {
        const res = buildInboundPayload({
          mode: "domain", domainPort: "443", enableHttps: true, templateMode: true, hostnamePrefix: prefix, zoneId: "zone-1",
        });
        if (res.error) return;
        const host = previewTemplateHostname(prefix, zone);
        const label = `${res.publish[0].hostname_prefix}-${SAMPLE_HOSTNAME_SUFFIX}`;
        expect(isLabel(label, 63)).toBe(true);
        expect(host).toBe(zone ? `${label}.${zone}` : label);
      }),
      { numRuns: 300 },
    );
  });

  it("previewTemplateHostname never throws and always ends with the sample suffix (before the zone)", async () => {
    await fc.assert(
      fc.property(fc.anything(), fc.option(fc.constantFrom("lab.example.edu", "x.y"), { nil: undefined }), (prefix, zone) => {
        let host;
        try {
          host = previewTemplateHostname(prefix, zone);
        } catch (err) {
          /* String() 本身會拋的值（沒有 toString 的物件）不算 */
          expect(() => String(prefix)).toThrow();
          return;
        }
        const head = zone ? host.slice(0, -(zone.length + 1)) : host;
        expect(head.endsWith(SAMPLE_HOSTNAME_SUFFIX)).toBe(true);
        if (zone) expect(host.endsWith(`.${zone}`)).toBe(true);
      }),
    );
  });
});

describe("buildRulePayload", () => {
  const dportArb = fc.oneof(
    fc.integer({ min: 0, max: 70000 }).map(String),
    fc.tuple(fc.integer({ min: 0, max: 70000 }), fc.integer({ min: 0, max: 70000 })).map(([a, b]) => `${a}:${b}`),
    fc.constantFrom("", "  ", "22-80", "80,443", "ssh", "1:2:3", ":80", "80:", "000022", "123456"),
    fc.string({ maxLength: 8 }),
  ).chain((core) => fc.constantFrom(core, ` ${core} `));

  const ruleArb = fc.record({
    type: fc.constantFrom("in", "out"),
    action: fc.constantFrom("ACCEPT", "DROP", "REJECT"),
    proto: fc.constantFrom("", "tcp", "udp", "icmp", "icmpv6", undefined),
    dport: fc.option(dportArb, { nil: undefined }),
    source: fc.option(fc.constantFrom("", "  ", "10.0.0.0/24", " 192.168.1.5 "), { nil: undefined }),
    comment: fc.option(fc.constantFrom("", "   ", " note ", "說明"), { nil: undefined }),
  });

  it("accepts a destination port exactly when it is N or N:M with every part in 1..65535", async () => {
    await fc.assert(
      fc.property(ruleArb, (rule) => {
        const res = buildRulePayload(rule);
        const dport = (rule.dport ?? "").trim();
        const portDisabled = !rule.proto || isPortless(rule.proto);
        const parts = dport.split(":");
        const wellFormed = /^\d{1,5}(:\d{1,5})?$/.test(dport) && parts.every((p) => Number(p) >= 1 && Number(p) <= 65535);
        if (!dport || portDisabled) {
          /* 沒有協定或 icmp 類時 port 一律忽略，不是錯誤 */
          expect(res.error).toBeUndefined();
          expect(res.body).not.toHaveProperty("dport");
        } else if (wellFormed) {
          expect(res.body.dport).toBe(dport);
        } else {
          expect(res).toEqual({ error: { key: "ConnectionDialog.portRangeFormatError" } });
        }
      }),
      { numRuns: 300 },
    );
  });

  it("never writes empty or untrimmed strings and puts the address on the side the direction implies", async () => {
    await fc.assert(
      fc.property(ruleArb, (rule) => {
        const { body } = buildRulePayload(rule);
        if (!body) return;
        for (const value of Object.values(body)) {
          if (typeof value === "string") {
            expect(value).not.toBe("");
            expect(value).toBe(value.trim());
          }
        }
        expect(body.enable).toBe(1);
        expect(body.type).toBe(rule.type);
        const addr = (rule.source ?? "").trim();
        expect(body.source).toBe(addr && rule.type === "in" ? addr : undefined);
        expect(body.dest).toBe(addr && rule.type !== "in" ? addr : undefined);
      }),
    );
  });
});
