/**
 * 機器清單的搜尋與狀態篩選（資源管理、我的資源共用）。兩頁都一次載入全部機器，在前端篩就好；
 * 機器多到要分頁時再改成後端查詢。
 */

/* 狀態切換的分組；「全部」不在這裡，代表不過濾 */
export const STATUS_FILTERS = {
  /* 開通中：已核准、機器還在建立（含課程環境裡還沒建好的機器） */
  provisioning: ["provisioning"],
  running: ["running"],
  stopped: ["stopped"],
};

/* 空白分開的每個詞都要命中，例如「王 192.168」＝王同學那台 192.168 開頭的 */
function words(query) {
  return query.trim().toLowerCase().split(/\s+/).filter(Boolean);
}

function hits(fields, terms) {
  if (!terms.length) return true;
  const text = fields.filter((value) => value != null && value !== "").join(" ").toLowerCase();
  return terms.every((term) => text.includes(term));
}

function statusMatches(status, filter) {
  const allowed = STATUS_FILTERS[filter];
  return !allowed || allowed.includes(status);
}

/** 單台列：比對名稱、VMID、IP、擁有者姓名與信箱、環境與作業系統 */
export function filterResources(resources, { query = "", status = "all" } = {}) {
  const terms = words(query);
  return resources.filter((r) => statusMatches(r.status, status)
    && hits([r.name, r.vmid, r.ip_address, r.owner_name, r.owner_email, r.environment_type, r.os_info], terms));
}

/**
 * 環境群組：群組名稱也算進比對（搜班級名整組都出來），狀態看每台機器。
 * 只留有機器符合的群組，回傳 [{ group, machines }]，machines 是符合的那幾台。
 */
export function filterGroups(groups, { query = "", status = "all" } = {}) {
  const terms = words(query);
  return groups.flatMap((group) => {
    const machines = group.machines.filter((m) => statusMatches(m.status, status)
      && hits([group.title, m.name, m.vmid, m.ip, m.ownerName, m.role, m.os, m.resource?.name, m.resource?.owner_email], terms));
    return machines.length ? [{ group, machines }] : [];
  });
}

/** 建立中的申請（我的資源的佔位列）：比對主機名稱、環境與作業系統 */
export function filterRequests(requests, { query = "" } = {}) {
  const terms = words(query);
  return requests.filter((request) => hits([request.hostname, request.environment_type, request.os_info], terms));
}

/** 狀態切換上的台數徽章（不受搜尋影響，跟班級管理頁一樣） */
export function statusCounts(resources) {
  const counts = { all: resources.length };
  Object.entries(STATUS_FILTERS).forEach(([key, statuses]) => {
    counts[key] = resources.filter((r) => statuses.includes(r.status)).length;
  });
  return counts;
}
