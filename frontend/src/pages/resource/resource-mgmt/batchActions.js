/**
 * 批量操作各自適用哪些機器：規則同單台的電源選單（components/PowerMenu），
 * 狀態對不上的先略過，不送去後端撞錯（例如對已關機的機器按關機）。
 */
const APPLIES = {
  start: (r) => (r.status === "stopped" || r.status === "paused") && !r.start_blocked_reason,
  shutdown: (r) => r.status === "running",
  reboot: (r) => r.status === "running",
  /* LXC 沒有 reset 端點，只送 VM（同單台電源選單） */
  reset: (r) => r.status === "running" && r.type !== "lxc",
  /* starting＝開機卡住時的退路，同單台選單 */
  stop: (r) => r.status === "running" || r.status === "starting",
  delete: () => true,
};

/** 選取的機器裡，這個動作實際要送出的 vmid */
export function applicableVmids(resources, action) {
  const applies = APPLIES[action] ?? (() => true);
  return resources.filter(applies).map((r) => r.vmid);
}

/**
 * 整組開關機只送狀態適用的機器：已在目標狀態的機器不送去後端，免得後端對它下指令撞錯。
 * 環境內機器的狀態以群組列的 `machine.status` 為準（群組收尾時會跟著群組走），
 * 沒有才退回資源自己的狀態；可不可以控制與有沒有 vmid 仍看資源。
 * 動作規則沿用 APPLIES，未知的動作不送。
 */
export function applicableGroupVmids(machines, action) {
  const applies = APPLIES[action];
  if (!applies) return [];
  return machines
    .filter((machine) => {
      const resource = machine?.resource;
      if (!resource?.vmid || resource.can_control === false) return false;
      return applies({
        ...resource,
        status: machine.status ?? resource.status,
        type: machine.type ?? resource.type,
      });
    })
    .map((machine) => machine.resource.vmid);
}

/**
 * 批量操作完成後要保留的勾選：成功的送出機器移除，失敗的與進行中另外勾選的保留。
 * `failedVmids` 為 null（整批請求失敗）時不動選取，由呼叫端決定不呼叫。
 * 沒有 targets 時退回只留失敗的（舊呼叫端行為）。
 */
export function selectionAfterBatch(currentSelected, failedVmids, targets) {
  if (!targets) return [...new Set(failedVmids ?? [])];
  const failed = new Set(failedVmids ?? []);
  const succeeded = new Set(targets.filter((vmid) => !failed.has(vmid)));
  const keep = [...(currentSelected ?? [])].filter((vmid) => !succeeded.has(vmid));
  for (const vmid of failedVmids ?? []) {
    if (!keep.includes(vmid)) keep.push(vmid);
  }
  return keep;
}

/* 失敗提示最多列幾種原因；同一個原因只留第一台，別的台重複同樣的原因不佔位置 */
const FAILURE_REASON_LIMIT = 3;

/**
 * 失敗項目的原因摘要：去重後依出現順序取前幾筆，`hidden` 是沒列出來的不同原因數。
 * 沒有 message 的失敗（例如結果只有 vmid 與 success）不算原因。
 */
export function summarizeFailureReasons(results, limit = FAILURE_REASON_LIMIT) {
  const seen = new Set();
  const details = [];
  let hidden = 0;
  for (const item of results ?? []) {
    if (item?.success || !item?.message || seen.has(item.message)) continue;
    seen.add(item.message);
    if (details.length < limit) details.push({ vmid: item.vmid, message: item.message });
    else hidden += 1;
  }
  return { details, hidden };
}
