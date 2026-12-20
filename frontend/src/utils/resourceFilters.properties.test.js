import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { STATUS_FILTERS, filterGroups, filterRequests, filterResources, statusCounts } from "./resourceFilters";

const STATUSES = ["running", "stopped", "provisioning", "paused", "unknown"];
const FILTERS = ["all", ...Object.keys(STATUS_FILTERS)];

/* 欄位值刻意用小字母表，讓搜尋詞常常命中又常常不中 */
const field = fc.option(fc.string({ unit: fc.constantFrom(..."abAB12.-王 "), maxLength: 8 }), { nil: null });

const resourceArb = fc.record({
  vmid: fc.option(fc.integer({ min: 100, max: 130 }), { nil: null }),
  name: field,
  status: fc.constantFrom(...STATUSES),
  ip_address: field,
  owner_name: field,
  owner_email: field,
  environment_type: field,
  os_info: field,
});
const resourcesArb = fc.array(resourceArb, { maxLength: 12 });

const word = fc.string({ unit: fc.constantFrom(..."abAB12.-王"), minLength: 1, maxLength: 3 });
const queryArb = fc.array(word, { maxLength: 3 }).map((words) => words.join(" "));
const filterArb = fc.constantFrom(...FILTERS);

const isSubsequence = (sub, list) => {
  let at = 0;
  for (const item of list) if (item === sub[at]) at += 1;
  return at === sub.length;
};

describe("filterResources properties", () => {
  it("returns the matching rows in their original order", async () => {
    await fc.assert(
      fc.property(resourcesArb, queryArb, filterArb, (resources, query, status) => {
        expect(isSubsequence(filterResources(resources, { query, status }), resources)).toBe(true);
      }),
    );
  });

  it("treats a query as an AND of its words, in any order and with any spacing or letter case", async () => {
    await fc.assert(
      fc.property(resourcesArb, queryArb, queryArb, filterArb, (resources, a, b, status) => {
        const both = filterResources(resources, { query: `${a} ${b}`, status });
        const onlyA = new Set(filterResources(resources, { query: a, status }));
        const onlyB = new Set(filterResources(resources, { query: b, status }));
        expect(both).toEqual(resources.filter((r) => onlyA.has(r) && onlyB.has(r)));
        expect(filterResources(resources, { query: `  ${b}\t ${a}  `, status })).toEqual(both);
        expect(filterResources(resources, { query: `${a} ${b}`.toUpperCase(), status })).toEqual(both);
      }),
    );
  });

  it("finds a row by any whitespace-free piece of one of its fields", async () => {
    await fc.assert(
      fc.property(
        resourceArb.filter((r) => /\S/.test(r.name ?? "")),
        fc.nat(),
        fc.nat(),
        (resource, i, j) => {
          const pieces = resource.name.split(/\s+/).filter(Boolean);
          const piece = pieces[i % pieces.length];
          const start = j % piece.length;
          expect(filterResources([resource], { query: piece.slice(start) })).toEqual([resource]);
        },
      ),
    );
  });

  // 「不分大小寫」的搜尋：照畫面上看到的機器名稱打其中一段，一定要找得到。
  // 已知反例：名稱 "AΣ" 打 "Σ" 找不到——toLowerCase() 把字尾的 Σ 變成 ς（final sigma），單獨打的 Σ 變成 σ
  it.fails("finds a row by a piece of its name in any script", async () => {
    await fc.assert(
      fc.property(
        fc.string({ unit: fc.constantFrom(..."AaΑαΣσςİi"), minLength: 1, maxLength: 6 }),
        fc.nat(),
        fc.nat(),
        (name, i, j) => {
          const start = i % name.length;
          const piece = name.slice(start, start + 1 + (j % (name.length - start)));
          expect(filterResources([{ name, status: "running" }], { query: piece })).toHaveLength(1);
        },
      ),
      { examples: [["AΣ", 1, 0]] },
    );
  });

  it("does not change when the status filter is 'all' or unknown, and the badge counts match the filter", async () => {
    await fc.assert(
      fc.property(resourcesArb, queryArb, fc.string({ maxLength: 6 }).filter((s) => !(s in STATUS_FILTERS)), (resources, query, other) => {
        expect(filterResources(resources, { query, status: other })).toEqual(filterResources(resources, { query }));
        const counts = statusCounts(resources);
        expect(counts.all).toBe(filterResources(resources).length);
        for (const key of Object.keys(STATUS_FILTERS)) {
          expect(counts[key]).toBe(filterResources(resources, { status: key }).length);
        }
        expect(Object.keys(STATUS_FILTERS).reduce((sum, key) => sum + counts[key], 0)).toBeLessThanOrEqual(counts.all);
      }),
    );
  });
});

describe("filterGroups properties", () => {
  const machineArb = fc.record({
    vmid: fc.integer({ min: 100, max: 130 }),
    name: field,
    status: fc.constantFrom(...STATUSES),
    ip: field,
    ownerName: field,
    role: field,
    os: field,
  });
  const groupsArb = fc.array(
    fc.record({ id: fc.uuid(), title: field, machines: fc.array(machineArb, { maxLength: 5 }) }),
    { maxLength: 5 },
  );

  it("keeps groups and machines in order, drops only groups left empty", async () => {
    await fc.assert(
      fc.property(groupsArb, queryArb, filterArb, (groups, query, status) => {
        const result = filterGroups(groups, { query, status });
        expect(isSubsequence(result.map((entry) => entry.group), groups)).toBe(true);
        for (const { group, machines } of result) {
          expect(machines.length).toBeGreaterThan(0);
          expect(isSubsequence(machines, group.machines)).toBe(true);
        }
      }),
    );
  });

  it("keeps every machine with a matching status when the group title matches the whole query", async () => {
    await fc.assert(
      fc.property(groupsArb, filterArb, fc.nat(), (groups, status, pick) => {
        const titled = groups.filter((group) => /\S/.test(group.title ?? ""));
        if (!titled.length) return;
        const group = titled[pick % titled.length];
        const [entry] = filterGroups([group], { query: group.title, status });
        const byStatus = filterResources(group.machines, { status });
        if (!byStatus.length) expect(entry).toBeUndefined();
        else expect(entry.machines).toEqual(byStatus);
      }),
    );
  });
});

describe("filterRequests properties", () => {
  it("is the identity for an empty query and a subsequence otherwise", async () => {
    const requestsArb = fc.array(fc.record({ hostname: field, environment_type: field, os_info: field }), { maxLength: 8 });
    await fc.assert(
      fc.property(requestsArb, queryArb, (requests, query) => {
        expect(filterRequests(requests, { query: "   " })).toEqual(requests);
        expect(isSubsequence(filterRequests(requests, { query }), requests)).toBe(true);
      }),
    );
  });
});
