import { describe, expect, it } from "vitest";
import {
  alertKey,
  buildFyiStats,
  buildTodayRows,
  buildUrgentRows,
  describeInfraProblem,
  issueKeys,
  mergeInfraProblems,
  resourcePath,
} from "./adminAttention";

const t = (key, vars) => (vars ? `${key}(${Object.values(vars).join(",")})` : key);

describe("resourcePath", () => {
  it("links a guest to its own page and a node to monitoring", () => {
    expect(resourcePath({ scope: "qemu", vmid: 101 })).toBe("/resource-mgmt/101");
    expect(resourcePath({ scope: "lxc", vmid: 202 })).toBe("/resource-mgmt/202");
    expect(resourcePath({ scope: "node", target: "pve02" })).toBe("/monitoring");
    expect(resourcePath({ scope: "qemu", target: "vm-no-id" })).toBe("/monitoring");
  });

  it("links a vm-scoped alert row to the machine, not to monitoring", () => {
    // alert 的 scope 是 vm，mergeInfraProblems 已把 target 正規化成 vmid
    expect(resourcePath({ scope: "vm", target: "101", vmid: 101 })).toBe("/resource-mgmt/101");
    expect(resourcePath({ scope: "vm", target: "101" })).toBe("/monitoring");
  });
});

describe("dedupe keys", () => {
  it("normalises the two sources' different guest notation", () => {
    // issue: scope qemu/lxc、target 是機器名、vmid 另外給
    expect(issueKeys({ scope: "qemu", target: "web-01", vmid: 101, signals: [{ metric: "cpu" }] }))
      .toEqual(["guest|101|cpu"]);
    // alert: scope vm、target 就是 vmid
    expect(alertKey({ scope: "vm", target: "101", metric: "cpu" })).toBe("guest|101|cpu");
  });

  it("scopes guest keys by connection when the source gives one", () => {
    // 多叢集下同號機器是兩台不同的機器，key 不能只比 vmid
    expect(issueKeys({ scope: "qemu", target: "web-01", vmid: 101, connection_id: 1, signals: [{ metric: "cpu" }] }))
      .toEqual(["guest|1|101|cpu"]);
    expect(alertKey({ scope: "vm", target: "101", metric: "cpu", connection_id: 1 })).toBe("guest|1|101|cpu");
    expect(alertKey({ scope: "vm", target: "101", metric: "cpu", connection_id: 2 })).toBe("guest|2|101|cpu");
    // 沒給連線資訊時退回只比 vmid
    expect(alertKey({ scope: "vm", target: "101", metric: "cpu", connection_id: null })).toBe("guest|101|cpu");
  });

  it("gives one key per signal", () => {
    expect(issueKeys({
      scope: "node",
      target: "pve1",
      signals: [{ metric: "cpu" }, { metric: "memory" }],
    })).toEqual(["node|pve1|cpu", "node|pve1|memory"]);
  });

  it("gives an offline node a key no alert can collide with", () => {
    expect(issueKeys({ kind: "node_offline", scope: "node", target: "pve2", signals: [] }))
      .toEqual(["node|pve2|offline"]);
  });
});

