/**
 * 首頁「需要處理的事」的資料整理。
 *
 * 分類軸是急迫度而不是資料來源：現在就處理 / 排進今天 / 只是知會。
 * 照來源分會讓同一件事出現兩次——監控告警與即時異常本來就重疊。
 */

/* guest 的 scope：issue 用 qemu/lxc，alert 用 vm，三種都帶 vmid 就能點回那台機器。 */
const GUEST_SCOPES = new Set(["qemu", "lxc", "vm"]);

/** 異常項目要能點回那台機器；節點沒有專屬頁面，回監控頁。 */
export function resourcePath(row) {
  if (row?.vmid != null && GUEST_SCOPES.has(row.scope)) {
    return `/resource-mgmt/${row.vmid}`;
  }
  return "/monitoring";
}

/* 兩個來源對 guest 的標示法不同：alert 的 scope 是 vm、target 放 vmid；
   issue 的 scope 是 qemu/lxc、target 放機器名稱、vmid 另外給。
   要判斷「是不是同一件事」就得先正規化成同一組 key。
   多叢集下 vmid 只有搭配連線才唯一（同號機器可能同時出現在兩個叢集），
   來源有給 connection_id 時 key 要帶上；沒給時退回只比 vmid（與舊行為相同，
   兩邊都沒給連線資訊時無法分辨叢集）。 */
function guestKey(id, metric, connectionId) {
  return connectionId != null ? `guest|${connectionId}|${id}|${metric}` : `guest|${id}|${metric}`;
}

/** 一筆 issue 可能同時有 CPU 與記憶體兩個 signal，各算一個 key。 */
export function issueKeys(issue) {
  const signals = issue?.signals ?? [];
  if (!signals.length) {
    // 節點離線不是門檻問題，不會有對應的 alert，給它一個不會撞到的 key
    return [`${issue?.scope}|${issue?.target}|offline`];
  }
  return signals.map((signal) => (GUEST_SCOPES.has(issue.scope)
    ? guestKey(issue.vmid, signal.metric, issue.connection_id ?? null)
    : `node|${issue.target}|${signal.metric}`));
}

export function alertKey(alert) {
  if (alert?.scope === "vm") return guestKey(alert.target, alert.metric, alert.connection_id ?? null);
  return `${alert?.scope}|${alert?.target}|${alert?.metric}`;
}

/* 異常列的 React key：guest 用 vmid，不要用機器名稱（PVE 不保證名稱唯一，
   同名機器會撞 key）；有連線資訊時再帶上，區分不同叢集的同號機器。 */
function issueRowKey(issue) {
  const id = issue.vmid ?? issue.target;
  return issue.connection_id != null
    ? `issue-${issue.scope}-${issue.connection_id}-${id}`
    : `issue-${issue.scope}-${id}`;
}

/**
 * 合併「即時異常」與「未解除告警」。
 *
 * 兩邊的門檻判斷共用同一組設定，所以節點／VM 的 CPU 與記憶體會重複；
 * 但只有 alert 涵蓋節點磁碟，只有 issue 涵蓋節點離線，兩邊都不能砍。
 * 作法是 issue 優先（它是即時算的、帶機器名稱），alert 只補 issue 沒說到的。
 */
