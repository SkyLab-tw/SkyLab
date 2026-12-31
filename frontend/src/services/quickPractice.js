import { apiGet, apiPost } from "./api";

/** 啟動會先取全平台共用的容量分配鎖再預檢、預留 IP 與逐台建申請單，
 * 排隊的人要一個一個等，15 秒預設逾時會在後端還沒做完時先中止等待 */
export const QUICK_PRACTICE_LAUNCH_TIMEOUT_MS = 120_000;

function normalizeNode(node) {
  return {
    ...node,
    id: node.node_key ?? String(node.id),
    type: node.resource_type,
    memory: Math.max(1, Math.round(Number(node.memory_mb ?? 1024) / 1024)),
    disk: Number(node.disk_gb ?? 0),
  };
}

function normalizeTemplate(item) {
  return {
    ...item,
    id: String(item.id),
    versionId: String(item.version_id),
    usageScope: item.usage_scope,
    nodes: (item.nodes ?? []).map(normalizeNode),
  };
}

function normalizeSession(item) {
  return {
    ...item,
    id: String(item.id),
    kindLabel: item.kind_label,
    environmentId: String(item.environment_id),
    environmentVersionId: String(item.environment_version_id),
    expiresAt: item.expires_at,
    createdAt: item.created_at,
    machines: (item.machines ?? []).map((machine) => ({
      ...machine,
      id: String(machine.id),
      requestId: String(machine.request_id),
      type: machine.resource_type,
      ip: machine.ip_address,
      publicUrl: machine.public_url ?? null,
      forwardEndpoints: machine.forward_endpoints ?? [],
    })),
  };
}

export const QuickPracticeService = {
  async listTemplates(options) {
    return (await apiGet("/api/v1/quick-practice/templates", options)).map(normalizeTemplate);
  },
  async getTemplate(environmentId) {
    return normalizeTemplate(await apiGet(`/api/v1/quick-practice/templates/${environmentId}`));
  },
  async launch(environmentId) {
    return normalizeSession(
      await apiPost(`/api/v1/quick-practice/templates/${environmentId}/launch`, {}, {
        timeoutMs: QUICK_PRACTICE_LAUNCH_TIMEOUT_MS,
      }),
    );
  },
  async endSession(sessionId) {
    return normalizeSession(await apiPost(`/api/v1/quick-practice/sessions/${sessionId}/end`, {}));
  },
  async listMySessions(options) {
    return (await apiGet("/api/v1/quick-practice/sessions/my", options)).map(normalizeSession);
  },
  async listAllSessions(options) {
    return (await apiGet("/api/v1/quick-practice/sessions", options)).map(normalizeSession);
  },
};