describe("mergeInfraProblems", () => {
  const offline = { kind: "node_offline", severity: "critical", scope: "node", target: "pve2", signals: [] };
  const nodeHot = {
    kind: "node_overloaded",
    severity: "warning",
    scope: "node",
    target: "pve1",
    signals: [{ metric: "memory", value: 94, threshold: 90 }],
  };

  it("drops the alert that merely restates an issue", () => {
    const rows = mergeInfraProblems(
      [nodeHot],
      [{ id: "a1", scope: "node", target: "pve1", metric: "memory", value: 94, threshold: 90 }],
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].source).toBe("issue");
  });

  it("keeps a node disk alert, which issues never cover", () => {
    const rows = mergeInfraProblems(
      [nodeHot],
      [{ id: "a2", scope: "node", target: "pve1", metric: "disk", value: 96, threshold: 90 }],
    );
    expect(rows.map((row) => row.source)).toEqual(["issue", "alert"]);
    expect(rows[1].metric).toBe("disk");
  });

  it("keeps an offline node and any alert about it", () => {
    const rows = mergeInfraProblems(
      [offline],
      [{ id: "a3", scope: "node", target: "pve2", metric: "cpu", value: 99, threshold: 90 }],
    );
    expect(rows).toHaveLength(2);
  });

  it("keeps an alert for the same vmid on another connection", () => {
    const issue = {
      kind: "guest_overloaded", severity: "warning", scope: "qemu",
      target: "web-01", vmid: 101, connection_id: 1,
      signals: [{ metric: "cpu", value: 95, threshold: 90 }],
    };
    const rows = mergeInfraProblems([issue], [
      { id: "b1", scope: "vm", target: "101", metric: "cpu", value: 97, threshold: 90, connection_id: 2 },
    ]);
    expect(rows).toHaveLength(2);
    expect(rows.map((row) => row.source)).toEqual(["issue", "alert"]);
    expect(rows[1].connection_id).toBe(2);
  });

  it("still drops an alert restating an issue on the same connection", () => {
    const issue = {
      kind: "guest_overloaded", severity: "warning", scope: "qemu",
      target: "web-01", vmid: 101, connection_id: 1,
      signals: [{ metric: "cpu", value: 95, threshold: 90 }],
    };
    const rows = mergeInfraProblems([issue], [
      { id: "a1", scope: "vm", target: "101", metric: "cpu", value: 95, threshold: 90, connection_id: 1 },
    ]);
    expect(rows).toHaveLength(1);
    expect(rows[0].source).toBe("issue");
  });

  it("keeps alerts for the same vmid on different connections when there is no issue", () => {
    const rows = mergeInfraProblems([], [
      { id: "a1", scope: "vm", target: "101", metric: "cpu", value: 95, threshold: 90, connection_id: 1 },
      { id: "b1", scope: "vm", target: "101", metric: "cpu", value: 96, threshold: 90, connection_id: 2 },
      { id: "a2", scope: "vm", target: "101", metric: "cpu", value: 95, threshold: 90, connection_id: 1 },
    ]);
    expect(rows.map((row) => row.key)).toEqual(["alert-a1", "alert-b1"]);
  });

  it("falls back to vmid-only matching when the issue has no connection_id", () => {
    // 來源沒給連線資訊時無法分辨叢集，維持只比 vmid 的判斷
    const issue = {
      kind: "guest_overloaded", severity: "warning", scope: "qemu",
      target: "web-01", vmid: 101,
      signals: [{ metric: "cpu", value: 95, threshold: 90 }],
    };
    const rows = mergeInfraProblems([issue], [
      { id: "a1", scope: "vm", target: "101", metric: "cpu", value: 95, threshold: 90, connection_id: 1 },
    ]);
    expect(rows).toHaveLength(1);
  });

  it("gives same-named guests distinct keys by vmid", () => {
    const rows = mergeInfraProblems([
      { kind: "guest_overloaded", severity: "warning", scope: "qemu", target: "web", vmid: 101, signals: [{ metric: "cpu", value: 95, threshold: 90 }] },
      { kind: "guest_overloaded", severity: "warning", scope: "qemu", target: "web", vmid: 205, signals: [{ metric: "cpu", value: 96, threshold: 90 }] },
    ], []);
    expect(rows.map((row) => row.key)).toEqual(["issue-qemu-101", "issue-qemu-205"]);
  });

  it("gives the same vmid on different connections distinct keys", () => {
    const rows = mergeInfraProblems([
      { kind: "guest_overloaded", severity: "warning", scope: "qemu", target: "web", vmid: 101, connection_id: 1, signals: [{ metric: "cpu", value: 95, threshold: 90 }] },
      { kind: "guest_overloaded", severity: "warning", scope: "qemu", target: "web", vmid: 101, connection_id: 2, signals: [{ metric: "cpu", value: 96, threshold: 90 }] },
    ], []);
    expect(rows.map((row) => row.key)).toEqual(["issue-qemu-1-101", "issue-qemu-2-101"]);
  });

  it("puts critical first", () => {
    const rows = mergeInfraProblems([nodeHot, offline], []);
    expect(rows[0].target).toBe("pve2");
  });

  it("survives empty input", () => {
    expect(mergeInfraProblems()).toEqual([]);
  });
});

