import { apiDelete, apiGet, apiPatch, apiPost, apiPostMultipart, apiPut } from "./api";

const RESOURCE_USAGE_CACHE_TTL_MS = 5_000;
const resourceUsageCache = new Map();

function getResourceUsage(classId) {
  const key = String(classId);
  const now = Date.now();
  resourceUsageCache.forEach((entry, cachedKey) => {
    if (!entry.pending && now - entry.cachedAt >= RESOURCE_USAGE_CACHE_TTL_MS) {
      resourceUsageCache.delete(cachedKey);
    }
  });
  const cached = resourceUsageCache.get(key);
  if (cached?.value && now - cached.cachedAt < RESOURCE_USAGE_CACHE_TTL_MS) {
    return Promise.resolve(cached.value);
  }
  if (cached?.pending) return cached.pending;

  const pending = apiGet(`/api/v1/teaching-classes/${classId}/resource-usage`)
    .then((value) => {
      resourceUsageCache.set(key, { value, cachedAt: Date.now(), pending: null });
      return value;
    })
    .catch((error) => {
      if (resourceUsageCache.get(key)?.pending === pending) {
        resourceUsageCache.delete(key);
      }
      throw error;
    });
  resourceUsageCache.set(key, {
    value: cached?.value,
    cachedAt: cached?.cachedAt ?? 0,
    pending,
  });
  return pending;
}

export const TeachingClassesService = {
  list() { return apiGet("/api/v1/teaching-classes"); },
  create(body) { return apiPost("/api/v1/teaching-classes", body); },
  get(classId) { return apiGet(`/api/v1/teaching-classes/${classId}`); },
  resourceUsage(classId) { return getResourceUsage(classId); },
  update(classId, body) { return apiPatch(`/api/v1/teaching-classes/${classId}`, body); },
  capacityPreview(classId) { return apiGet(`/api/v1/teaching-classes/${classId}/capacity-preview`); },
  // inviteUnregistered：找不到帳號的信箱也先加入名單（後端替它留一個待註冊的學生帳號，機器照常建，
  // 學生之後用同一個信箱註冊就接手）。預設不帶：找不到的信箱在 not_found 退回來，讓老師先看過有沒有打錯
  addStudents(classId, emails, { inviteUnregistered = false } = {}) {
    return apiPost(
      `/api/v1/teaching-classes/${classId}/students`,
      inviteUnregistered ? { emails, invite_unregistered: true } : { emails },
    );
  },
  removeStudent(classId, studentId) { return apiDelete(`/api/v1/teaching-classes/${classId}/students/${studentId}`); },
  // 可以上課後才補加的學生：重送他建失敗的機器，或重套網路設定。回傳整個班級
  retryStudentMachines(classId, studentId) {
    return apiPost(`/api/v1/teaching-classes/${classId}/students/${studentId}/retry-machines`, {});
  },
  importStudents(classId, file) {
    const body = new FormData();
    body.append("file", file);
    return apiPostMultipart(`/api/v1/teaching-classes/${classId}/students/import-csv`, body);
  },
  // 只複製群組當下的學生；之後群組異動不會改到這個班級
  importGroup(classId, groupId) { return apiPost(`/api/v1/teaching-classes/${classId}/students/import-group`, { group_id: groupId }); },
  // 老師自己也拿一套和學生相同的機器；建立班級時預設就有，送出建機後跟名單一起鎖定
  setInstructorMachine(classId, enabled) { return apiPut(`/api/v1/teaching-classes/${classId}/instructor-machine`, { enabled }); },
  selectCourse(classId, courseVersionId) { return apiPut(`/api/v1/teaching-classes/${classId}/course`, { course_version_id: courseVersionId }); },
  replaceWeeks(classId, weeks) { return apiPut(`/api/v1/teaching-classes/${classId}/weeks`, weeks); },
  uploadWeekFile(classId, weekId, file) {
    const body = new FormData();
    body.append("file", file);
    return apiPostMultipart(`/api/v1/teaching-classes/${classId}/weeks/${weekId}/files`, body);
  },
  deleteWeekFile(classId, weekId, fileId) { return apiDelete(`/api/v1/teaching-classes/${classId}/weeks/${weekId}/files/${fileId}`); },
  provision(classId) { return apiPost(`/api/v1/teaching-classes/${classId}/provision`, {}); },
  retryFailed(classId) { return apiPost(`/api/v1/teaching-classes/${classId}/retry-failed`, {}); },
  resetFailed(classId) { return apiPost(`/api/v1/teaching-classes/${classId}/reset-failed`, {}); },
  extend(classId, endDate) { return apiPost(`/api/v1/teaching-classes/${classId}/extend`, { end_date: endDate }); },
  // 封存一律回收學生機器；要讓學生繼續用機器請改用 extend
  archive(classId, options = {}) {
    return apiPost(`/api/v1/teaching-classes/${classId}/archive`, {
      force: options.force ?? false,
    });
  },
  reclaim(classId, options = {}) {
    return apiPost(`/api/v1/teaching-classes/${classId}/reclaim`, {
      force: options.force ?? false,
    });
  },
  provisionStatus(classId) { return apiGet(`/api/v1/teaching-classes/${classId}/provision-status`); },
  // 把建機結果寫回班級（會呼叫 PVE），只在輪詢時低頻呼叫，不要每次都打
  reconcile(classId) { return apiPost(`/api/v1/teaching-classes/${classId}/reconcile`, {}); },
};