export function mergeInfraProblems(issues = [], alerts = []) {
  /* guest 以 (vmid, metric) 為身分、連線分開記：同號機器在不同叢集是兩件事，
     不能因為 vmid 相同就把另一叢集的告警當重複丟掉。連線為 null 代表來源
     沒給（例如 issue 還沒帶 connection_id），比對時退回只看 vmid。
     涵蓋的對應要記住是哪一列：被涵蓋的告警只併一列，但訊息不能一起丟，
     例如同一台機器同時有一般 CPU 告警與疑似挖礦告警，挖礦那句「讀不到
     顯卡狀態，請人工確認」只寫在告警訊息裡，丟掉就看不到。 */
  const coveredGuests = new Map();
  const coveredOther = new Set();
  const rows = [];

  const markGuest = (vmid, metric, connectionId, row) => {
    const identity = `${vmid}|${metric}`;
    let byConnection = coveredGuests.get(identity);
    if (!byConnection) {
      byConnection = new Map();
      coveredGuests.set(identity, byConnection);
    }
    const key = connectionId ?? null;
    if (!byConnection.has(key)) byConnection.set(key, row);
  };
  const coveredGuestRow = (vmid, metric, connectionId) => {
    const byConnection = coveredGuests.get(`${vmid}|${metric}`);
    if (!byConnection || byConnection.size === 0) return undefined;
    if (connectionId != null) {
      if (byConnection.has(connectionId)) return byConnection.get(connectionId);
      if (byConnection.has(null)) return byConnection.get(null);
      return undefined;
    }
    if (byConnection.has(null)) return byConnection.get(null);
    return byConnection.values().next().value;
  };
  const appendMessage = (row, message) => {
    if (!message) return;
    row.messages ??= [];
    if (!row.messages.includes(message)) row.messages.push(message);
  };

  for (const issue of issues) {
    const signals = issue.signals ?? [];
    const row = {
      source: "issue",
      key: issueRowKey(issue),
      kind: issue.kind,
      severity: issue.severity,
      scope: issue.scope,
      target: issue.target,
      vmid: issue.vmid ?? null,
      connection_id: issue.connection_id ?? null,
      signals,
      messages: [],
    };
    rows.push(row);
    if (GUEST_SCOPES.has(issue.scope) && signals.length) {
      for (const signal of signals) markGuest(issue.vmid, signal.metric, issue.connection_id, row);
    } else {
      for (const key of issueKeys(issue)) coveredOther.add(key);
    }
  }

  for (const alert of alerts) {
    const vmid = alert.scope === "vm" ? Number(alert.target) || null : null;
    if (alert.scope === "vm") {
      const existing = coveredGuestRow(vmid ?? alert.target, alert.metric, alert.connection_id);
      if (existing) {
        appendMessage(existing, alert.message);
        continue;
      }
    } else {
      const key = alertKey(alert);
      if (coveredOther.has(key)) continue;
      coveredOther.add(key);
    }
    const row = {
      source: "alert",
      key: `alert-${alert.id}`,
      severity: "warning",
      scope: alert.scope,
      target: alert.target,
      vmid,
      connection_id: alert.connection_id ?? null,
      metric: alert.metric,
      value: alert.value,
      threshold: alert.threshold,
      message: alert.message ?? null,
      messages: alert.message ? [alert.message] : [],
    };
    rows.push(row);
    if (alert.scope === "vm") {
      markGuest(vmid ?? alert.target, alert.metric, alert.connection_id, row);
    }
  }

  // 嚴重的排前面，其餘維持來源順序
  return rows.sort((a, b) => (a.severity === b.severity ? 0 : a.severity === "critical" ? -1 : 1));
}

/** 一列異常要顯示的說明文字。 */
export function describeInfraProblem(row, t) {
  /* 合併進同一列的告警訊息：messages 是 mergeInfraProblems 累積的完整清單，
     沒經過合併的列只有單一 message，兩者都要能顯示。 */
  const extraMessages = row.messages?.length
    ? row.messages
    : row.message
      ? [row.message]
      : [];
  /* 平台健康告警（scope=system、metric=health）的 value／threshold 是失敗次數或 0/1，
     不是百分比，也沒有對應的指標名稱；直接顯示後端寫好的說明（同監控頁的作法）。 */
  if (row.source === "alert" && row.scope === "system") {
    return extraMessages[0] || t("AdminDashboardPage.systemHealthAlert");
  }
  if (row.source === "alert") {
    const metric = t(`AdminDashboardPage.pveMetric${row.metric}`);
    const detail = t("AdminDashboardPage.infraAlertDetail", {
      metric,
      value: Number(row.value).toFixed(0),
      threshold: Number(row.threshold).toFixed(0),
    });
    /* 非平台告警的訊息帶有指標以外的資訊（例如疑似挖礦的處置結果、讀不到顯卡須人工確認），
       只畫指標用量會把挖礦警告看成一般高負載；指標說明保留，訊息接在後面（同監控頁的作法） */
    return extraMessages.length ? `${detail} · ${extraMessages.join(" · ")}` : detail;
  }
  if (row.kind === "node_offline") return t("AdminDashboardPage.pveIssueNodeOffline");
  const signals = (row.signals ?? [])
    .map((signal) => `${t(`AdminDashboardPage.pveMetric${signal.metric}`)} ${Number(signal.value).toFixed(0)}%`)
    .join(" · ");
  const base = signals || t("AdminDashboardPage.pveIssueOverloaded");
  /* 被同一台同指標的告警涵蓋時，訊息併進這列：issue 只畫用量，挖礦那句
     「讀不到顯卡狀態，請人工確認」會跟著訊息一起消失，所以接在用量後面。 */
  return extraMessages.length ? `${base} · ${extraMessages.join(" · ")}` : base;
}

