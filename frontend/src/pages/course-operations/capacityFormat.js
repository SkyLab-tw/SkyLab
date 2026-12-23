/**
 * 班級容量預檢的數字格式。
 *
 * 一律保留一位小數：取整數會把「需要 7.5 GB、可用 7.9 GB」顯示成「7 / 7」，
 * 老師看到兩邊一樣卻被判不足，會以為計算錯了。整數就不帶 .0。
 */

const GIB = 1024 ** 3;

function oneDecimal(value) {
  return Number(Number(value).toFixed(1));
}

/* 判為不足的那一列：可用量無條件捨去、需要量無條件進位。四捨五入會把「需要 4、可用 3.96」
   顯示成「4 / 4」，兩邊一樣卻標不足。沒有不足的列照常四捨五入（不會反過來顯示成需要比可用多） */
function oneDecimalDown(value) {
  return Math.floor(Number(value) * 10) / 10;
}

function oneDecimalUp(value) {
  return Math.ceil(Number(value) * 10) / 10;
}

/** MB → GB 文字（後端容量合計的 memory_mb） */
export function mbToGb(mb) {
  return oneDecimal(Number(mb ?? 0) / 1024);
}

/** bytes → GB 文字；沒有值（節點離線、舊回應）顯示破折號 */
export function bytesToGb(bytes) {
  return bytes == null ? "—" : oneDecimal(Number(bytes) / GIB);
}

/**
 * 預檢回應的 placement_plan 轉成逐節點列，依節點名稱排序。
 * short* 表示該項需要量大於可用量；沒有可用量（節點離線）時不標。
 */
export function capacityNodeRows(placementPlan) {
  return Object.entries(placementPlan ?? {})
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([node, plan]) => {
      const availableCpu = plan.available_cpu_cores ?? null;
      const availableMemory = plan.available_memory_bytes ?? null;
      const memoryBytes = plan.memory_bytes ?? 0;
      const shortCpu = availableCpu != null && availableCpu < (plan.cpu_cores ?? 0);
      const shortMemory = availableMemory != null && availableMemory < memoryBytes;
      return {
        node,
        machines: plan.machines ?? 0,
        cpuNeed: plan.cpu_cores ?? 0,
        cpuAvailable: availableCpu == null ? "—" : (shortCpu ? oneDecimalDown : oneDecimal)(availableCpu),
        memoryNeed: shortMemory ? oneDecimalUp(memoryBytes / GIB) : bytesToGb(memoryBytes),
        memoryAvailable: shortMemory ? oneDecimalDown(availableMemory / GIB) : bytesToGb(availableMemory),
        shortCpu,
        shortMemory,
      };
    });
}
