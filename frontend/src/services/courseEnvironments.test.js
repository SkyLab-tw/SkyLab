import { beforeEach, describe, expect, test, vi } from "vitest";
import {
  courseNodeHasUsableSource,
  CourseEnvironmentsService,
  environmentPayload,
  normalizeCourseEnvironment,
} from "./courseEnvironments";

const jsonRes = (body) => ({
  ok: true,
  status: 200,
  json: async () => body,
});

beforeEach(() => {
  vi.stubGlobal("localStorage", {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
  });
});

describe("CourseEnvironmentsService", () => {
  test("unfinished drafts round-trip without changing input or server identity", async () => {
    const draft = { name: "", nodes: [{ id: "web", name: "", role: "", cpu: "", memory: "", disk: "", type: "lxc" }], edges: [] };
    const fetchMock = vi.fn().mockResolvedValue(jsonRes({
      id: "env-1", version_id: "v1", status: "draft",
      draft_data: { editor: { ...draft, id: "untrusted", status: "published" } },
    }));
    vi.stubGlobal("fetch", fetchMock);
    const saved = await CourseEnvironmentsService.saveDraft(null, draft);
    expect(fetchMock.mock.calls[0][0]).toContain("/course-environments/drafts");
    expect(JSON.parse(fetchMock.mock.calls[0][1].body).editor).toEqual(draft);
    expect(saved.nodes).toEqual(draft.nodes);
    expect(saved.id).toBe("env-1");
    expect(saved.status).toBe("draft");
  });

  test("existing drafts update their own endpoint and preserve creation retry identity", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonRes({ id: "env-1", version_id: "v1", status: "draft" }));
    vi.stubGlobal("fetch", fetchMock);
    await CourseEnvironmentsService.saveDraft("env-1", { name: "", nodes: [], draftRequestId: "request-1" });
    expect(fetchMock.mock.calls[0][0]).toContain("/course-environments/env-1/draft");
    expect(JSON.parse(fetchMock.mock.calls[0][1].body).draft_id).toBe("request-1");
  });

  test("上傳附件用放寬的逾時：15 秒過了還不中斷，120 秒才逾時", async () => {
    const fetchMock = vi.fn((_url, init) => new Promise((_resolve, reject) => {
      init.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    }));
    vi.stubGlobal("fetch", fetchMock);
    vi.useFakeTimers();
    try {
      let settled = false;
      const pending = CourseEnvironmentsService.uploadFile("env-1", new Blob(["guide"]));
      pending.then(() => { settled = true; }, () => { settled = true; });
      const assertion = expect(pending).rejects.toMatchObject({ status: 408, timeout: true });

      // 一般請求的 15 秒逾時已過，上傳仍應在進行中、連線未被中止
      await vi.advanceTimersByTimeAsync(15_000);
      expect(settled).toBe(false);
      expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(false);

      // 到 119 秒仍未結束
      await vi.advanceTimersByTimeAsync(104_000);
      expect(settled).toBe(false);
      expect(fetchMock.mock.calls[0][1].signal.aborted).toBe(false);

      // 到 120 秒才逾時
      await vi.advanceTimersByTimeAsync(1_000);
      await assertion;
      expect(settled).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  test("附件下載走 api.js 的 Blob 請求（帶 token），不是裸網址", async () => {
    const blob = new Blob(["hello"]);
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, blob: async () => blob });
    vi.stubGlobal("fetch", fetchMock);

    const result = await CourseEnvironmentsService.downloadFile("env-1", "file-9");

    expect(fetchMock.mock.calls[0][0]).toContain("/api/v1/course-environments/env-1/files/file-9");
    expect(fetchMock.mock.calls[0][1].method).toBe("GET");
    expect(result).toBe(blob);
  });

  test("published list uses the classroom selection endpoint", async () => {
    const fetchMock = vi.fn().mockResolvedValue(jsonRes([]));
    vi.stubGlobal("fetch", fetchMock);

    await CourseEnvironmentsService.listPublished();

    expect(fetchMock.mock.calls[0][0]).toContain(
      "/api/v1/course-environments/published",
    );
  });

  test("payload stores memory in MB and pins the PVE template", () => {
    const payload = environmentPayload({
      name: "Web Lab",
      description: "",
      usageScope: "both",
      nodes: [{
        id: "web",
        sourceTemplateId: "tpl-id",
        name: "Web",
        role: "server",
        type: "VM",
        cpu: 2,
        memory: 4,
        disk: 30,
        network: "lab-net",
      }],
    });

    expect(payload.usage_scope).toBe("both");
    expect(payload.nodes[0]).toEqual({
      node_key: "web",
      source_type: "template",
      source_template_id: "tpl-id",
      custom_image_ref: null,
      custom_username: null,
      custom_unprivileged: true,
      name: "Web",
      role: "server",
      resource_type: "qemu",
      cpu: 2,
      memory_mb: 4096,
      disk_gb: 30,
      network: "lab-net",
      position_x: 80,
      position_y: 120,
    });
  });

  test("payload supports a custom LXC node and firewall-style edge", () => {
    const payload = environmentPayload({
      name: "Network Lab",
      nodes: [
        { id: "fw", sourceType: "custom", customImageRef: "local:vztmpl/debian.tar.zst", customUnprivileged: true, name: "Firewall", role: "gateway", type: "lxc", cpu: 2, memory: 2, disk: 8, network: "lab-net" },
        { id: "web", sourceType: "custom", customImageRef: "9000", customUsername: "student", name: "Web", role: "server", type: "qemu", cpu: 2, memory: 4, disk: 20, network: "lab-net" },
      ],
      edges: [{ source: "fw", target: "web", direction: "one_way", protocol: "tcp", port: "443" }],
    });

    expect(payload.nodes[0].source_template_id).toBeNull();
    expect(payload.nodes[0].custom_image_ref).toContain("debian");
    expect(payload.edges[0]).toEqual({
      source_node_key: "fw",
      target_node_key: "web",
      direction: "one_way",
      protocol: "tcp",
      port: 443,
    });
  });

  test("an environment offered as practice is open to every student", () => {
    const payload = environmentPayload({
      name: "Firewall Lab",
      usageScope: "quick_practice",
      nodes: [{ id: "fw", sourceTemplateId: "tpl-id", name: "FW", role: "gateway", type: "lxc", cpu: 1, memory: 1, disk: 8 }],
    });

    // 套用方式是唯一的閘門，所以不再有班級白名單或同時上限要送。
    expect(payload.usage_scope).toBe("quick_practice");
    expect(payload).not.toHaveProperty("audience");
    expect(payload).not.toHaveProperty("audience_class_ids");
    expect(payload.max_concurrent_sessions).toBeNull();
  });

  test("payload carries the peer policy and never sends the removed firewall_only mode", () => {
    const payload = environmentPayload({
      name: "SSH Lab",
      peerPolicy: "segment",
      nodes: [{ id: "ssh", sourceType: "custom", customImageRef: "9000", name: "SSH", role: "server", type: "qemu", cpu: 1, memory: 1, disk: 10 }],
      edges: [],
      publications: [
        { nodeKey: "ssh", mode: "firewall_only", port: 22, protocol: "tcp" },
        { nodeKey: "ssh", mode: "domain", port: 80, protocol: "tcp", hostnamePrefix: "web", zoneId: "zone-1" },
      ],
    });

    expect(payload.peer_policy).toBe("segment");
    expect(payload.publications[0]).toEqual({ node_key: "ssh", mode: "port_forward", port: 22, protocol: "tcp", hostname_prefix: null, zone_id: null, enable_https: true });
    expect(payload.publications[1].mode).toBe("domain");
    expect(environmentPayload({ name: "x", nodes: [], edges: [] }).peer_policy).toBe("explicit");
  });

  test("a version without a policy normalizes to explicit isolation", () => {
    expect(normalizeCourseEnvironment({ id: "e", version_id: "v" }).peerPolicy).toBe("explicit");
    expect(normalizeCourseEnvironment({ id: "e", version_id: "v", peer_policy: "segment" }).peerPolicy).toBe("segment");
  });

  test("classroom selection accepts both machine templates and custom images", () => {
    expect(courseNodeHasUsableSource({
      sourceType: "template",
      sourceTemplateId: "tpl-id",
    })).toBe(true);
    expect(courseNodeHasUsableSource({
      sourceType: "custom",
      customImageRef: "local:vztmpl/debian.tar.zst",
    })).toBe(true);
    expect(courseNodeHasUsableSource({
      sourceType: "custom",
      sourceTemplateId: null,
      customImageRef: "",
    })).toBe(false);
  });
});