describe("describeInfraProblem", () => {
  it("names the metric and the threshold for an alert", () => {
    const text = describeInfraProblem(
      { source: "alert", metric: "disk", value: 96.4, threshold: 90 },
      t,
    );
    expect(text).toBe("AdminDashboardPage.infraAlertDetail(AdminDashboardPage.pveMetricdisk,96,90)");
  });

  it("says offline for an offline node rather than listing metrics", () => {
    expect(describeInfraProblem({ source: "issue", kind: "node_offline" }, t))
      .toBe("AdminDashboardPage.pveIssueNodeOffline");
  });

  it("lists the signals that tripped", () => {
    expect(describeInfraProblem(
      { source: "issue", kind: "node_overloaded", signals: [{ metric: "cpu", value: 97.2 }] },
      t,
    )).toBe("AdminDashboardPage.pveMetriccpu 97%");
  });

  it("shows the backend message for a platform-health alert instead of a fake percentage", () => {
    const [row] = mergeInfraProblems([], [{
      id: "h1", scope: "system", target: "component:worker", metric: "health",
      value: 0, threshold: 1, message: "Worker down",
    }]);
    const text = describeInfraProblem(row, t);
    expect(text).toBe("Worker down");
    expect(text).not.toContain("pveMetric");
  });

  it("falls back to a generic label when a platform-health alert has no message", () => {
    expect(describeInfraProblem({ source: "alert", scope: "system", metric: "health", value: 3, threshold: 3 }, t))
      .toBe("AdminDashboardPage.systemHealthAlert");
  });

  it("keeps the mining disposition and manual-confirmation note on a vm alert", () => {
    const message = "疑似挖礦：VMID 10388 過去 24 小時平均 CPU 97.0%，已存證，未自動暫停；讀不到顯卡狀態，未自動暫停，請人工確認";
    const [row] = mergeInfraProblems([], [{
      id: "m1", scope: "vm", target: "10388", metric: "cpu", value: 97, threshold: 90, message,
    }]);
    const text = describeInfraProblem(row, t);
    expect(text).toContain("AdminDashboardPage.infraAlertDetail(AdminDashboardPage.pveMetriccpu,97,90)");
    expect(text).toContain(message);
    expect(text).toContain("讀不到顯卡狀態，未自動暫停，請人工確認");
  });

  it("keeps a mining alert message merged into the guest_overloaded issue row covering it", () => {
    const message = "疑似挖礦：VMID 10388 過去 24 小時平均 CPU 97.0%，已存證，未自動暫停；讀不到顯卡狀態，未自動暫停，請人工確認";
    const rows = mergeInfraProblems(
      [{
        kind: "guest_overloaded", severity: "warning", scope: "qemu", target: "web",
        vmid: 10388, connection_id: 1, signals: [{ metric: "cpu", value: 97, threshold: 90 }],
      }],
      [{
        id: "m1", scope: "vm", target: "10388", metric: "cpu", value: 97, threshold: 90,
        connection_id: 1, message,
      }],
    );
    expect(rows).toHaveLength(1);
    expect(rows[0].source).toBe("issue");
    const text = describeInfraProblem(rows[0], t);
    expect(text).toContain("AdminDashboardPage.pveMetriccpu 97%");
    expect(text).toContain(message);
  });

  it("keeps both alert messages when a general cpu alert and a mining alert cover the same guest", () => {
    const general = "VM 10388 的 CPU 用量達 97.0%，超過閾值 90%";
    const mining = "疑似挖礦：VMID 10388 過去 24 小時平均 CPU 97.0%，已存證，未自動暫停；讀不到顯卡狀態，未自動暫停，請人工確認";
    const generalAlert = { id: "g1", scope: "vm", target: "10388", metric: "cpu", value: 97, threshold: 90, connection_id: 1, message: general };
    const miningAlert = { id: "m1", scope: "vm", target: "10388", metric: "cpu", value: 97, threshold: 90, connection_id: 1, message: mining };
    for (const alerts of [[generalAlert, miningAlert], [miningAlert, generalAlert]]) {
      const rows = mergeInfraProblems([], alerts);
      expect(rows).toHaveLength(1);
      const text = describeInfraProblem(rows[0], t);
      expect(text).toContain(general);
      expect(text).toContain(mining);
      expect(text).toContain("讀不到顯卡狀態，未自動暫停，請人工確認");
    }
  });

  it("does not repeat a merged message when the same alert arrives twice", () => {
    const message = "疑似挖礦：VMID 10388 過去 24 小時平均 CPU 97.0%，已存證，未自動暫停；讀不到顯卡狀態，未自動暫停，請人工確認";
    const alert = { id: "m1", scope: "vm", target: "10388", metric: "cpu", value: 97, threshold: 90, connection_id: 1, message };
    const rows = mergeInfraProblems([], [alert, { ...alert }]);
    expect(rows).toHaveLength(1);
    expect(describeInfraProblem(rows[0], t).split(message)).toHaveLength(2);
  });

  it("shows a non-system alert message after the metric detail, and keeps the detail when there is no message", () => {
    expect(describeInfraProblem(
      { source: "alert", scope: "node", target: "pve1", metric: "disk", value: 96, threshold: 90, message: "node pve1 的 disk 用量達 96.0%，超過閾值 90%" },
      t,
    )).toBe("AdminDashboardPage.infraAlertDetail(AdminDashboardPage.pveMetricdisk,96,90) · node pve1 的 disk 用量達 96.0%，超過閾值 90%");
    expect(describeInfraProblem(
      { source: "alert", scope: "node", target: "pve1", metric: "disk", value: 96, threshold: 90 },
      t,
    )).toBe("AdminDashboardPage.infraAlertDetail(AdminDashboardPage.pveMetricdisk,96,90)");
  });
});