/**
 * 現在就處理：服務已經受影響，看到就該動手。
 * 基礎設施異常放前面，因為它會連帶讓其他東西壞掉。
 */
export function buildUrgentRows({ infraProblems = [], failedJobs = 0, miningIncidents = 0 }, t) {
  const rows = infraProblems.map((row) => ({
    key: row.key,
    tone: row.severity === "critical" ? "critical" : "warning",
    icon: row.severity === "critical" ? "error" : "warning",
    title: row.target,
    detail: describeInfraProblem(row, t),
    path: resourcePath(row),
  }));
  /* 挖礦事件卡著一台被凍結的機器與一個等著被定奪的帳號，急迫度等同基礎設施問題 */
  if (miningIncidents > 0) {
    rows.push({
      key: "mining-incidents",
      tone: "critical",
      icon: "report",
      title: t("AdminDashboardPage.issueMiningTitle"),
      detail: t("AdminDashboardPage.issueMiningDesc"),
      count: miningIncidents,
      path: "/monitoring",
    });
  }
  if (failedJobs > 0) {
    rows.push({
      key: "failed-jobs",
      tone: "critical",
      icon: "error_outline",
      title: t("AdminDashboardPage.issueJobsTitle"),
      detail: t("AdminDashboardPage.issueJobsDesc"),
      count: failedJobs,
      path: "/jobs",
    });
  }
  return rows;
}

/** 排進今天：有人被卡住等我放行，但服務沒壞，不必立刻中斷手邊的事。 */
export function buildTodayRows(checks, t) {
  const rows = [];
  if (checks.requests > 0) {
    rows.push({ key: "requests", icon: "pending_actions", title: t("AdminDashboardPage.issueRequestsTitle"), count: checks.requests, path: "/request-review" });
  }
  if (checks.batches > 0) {
    rows.push({ key: "batches", icon: "library_add_check", title: t("AdminDashboardPage.issueBatchesTitle"), count: checks.batches, path: "/batch-review" });
  }
  if (checks.aiRequests > 0) {
    rows.push({ key: "ai", icon: "rate_review", title: t("AdminDashboardPage.issueAiTitle"), count: checks.aiRequests, path: "/ai-api-review" });
  }
  return rows;
}

/** 只是知會：不需要動作的運作數字。 */
export function buildFyiStats(overview, t) {
  if (!overview) return [];
  const guests = (scope) => `${overview[`${scope}_running`] ?? 0}/${(overview[`${scope}_running`] ?? 0) + (overview[`${scope}_stopped`] ?? 0)}`;
  return [
    { key: "nodes", icon: "dns", label: t("AdminDashboardPage.pveNodes"), value: `${overview.nodes_online ?? 0}/${overview.nodes_total ?? 0}`, path: "/monitoring" },
    { key: "vms", icon: "desktop_windows", label: "VM", value: guests("vms"), path: "/resource-mgmt" },
    { key: "lxc", icon: "view_agenda", label: "LXC", value: guests("lxc"), path: "/resource-mgmt" },
  ];
}
