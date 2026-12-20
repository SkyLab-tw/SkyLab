import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { buildEnvironmentGroups, groupedResourceKeys } from "./environmentGroups";

const STATUSES = ["running", "stopped", "provisioning", "paused", undefined];
const NODES = ["pve1", "pve2", "pve3", undefined, null];

/* 一份機器清單：vmid 不重複；申請單 id 可能沒有（班級批次佈建、直接建立、範本克隆） */
const resourcesArb = fc
  .uniqueArray(fc.integer({ min: 100, max: 999 }), { maxLength: 14 })
  .chain((vmids) => fc.tuple(...vmids.map((vmid) => fc.record({
    vmid: fc.constant(vmid),
    request_id: fc.oneof(fc.constant(null), fc.constant(undefined), fc.constant(`req-${vmid}`)),
    teaching_class_id: fc.oneof(fc.constant(null), fc.constantFrom("class-a", "class-b", "class-c")),
    teaching_class_name: fc.option(fc.constantFrom("網頁課", "資料庫"), { nil: undefined }),
    name: fc.constant(`host-${vmid}`),
    os_info: fc.option(fc.constantFrom("n8n", "MySQL", ""), { nil: undefined }),
    status: fc.constantFrom(...STATUSES),
    node: fc.constantFrom(...NODES),
  }))));

/* 快速練習的 session：機器的 requestId 可能還沒有，也可能指到清單裡的某台 */
function sessionsArb(resources) {
  const requestIds = resources.map((resource) => resource.request_id).filter(Boolean);
  const requestId = requestIds.length
    ? fc.oneof(fc.constant(null), fc.constant(undefined), fc.constantFrom(...requestIds), fc.constant("req-orphan"))
    : fc.oneof(fc.constant(null), fc.constant(undefined), fc.constant("req-orphan"));
  return fc.array(
    fc.record({
      id: fc.uuid(),
      title: fc.string({ maxLength: 8 }),
      status: fc.constantFrom("running", "creating", "ready"),
      expiresAt: fc.option(fc.constant("2026-08-27T15:00:00Z"), { nil: null }),
      publication_pending: fc.oneof(fc.boolean(), fc.constant(undefined), fc.constant(null), fc.constant(1)),
      machines: fc.array(fc.record({ id: fc.uuid(), requestId, name: fc.string({ maxLength: 6 }) }), { maxLength: 4 }),
    }),
    { maxLength: 3 },
  );
}

const inputsArb = resourcesArb.chain((resources) => sessionsArb(resources).map((sessions) => ({ resources, sessions })));

describe("buildEnvironmentGroups properties", () => {
  it("is total with its defaults and keeps one quick-practice group per session, in order", async () => {
    expect(buildEnvironmentGroups()).toEqual([]);
    await fc.assert(
      fc.property(inputsArb, ({ resources, sessions }) => {
        const groups = buildEnvironmentGroups(resources, sessions);
        const quick = groups.filter((group) => group.kind === "quick_practice");
        expect(quick.map((group) => group.id)).toEqual(sessions.map((session) => session.id));
        quick.forEach((group, index) => {
          expect(group.machines).toHaveLength(sessions[index].machines.length);
        });
      }),
    );
  });

  // Regression: be5ffa30 班級機沒有 request_id，String(null) 讓所有沒有申請單的個人機器都被當成已分組而從列表消失
  it("never counts a personal machine without a request as grouped", async () => {
    await fc.assert(
      fc.property(inputsArb, ({ resources, sessions }) => {
        const keys = groupedResourceKeys(buildEnvironmentGroups(resources, sessions));
        expect(keys.requestIds.has("null")).toBe(false);
        expect(keys.requestIds.has("undefined")).toBe(false);
        for (const resource of resources) {
          if (resource.request_id == null && !resource.teaching_class_id) {
            expect(keys.vmids.has(resource.vmid)).toBe(false);
          }
        }
      }),
    );
  });

  // Regression: be5ffa30 快速練習的機器還沒有申請單時，班級機也被排除在班級群組之外
  it("puts every class machine into exactly one group unless a quick-practice session claims its request", async () => {
    await fc.assert(
      fc.property(inputsArb, ({ resources, sessions }) => {
        const groups = buildEnvironmentGroups(resources, sessions);
        const claimed = new Set(sessions.flatMap((session) => session.machines
          .filter((machine) => machine.requestId != null)
          .map((machine) => String(machine.requestId))));
        const courseVmids = groups
          .filter((group) => group.kind === "course")
          .flatMap((group) => group.machines.map((machine) => machine.vmid));
        expect(new Set(courseVmids).size).toBe(courseVmids.length);
        for (const resource of resources) {
          if (!resource.teaching_class_id) continue;
          const isClaimed = resource.request_id != null && claimed.has(String(resource.request_id));
          expect(courseVmids.includes(resource.vmid)).toBe(!isClaimed);
        }
      }),
    );
  });

  it("forms one course group per class and only puts that class's machines in it", async () => {
    await fc.assert(
      fc.property(resourcesArb, (resources) => {
        const groups = buildEnvironmentGroups(resources, []);
        const classIds = new Set(resources.map((resource) => resource.teaching_class_id).filter(Boolean));
        expect(groups.map((group) => group.id).sort()).toEqual([...classIds].map((id) => `course-${id}`).sort());
        for (const group of groups) {
          for (const machine of group.machines) {
            expect(`course-${machine.resource.teaching_class_id}`).toBe(group.id);
          }
          expect(group.status).toBe(group.machines.every((machine) => machine.status === "running") ? "running" : "active");
        }
      }),
    );
  });

  it("names the single node when every machine runs on the same one", async () => {
    await fc.assert(
      fc.property(resourcesArb, fc.constantFrom("pve1", "pve9"), (resources, node) => {
        const sameNode = resources.map((resource) => ({ ...resource, node }));
        for (const group of buildEnvironmentGroups(sameNode, [])) {
          expect(group.nodeLabel).toBe(node);
        }
      }),
    );
  });

  // Regression: 7bf2b3e0 只差對外網址的快速練習要標成「對外網址設定中」；旗標一律是布林值，沒帶時是 false
  it("always reports publicationPending as a boolean that follows the session flag", async () => {
    await fc.assert(
      fc.property(inputsArb, ({ resources, sessions }) => {
        const quick = buildEnvironmentGroups(resources, sessions).filter((group) => group.kind === "quick_practice");
        quick.forEach((group, index) => {
          expect(typeof group.publicationPending).toBe("boolean");
          expect(group.publicationPending).toBe(!!sessions[index].publication_pending);
        });
      }),
    );
  });
});