describe("buildUrgentRows", () => {
  it("puts infrastructure before our own job queue", () => {
    const rows = buildUrgentRows({
      infraProblems: mergeInfraProblems(
        [{ kind: "node_offline", severity: "critical", scope: "node", target: "pve2", signals: [] }],
        [],
      ),
      failedJobs: 2,
    }, t);
    expect(rows.map((row) => row.key)).toEqual(["issue-node-pve2", "failed-jobs"]);
    expect(rows[0].path).toBe("/monitoring");
  });

  it("links a vm alert row to the machine page", () => {
    const rows = buildUrgentRows({
      infraProblems: mergeInfraProblems([], [
        { id: "v1", scope: "vm", target: "101", metric: "cpu", value: 95, threshold: 90 },
      ]),
    }, t);
    expect(rows).toHaveLength(1);
    expect(rows[0].path).toBe("/resource-mgmt/101");
    expect(rows[0].title).toBe("101");
  });

  it("lists undecided mining incidents between infra and jobs", () => {
    const rows = buildUrgentRows({ infraProblems: [], failedJobs: 1, miningIncidents: 2 }, t);
    expect(rows.map((row) => row.key)).toEqual(["mining-incidents", "failed-jobs"]);
    expect(rows[0].count).toBe(2);
    expect(rows[0].path).toBe("/monitoring");
  });

  it("omits the job and mining rows when there is nothing to act on", () => {
    expect(buildUrgentRows({ infraProblems: [], failedJobs: 0, miningIncidents: 0 }, t)).toEqual([]);
  });
});

describe("buildTodayRows", () => {
  it("only lists queues that actually have something waiting", () => {
    const rows = buildTodayRows({ requests: 0, batches: 3, aiRequests: 1 }, t);
    expect(rows.map((row) => row.key)).toEqual(["batches", "ai"]);
    expect(rows.every((row) => row.count > 0)).toBe(true);
  });
});

describe("buildFyiStats", () => {
  it("reads running over total for each kind", () => {
    const stats = buildFyiStats({
      nodes_online: 17,
      nodes_total: 18,
      vms_running: 1,
      vms_stopped: 1,
      lxc_running: 0,
      lxc_stopped: 4,
    }, t);
    expect(stats.map((row) => row.value)).toEqual(["17/18", "1/2", "0/4"]);
  });

  it("returns nothing when the overview never arrived", () => {
    expect(buildFyiStats(null, t)).toEqual([]);
  });
});
