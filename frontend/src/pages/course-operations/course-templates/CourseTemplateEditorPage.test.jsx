// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { withQueryClient } from "../../../queries/testing";
import { createQueryClient } from "../../../queries/queryClient";
import { courseEnvironmentKeys } from "../../../queries/courseEnvironments";
import CourseTemplateEditorPage from "./CourseTemplateEditorPage";

const mocks = vi.hoisted(() => ({
  saveDraft: vi.fn(), publish: vi.fn(), get: vi.fn(), saveBasics: vi.fn(), uploadFile: vi.fn(), removeFile: vi.fn(), confirm: vi.fn(), downloadFile: vi.fn(), downloadBlob: vi.fn(),
  templatesList: vi.fn(), apiGet: vi.fn(), confirmLeave: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
  guard: { last: undefined },
  t: (key) => key,
}));
vi.mock("../../../services/courseEnvironments", () => ({
  courseNodeHasUsableSource: () => true,
  CourseEnvironmentsService: { saveDraft: mocks.saveDraft, publish: mocks.publish, get: mocks.get, saveBasics: mocks.saveBasics, uploadFile: mocks.uploadFile, removeFile: mocks.removeFile, downloadFile: mocks.downloadFile },
}));
vi.mock("../../../services/templates", () => ({ TemplatesService: { list: (...args) => mocks.templatesList(...args) } }));
vi.mock("../../../services/api", () => ({ apiGet: (...args) => mocks.apiGet(...args), downloadBlob: mocks.downloadBlob, isNotFound: (err) => err?.status === 404 }));
vi.mock("../../../services/reverseProxy", () => ({ ReverseProxyService: { setupContext: async () => ({ enabled: false, zones: [] }), checkDomainAvailability: async () => ({ available: true }) } }));
vi.mock("../../../services/firewall", () => ({ getTopology: async () => ({ nodes: [] }), createConnection: vi.fn(), createVmRule: vi.fn(), publishService: vi.fn(), replacePublishedService: vi.fn() }));
vi.mock("../../../services/auth", () => ({ AuthStorage: { getSnapshot: () => ({ sessionId: "test" }) } }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({
  useUnsavedChanges: () => ({ confirmLeave: mocks.confirmLeave }),
  useUnsavedChangesGuard: (dirty) => { mocks.guard.last = dirty; },
}));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("react-i18next", async (importOriginal) => ({ ...await importOriginal(), useTranslation: () => ({ t: mocks.t }) }));
vi.mock("@xyflow/react", async () => {
  const { useState } = await import("react");
  return {
    ReactFlow: ({ children }) => <div>{children}</div>,
    Panel: ({ children }) => <div>{children}</div>, Background: () => null, Handle: () => null,
    BackgroundVariant: { Dots: "dots" }, Controls: () => null, MiniMap: () => null,
    Position: { Top: "top", Right: "right", Bottom: "bottom", Left: "left" }, useNodesState: (nodes) => [...useState(nodes), () => {}],
    BaseEdge: () => null, EdgeLabelRenderer: ({ children }) => <div>{children}</div>, getBezierPath: () => ["", 0, 0],
  };
});

const initial = {
  id: "new", name: "Linux", description: "", status: "draft", usageScope: "course",
  nodes: [{ id: "web", name: "Web", role: "server", type: "lxc", sourceType: "custom", customImageRef: "debian", cpu: 1, memory: 1, disk: 8 }], edges: [], publications: [],
};
let host, root;
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.t = (key) => key;
  mocks.templatesList.mockImplementation(async () => ({ data: [] }));
  mocks.apiGet.mockImplementation(async () => []);
  sessionStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  mocks.confirm.mockResolvedValue(true);
  mocks.confirmLeave.mockResolvedValue(true);
  mocks.guard.last = undefined;
  mocks.saveDraft.mockImplementation(async (_, item) => ({ ...item, id: "env-1", version: 1 }));
  mocks.publish.mockResolvedValue({ ...initial, id: "env-1", status: "published" });
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

/* TanStack Query 的通知走 setTimeout(0)：先等一個 timer tick 再清 microtask */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderNew(draft = initial, tab = "machines") {
  if (draft) sessionStorage.setItem("courseTemplateEditorDraft:test:new", JSON.stringify(draft));
  await act(async () => {
    root.render(withQueryClient(<MemoryRouter initialEntries={[`/course-template-management/new?tab=${tab}&returnTo=/done`]}>
      <Routes><Route path="/course-template-management/new" element={<CourseTemplateEditorPage />} /><Route path="/done" element={<p>Published</p>} /></Routes>
    </MemoryRouter>));
  });
}

function renderExisting() {
  return act(async () => {
    root.render(withQueryClient(<MemoryRouter initialEntries={["/course-template-management/env-1?tab=basic"]}>
      <Routes><Route path="/course-template-management/:templateId" element={<CourseTemplateEditorPage />} /></Routes>
    </MemoryRouter>));
  });
}

async function renderPublished(overrides = {}) {
  mocks.get.mockResolvedValue({ ...initial, id: "env-1", status: "published", version: 2, updatedAt: "2026-09-16", ...overrides });
  await renderExisting();
  await flush();
}

function setSelect(select, value) {
  Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(select, value);
  select.dispatchEvent(new Event("change", { bubbles: true }));
}

it("automatically saves basic input even before any machine is configured", async () => {
  vi.useFakeTimers();
  try {
    await renderNew(null, "basic");
    expect(mocks.saveDraft).not.toHaveBeenCalled();
    const name = host.querySelector("input");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, "New lab");
      name.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => vi.advanceTimersByTimeAsync(700));
    expect(mocks.saveDraft).toHaveBeenCalledWith(null, expect.objectContaining({ name: "New lab", nodes: [] }));
    /* 存好了就安靜：不再常駐「已儲存」橫幅 */
    expect(host.textContent).not.toContain("CourseTemplateEditorPage.autosave.");
  } finally { vi.useRealTimers(); }
});

/* http://<IP>:8082 不是 secure context，瀏覽器沒有 crypto.randomUUID：以前一掛載就丟 TypeError，整頁變成當機畫面 */
it("opens and autosaves a new environment over plain http, where crypto.randomUUID does not exist", async () => {
  const realCrypto = globalThis.crypto;
  vi.stubGlobal("crypto", { getRandomValues: (bytes) => realCrypto.getRandomValues(bytes) });
  vi.useFakeTimers();
  try {
    await renderNew(null, "basic");
    const name = host.querySelector("input");
    expect(name).not.toBeNull();
    for (const text of ["New", "New lab"]) {
      await act(async () => {
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, text);
        name.dispatchEvent(new Event("input", { bubbles: true }));
      });
    }
    /* 暫存草稿與送出的內容帶同一個 id；後端以 uuid.UUID 驗證 draft_id */
    const stored = JSON.parse(sessionStorage.getItem("courseTemplateEditorDraft:test:new"));
    expect(stored.draftRequestId).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
    await act(async () => vi.advanceTimersByTimeAsync(700));
    expect(mocks.saveDraft).toHaveBeenCalledExactlyOnceWith(null, expect.objectContaining({ name: "New lab", draftRequestId: stored.draftRequestId }));
  } finally {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  }
});

it("draws a connection between two machines through the shared connection dialog", async () => {
  vi.useFakeTimers();
  try {
    await renderNew({
      ...initial,
      nodes: [
        ...initial.nodes,
        { id: "db", name: "DB", role: "database", type: "lxc", sourceType: "custom", customImageRef: "debian", cpu: 1, memory: 1, disk: 8 },
      ],
    });
    const addConnection = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.addConnectionBtn"));
    await act(async () => addConnection.click());
    /* 課程模板只有兩個意圖：開放服務、互通；沒有上網與自己寫規則 */
    const intents = [...document.querySelectorAll("[data-guide='connection-dialog-endpoints'] button")].map((button) => button.textContent);
    expect(intents.some((text) => text.includes("ConnectionDialog.intentPeer"))).toBe(true);
    expect(intents.some((text) => text.includes("ConnectionDialog.intentOutbound"))).toBe(false);
    expect(intents.some((text) => text.includes("ConnectionDialog.intentRule"))).toBe(false);
    const peer = [...document.querySelectorAll("[data-guide='connection-dialog-endpoints'] button")].find((button) => button.textContent.includes("ConnectionDialog.intentPeer"));
    await act(async () => peer.click());
    const port = document.querySelector("[data-guide='connection-dialog'] [data-port-input]");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(port, "3306");
      port.dispatchEvent(new Event("input", { bubbles: true }));
    });
    const submit = document.querySelector("[data-guide='connection-dialog'] button[type='submit']");
    await act(async () => submit.click());
    await act(async () => vi.advanceTimersByTimeAsync(700));
    const saved = mocks.saveDraft.mock.calls.at(-1)[1];
    expect(saved.edges).toEqual([expect.objectContaining({ source: "web", target: "db", protocol: "tcp", port: 3306, direction: "one_way" })]);
  } finally { vi.useRealTimers(); }
});

/* 後端發布時才擋的幾項，前端先說清楚：不跳確認框、不送出 */
const dbNode = { id: "db", name: "DB", role: "database", type: "lxc", sourceType: "custom", customImageRef: "debian", cpu: 1, memory: 1, disk: 8 };
const peerEdges = (count) => Array.from({ length: count }, (_, index) => ({ id: `edge-${index}`, source: "web", target: "db", direction: "one_way", protocol: "tcp", port: 1000 + index }));
const publishBtn = () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.publishLabel"));

it.each([
  ["a machine without a name", { nodes: [initial.nodes[0], { ...dbNode, name: "  " }] }, "CourseTemplateEditorPage.machineNameRequiredReason"],
  ["a machine without a role", { nodes: [{ ...initial.nodes[0], role: "" }] }, "CourseTemplateEditorPage.machineRoleRequiredReason"],
  ["more connections than the backend accepts", { nodes: [initial.nodes[0], dbNode], edges: peerEdges(7) }, "CourseTemplateEditorPage.tooManyConnections"],
  ["more published services than the backend accepts", { publications: Array.from({ length: 7 }, (_, index) => ({ id: `pub-${index}`, nodeKey: "web", mode: "port_forward", port: 8000 + index, protocol: "tcp" })) }, "CourseTemplateEditorPage.tooManyPublications"],
])("refuses to publish %s and says why", async (_label, patch, reason) => {
  await renderNew({ ...initial, ...patch });
  await act(async () => publishBtn().click());
  expect(mocks.toast.error).toHaveBeenCalledWith(reason);
  expect(mocks.confirm).not.toHaveBeenCalled();
  expect(mocks.publish).not.toHaveBeenCalled();
});

/* 連線上限在開對話框前就知道：滿了的那一種卡片反灰並寫原因，兩種都滿時按鈕直接停用 */
const publications = (count) => Array.from({ length: count }, (_, index) => ({ id: `pub-${index}`, nodeKey: "web", mode: "port_forward", port: 8000 + index, protocol: "tcp" }));
const addConnectionBtn = () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.addConnectionBtn") || button.textContent.includes("CourseTemplateEditorPage.atLimitBtn"));

it("greys out the full kind of connection in the dialog and says why", async () => {
  await renderNew({ ...initial, nodes: [initial.nodes[0], dbNode], edges: peerEdges(6) });
  expect(addConnectionBtn().disabled).toBe(false);
  await act(async () => addConnectionBtn().click());
  const cards = [...document.querySelectorAll("[data-guide='connection-dialog-endpoints'] button")];
  const peer = cards.find((button) => button.textContent.includes("ConnectionDialog.intentPeer"));
  const publish = cards.find((button) => button.textContent.includes("ConnectionDialog.intentPublish"));
  expect(peer.disabled).toBe(true);
  expect(peer.textContent).toContain("CourseTemplateEditorPage.tooManyConnections");
  expect(publish.disabled).toBe(false);
});

it("turns Add connection into a disabled limit button when both kinds are full", async () => {
  await renderNew({ ...initial, nodes: [initial.nodes[0], dbNode], edges: peerEdges(6), publications: publications(6) });
  const button = addConnectionBtn();
  expect(button.textContent).toContain("CourseTemplateEditorPage.atLimitBtn");
  expect(button.disabled).toBe(true);
});

it.each([
  ["name", { ...dbNode, name: "  " }, "CourseTemplateEditorPage.fieldName"],
  ["role", { ...dbNode, role: "" }, "CourseTemplateEditorPage.fieldRole"],
])("a publish blocked by a missing %s selects that machine and focuses the field", async (_field, broken, label) => {
  await renderNew({ ...initial, nodes: [initial.nodes[0], broken] });
  await act(async () => publishBtn().click());
  await flush();
  const input = [...host.querySelectorAll("label")].find((node) => node.textContent.startsWith(label))?.querySelector("input");
  expect(input).toBeTruthy();
  expect(document.activeElement).toBe(input);
  expect(input.getAttribute("aria-invalid")).toBe("true");
  expect(input.className).toContain("fieldInvalid");
});

it("removes manual save and publishes a new environment with the latest draft", async () => {
  await renderNew();
  const publish = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.publishLabel"));
  expect(publish.disabled).toBe(false);
  await act(async () => publish.click());
  expect(mocks.saveDraft).toHaveBeenCalledWith(null, expect.objectContaining({ name: "Linux" }));
  expect(mocks.publish).toHaveBeenCalledExactlyOnceWith("env-1");
  expect(host.textContent).toBe("Published");
});

it("does not publish on save failure, and retry keeps the edits", async () => {
  mocks.saveDraft.mockRejectedValueOnce(new Error("offline"));
  await renderNew();
  const publish = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.publishLabel"));
  await act(async () => publish.click());
  expect(mocks.publish).not.toHaveBeenCalled();
  expect(host.textContent).toContain("CourseTemplateEditorPage.autosave.error");
  const retry = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.retryAutosave"));
  await act(async () => retry.click());
  expect(mocks.saveDraft).toHaveBeenLastCalledWith(null, expect.objectContaining({ name: "Linux" }));
  expect(host.textContent).not.toContain("CourseTemplateEditorPage.autosave.error");
});

it("lets a published environment change its basics without a new version", async () => {
  mocks.saveBasics.mockImplementation(async (_id, item) => ({ ...item, status: "published" }));
  await renderPublished({ usageScope: "both" });
  const [usageScope] = [...host.querySelectorAll("select")];
  /* 基本資訊這一整組都能改，機器設定才是凍結的 */
  expect(host.querySelector("input").disabled).toBe(false);
  expect(usageScope.disabled).toBe(false);
  const save = () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.saveBasicsBtn"));
  expect(save().disabled).toBe(true);
  await act(async () => setSelect(usageScope, "course"));
  await act(async () => save().click());
  expect(mocks.saveBasics).toHaveBeenCalledWith("env-1", expect.objectContaining({ usageScope: "course" }));
  expect(mocks.saveDraft).not.toHaveBeenCalled();
});

/* 說明文件上傳區塊：happy-dom 的 DataTransfer 不完整，直接把 dataTransfer 掛到原生事件上 */
const docDropzone = () => host.querySelector("input[type=file]").closest("label");
async function dropDocs(files) {
  const event = new Event("drop", { bubbles: true, cancelable: true });
  Object.defineProperty(event, "dataTransfer", { value: { files, types: ["Files"] } });
  await act(async () => {
    docDropzone().dispatchEvent(event);
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}
const doc = (id, filename) => ({ id, filename, sizeBytes: 1 });

it("uploads several documents from one drop, one at a time, updating the list as each lands", async () => {
  mocks.uploadFile.mockReset()
    .mockResolvedValueOnce({ files: [doc("f1", "guide.pdf")] })
    .mockResolvedValueOnce({ files: [doc("f1", "guide.pdf"), doc("f2", "lab.md")] });
  await renderPublished();
  expect(docDropzone().querySelector("input").multiple).toBe(true);
  const guide = new File(["a"], "guide.pdf");
  const lab = new File(["b"], "lab.md");

  await dropDocs([guide, lab]);

  expect(mocks.uploadFile.mock.calls).toEqual([["env-1", guide], ["env-1", lab]]);
  expect(host.textContent).toContain("guide.pdf");
  expect(host.textContent).toContain("lab.md");
  expect(mocks.toast.success).toHaveBeenCalledWith("CourseTemplateEditorPage.filesUploaded");
});

it("keeps the documents that made it and reports only the failed ones", async () => {
  mocks.uploadFile.mockReset()
    .mockResolvedValueOnce({ files: [doc("f1", "guide.pdf")] })
    .mockRejectedValueOnce(new Error("too large"));
  await renderPublished();

  await dropDocs([new File(["a"], "guide.pdf"), new File(["b"], "huge.zip")]);

  expect(host.textContent).toContain("guide.pdf");
  expect(mocks.toast.success).not.toHaveBeenCalled();
  expect(mocks.toast.error).toHaveBeenCalledWith("CourseTemplateEditorPage.filesUploadPartialFail");
});

it("keeps the document dropzone disabled until the environment exists", async () => {
  mocks.uploadFile.mockReset();
  await renderNew(initial, "basic");
  expect(docDropzone().querySelector("input").disabled).toBe(true);
  expect(docDropzone().textContent).toContain("CourseTemplateEditorPage.filesNeedSaveHint");

  await dropDocs([new File(["a"], "guide.pdf")]);

  expect(mocks.uploadFile).not.toHaveBeenCalled();
});

/* 附件要帶 Bearer token：點檔名走 downloadFile 抓 Blob 再交給 downloadBlob 存檔，不能是裸 <a href>（會 401） */
it("downloads an attachment through the authenticated service when its name is clicked", async () => {
  mocks.downloadFile.mockResolvedValue(new Blob(["x"]));
  await renderPublished({ files: [doc("f1", "guide.pdf")] });
  expect(host.querySelector("a[href*='/files/']")).toBeNull();
  const link = [...host.querySelectorAll("button")].find((button) => button.textContent === "guide.pdf");
  await act(async () => link.click());
  expect(mocks.downloadFile).toHaveBeenCalledWith("env-1", "f1");
  expect(mocks.downloadBlob).toHaveBeenCalledWith(expect.any(Blob), "guide.pdf");
});

it("shows a retryable error instead of a blank editor when an existing environment fails to load", async () => {
  mocks.get.mockRejectedValueOnce(new Error("offline"));
  await renderExisting();
  await flush();
  expect(mocks.toast.error).toHaveBeenCalledWith("offline");
  /* 空白表單打的字會寫成這個環境的暫存草稿，下次進來還原時蓋掉伺服器上的草稿：不給編輯 */
  expect(host.querySelector("input, textarea, select")).toBeNull();
  expect(sessionStorage.length).toBe(0);

  mocks.get.mockResolvedValue({ ...initial, id: "env-1", version: 1 });
  const retry = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("Error.retry"));
  await act(async () => retry.click());
  await flush();
  expect(mocks.get).toHaveBeenCalledTimes(2);
  expect(host.querySelector("input").value).toBe("Linux");
});

/* 編輯中的內容不能被背景資料蓋掉：自動儲存把伺服器那份寫回快取後，編輯器不會用它重新初始化 */
it("keeps local edits when an autosave writes the server copy back into the cache", async () => {
  mocks.get.mockResolvedValue({ ...initial, id: "env-1", status: "draft", version: 1 });
  mocks.saveDraft.mockImplementation(async (_, item) => ({ ...item, id: "env-1", version: 2, name: "Server copy" }));
  await renderExisting();
  await flush();
  const name = host.querySelector("input");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, "Local edit");
    name.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 750)); });
  await flush();
  expect(mocks.saveDraft).toHaveBeenCalledWith("env-1", expect.objectContaining({ name: "Local edit" }));
  expect(mocks.get).toHaveBeenCalledTimes(1);
  expect(host.querySelector("input").value).toBe("Local edit");
});

it("restores a leftover draft over a freshly loaded draft environment", async () => {
  sessionStorage.setItem("courseTemplateEditorDraft:test:env-1", JSON.stringify({ ...initial, id: "env-1", name: "Unsaved draft" }));
  mocks.get.mockResolvedValue({ ...initial, id: "env-1", status: "draft", version: 1 });
  await renderExisting();
  await flush();
  expect(host.querySelector("input").value).toBe("Unsaved draft");
  expect(mocks.toast.success).toHaveBeenCalledWith("CourseTemplateEditorPage.draftRestoredMsg");
});

it("opens a blank new environment when the autosaved draft points to a deleted environment", async () => {
  mocks.get.mockRejectedValueOnce({ status: 404, message: "not found" });
  await renderNew({ ...initial, id: "env-1", name: "Deleted draft" }, "basic");
  await flush();
  /* 草稿指到的環境已不存在：清掉草稿開空白新環境，不卡在可重試的錯誤畫面 */
  expect(sessionStorage.getItem("courseTemplateEditorDraft:test:new")).toBeNull();
  expect(host.querySelector("input")).toBeTruthy();
  expect(host.querySelector("input").value).toBe("");
  expect(mocks.toast.error).not.toHaveBeenCalledWith("not found");
});

it("opens a blank new environment when the draft's environment is no longer a draft", async () => {
  mocks.get.mockResolvedValueOnce({ ...initial, id: "env-1", name: "Published elsewhere", status: "published", version: 2 });
  await renderNew({ ...initial, id: "env-1", name: "Stale draft" }, "basic");
  await flush();
  expect(sessionStorage.getItem("courseTemplateEditorDraft:test:new")).toBeNull();
  expect(host.querySelector("input").value).toBe("");
});

it("does not refocus the blocked machine when switching back to the machines tab", async () => {
  await renderNew({ ...initial, nodes: [initial.nodes[0], { ...dbNode, role: "" }] });
  await act(async () => publishBtn().click());
  await flush();
  const roleInput = () => [...host.querySelectorAll("label")].find((node) => node.textContent.startsWith("CourseTemplateEditorPage.fieldRole"))?.querySelector("input");
  expect(document.activeElement).toBe(roleInput());
  const stepBtn = (label) => [...host.querySelectorAll("button")].find((button) => button.textContent.includes(label));
  await act(async () => stepBtn("CourseTemplateEditorPage.tabBasicLabel").click());
  await flush();
  await act(async () => stepBtn("CourseTemplateEditorPage.tabMachinesLabel").click());
  await flush();
  /* 切回機器分頁後回到第一台，不再自動選中、聚焦剛補過的欄位 */
  expect(roleInput().value).toBe("server");
  expect(document.activeElement).not.toBe(roleInput());
});

it("rejects two identical ports submitted in one publication dialog", async () => {
  await renderNew(initial);
  const addConnection = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.addConnectionBtn"));
  await act(async () => addConnection.click());
  await flush();
  const publishIntent = [...document.querySelectorAll("[data-guide='connection-dialog-endpoints'] button")].find((button) => button.textContent.includes("ConnectionDialog.intentPublish"));
  await act(async () => publishIntent.click());
  await flush();
  const portInputs = () => [...document.querySelectorAll("[data-guide='connection-dialog'] [data-port-input]")];
  expect(portInputs()).toHaveLength(1);
  const addPort = [...document.querySelectorAll("button")].find((button) => button.textContent.includes("ConnectionDialog.addPort"));
  await act(async () => addPort.click());
  await flush();
  expect(portInputs()).toHaveLength(2);
  await act(async () => {
    for (const input of portInputs()) {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, "80");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }
  });
  const submit = document.querySelector("[data-guide='connection-dialog'] button[type='submit']");
  await act(async () => submit.click());
  await flush();
  expect(document.body.textContent).toContain("CourseTemplateEditorPage.duplicatePublicationPort");
  expect(document.querySelector("[data-guide='connection-dialog']")).toBeTruthy();
});

it("disables the back button while leaving waits for autosave", async () => {
  let resolveSave;
  mocks.saveDraft.mockImplementationOnce(() => new Promise((resolve) => {
    resolveSave = () => resolve({ ...initial, id: "env-1", version: 1 });
  }));
  await renderNew(initial, "basic");
  const backBtn = () => [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.backBtn"));
  await act(async () => backBtn().click());
  await flush();
  expect(backBtn().disabled).toBe(true);
  expect(mocks.saveDraft).toHaveBeenCalledTimes(1);
  await act(async () => { resolveSave(); });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 200)); });
  expect(host.textContent).toBe("Published");
});

it("only lists ready qemu platform templates as custom VM sources and names machines from the template name", async () => {
  mocks.templatesList.mockImplementation(async () => ({ data: [
    { id: "tpl-100", name: "ubuntu", status: "ready", resource_type: "qemu", pve_vmid: 100, default_cores: 2, default_memory: 2048, default_disk: 20 },
    { id: "tpl-200", name: "debian-lxc", status: "ready", resource_type: "lxc", pve_vmid: 200, default_cores: 2, default_memory: 2048, default_disk: 20 },
    { id: "tpl-300", name: "updating", status: "updating", resource_type: "qemu", pve_vmid: 300, default_cores: 2, default_memory: 2048, default_disk: 20 },
  ] }));
  mocks.apiGet.mockImplementation(async (path) => path === "/api/v1/vm/templates" ? [
    { vmid: 100, name: "ubuntu", node: "pve1", cores: 2, memory_mb: 2048, disk_gb: 20 },
    { vmid: 200, name: "lxc-base", node: "pve1", cores: 2, memory_mb: 2048, disk_gb: 20 },
    { vmid: 999, name: "unregistered", node: "pve1", cores: 2, memory_mb: 2048, disk_gb: 20 },
  ] : []);
  /* 日文標籤用全形中點分隔：機器名稱不該從顯示文字反推 */
  mocks.t = (key, vars) => key === "CourseTemplateEditorPage.vmImageLabel" ? `${vars.name} ・ID ${vars.vmid} ・${vars.node}` : key;
  await renderNew(initial);
  await flush();
  await act(async () => setSelect(host.querySelectorAll("select")[0], "custom"));
  await flush();
  const sourceSelect = host.querySelectorAll("select")[2];
  expect([...sourceSelect.options].map((option) => option.value)).toEqual(expect.arrayContaining(["100"]));
  expect([...sourceSelect.options].map((option) => option.value)).not.toContain("999");
  expect([...sourceSelect.options].map((option) => option.value)).not.toContain("200");
  expect([...sourceSelect.options].find((option) => option.value === "100").textContent).toContain("ubuntu ・ID 100 ・pve1");
  await act(async () => setSelect(sourceSelect, "100"));
  const addMachine = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.addMachineBtn"));
  await act(async () => addMachine.click());
  await flush();
  const nameInput = [...host.querySelectorAll("label")].find((node) => node.textContent.startsWith("CourseTemplateEditorPage.fieldName"))?.querySelector("input");
  expect(nameInput.value).toBe("ubuntu");
});

/* 自動儲存成功後草稿已在伺服器上：暫存草稿要清掉，重新整理不能用舊內容蓋掉較新的伺服器版本 */
it("clears the local draft once an autosave for an existing environment succeeds", async () => {
  mocks.get.mockResolvedValue({ ...initial, id: "env-1", status: "draft", version: 1 });
  await renderExisting();
  await flush();
  const name = host.querySelector("input");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, "Local edit");
    name.dispatchEvent(new Event("input", { bubbles: true }));
  });
  expect(JSON.parse(sessionStorage.getItem("courseTemplateEditorDraft:test:env-1")).name).toBe("Local edit");
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 750)); });
  await flush();
  expect(mocks.saveDraft).toHaveBeenCalledWith("env-1", expect.objectContaining({ name: "Local edit" }));
  expect(sessionStorage.getItem("courseTemplateEditorDraft:test:env-1")).toBeNull();
});

it("keeps only the created id in the local draft after a new environment autosaves", async () => {
  vi.useFakeTimers();
  try {
    await renderNew(null, "basic");
    const name = host.querySelector("input");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, "New lab");
      name.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => vi.advanceTimersByTimeAsync(700));
    const stored = JSON.parse(sessionStorage.getItem("courseTemplateEditorDraft:test:new"));
    expect(stored.id).toBe("env-1");
    expect(stored.name).toBeUndefined();
    expect(stored.nodes).toBeUndefined();
  } finally { vi.useRealTimers(); }
});

it("reloads from the server instead of restoring the id-only draft left by a successful autosave", async () => {
  await renderNew(null, "basic");
  const name = host.querySelector("input");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, "New lab");
    name.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 750)); });
  await flush();
  expect(mocks.saveDraft).toHaveBeenCalledTimes(1);
  const stored = sessionStorage.getItem("courseTemplateEditorDraft:test:new");
  expect(JSON.parse(stored).id).toBe("env-1");
  expect(JSON.parse(stored).nodes).toBeUndefined();
  /* 模擬 F5：卸載清理跑過之後把指標寫回去（整頁載入不會跑卸載清理） */
  await act(async () => root.unmount());
  await flush();
  sessionStorage.setItem("courseTemplateEditorDraft:test:new", stored);
  mocks.get.mockResolvedValue({ ...initial, id: "env-1", name: "New lab", status: "draft", version: 1, files: [] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  await renderNew(null, "basic");
  await flush();
  expect(host.querySelector("input").value).toBe("New lab");
  expect(mocks.toast.success).not.toHaveBeenCalledWith("CourseTemplateEditorPage.draftRestoredMsg");
  const stepBtn = (label) => [...host.querySelectorAll("button")].find((button) => button.textContent.includes(label));
  await act(async () => stepBtn("CourseTemplateEditorPage.tabMachinesLabel").click());
  await flush();
  const machineName = [...host.querySelectorAll("label")].find((node) => node.textContent.startsWith("CourseTemplateEditorPage.fieldName"))?.querySelector("input");
  expect(machineName.value).toBe("Web");
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 750)); });
  await flush();
  expect(mocks.saveDraft).toHaveBeenCalledTimes(1);
});

it("opens the server copy when only an id pointer is left in the draft", async () => {
  sessionStorage.setItem("courseTemplateEditorDraft:test:new", JSON.stringify({ id: "env-1", draftRequestId: "x" }));
  mocks.get.mockResolvedValue({ ...initial, id: "env-1", name: "Server name", status: "draft", version: 3, files: [] });
  await renderNew(null, "basic");
  await flush();
  expect(host.querySelector("input").value).toBe("Server name");
  expect(mocks.toast.success).not.toHaveBeenCalledWith("CourseTemplateEditorPage.draftRestoredMsg");
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 800)); });
  await flush();
  expect(mocks.saveDraft).not.toHaveBeenCalled();
});

it("keeps a newer edit in the draft while its autosave is still running", async () => {
  let resolveFirst;
  let resolveSecond;
  mocks.saveDraft
    .mockImplementationOnce(() => new Promise((resolve) => { resolveFirst = resolve; }))
    .mockImplementationOnce(() => new Promise((resolve) => { resolveSecond = resolve; }));
  await renderNew(null, "basic");
  const name = host.querySelector("input");
  const type = async (text) => {
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, text);
      name.dispatchEvent(new Event("input", { bubbles: true }));
    });
  };
  await type("First");
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 750)); });
  expect(mocks.saveDraft).toHaveBeenCalledTimes(1);
  await type("Second");
  await act(async () => resolveFirst({ id: "env-1", version: 1, name: "First", nodes: [] }));
  await act(async () => { for (let i = 0; i < 5; i += 1) await Promise.resolve(); });
  /* 第一份存好了，但第二份還在存：草稿要留著第二份，不能被第一份的成功清掉 */
  expect(JSON.parse(sessionStorage.getItem("courseTemplateEditorDraft:test:new")).name).toBe("Second");
  await act(async () => resolveSecond({ id: "env-1", version: 1, name: "Second", nodes: [] }));
  await act(async () => { for (let i = 0; i < 5; i += 1) await Promise.resolve(); });
  expect(JSON.parse(sessionStorage.getItem("courseTemplateEditorDraft:test:new")).name).toBeUndefined();
});

/* 還原草稿時伺服器欄位（特別是文件清單）要以剛抓到的那份為準，不能用草稿裡的舊值 */
it("restores server files over the stale file list in a leftover draft", async () => {
  sessionStorage.setItem("courseTemplateEditorDraft:test:env-1", JSON.stringify({ ...initial, id: "env-1", name: "Unsaved draft", files: [] }));
  mocks.get.mockResolvedValue({ ...initial, id: "env-1", status: "draft", version: 1, files: [doc("f1", "guide.pdf")] });
  await renderExisting();
  await flush();
  expect(host.querySelector("input").value).toBe("Unsaved draft");
  expect(host.textContent).toContain("guide.pdf");
});

it("keeps a file uploaded while an autosave is running when the autosave returns the old file list", async () => {
  let resolveSave;
  mocks.get.mockResolvedValue({ ...initial, id: "env-1", status: "draft", version: 1, files: [] });
  mocks.saveDraft.mockImplementationOnce(() => new Promise((resolve) => { resolveSave = resolve; }));
  mocks.uploadFile.mockReset().mockResolvedValueOnce({ files: [doc("f1", "guide.pdf")] });
  await renderExisting();
  await flush();
  const name = host.querySelector("input");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, "Local edit");
    name.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 750)); });
  expect(mocks.saveDraft).toHaveBeenCalledTimes(1);
  await dropDocs([new File(["a"], "guide.pdf")]);
  await flush();
  expect(host.textContent).toContain("guide.pdf");
  /* 自動儲存送出時還沒有這份文件，回應帶回上傳前的空清單，不能把文件從畫面蓋掉 */
  await act(async () => { resolveSave({ id: "env-1", version: 2, files: [] }); });
  await flush();
  expect(host.textContent).toContain("guide.pdf");
});

/* 已發布環境的基本資訊只在本地改：未按儲存就返回要先確認，側欄與重整也走同一守衛 */
it("asks before leaving a published environment with unsaved basic-info edits", async () => {
  await renderPublished();
  expect(mocks.guard.last).toBe(false);
  const name = host.querySelector("input");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, "Renamed");
    name.dispatchEvent(new Event("input", { bubbles: true }));
  });
  expect(mocks.guard.last).toBe(true);
  mocks.confirmLeave.mockResolvedValueOnce(false);
  const backBtn = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.backBtn"));
  await act(async () => backBtn.click());
  await flush();
  expect(mocks.confirmLeave).toHaveBeenCalled();
  expect(host.querySelector("input").value).toBe("Renamed");
  expect(mocks.saveBasics).not.toHaveBeenCalled();
});

/* 發布過程中離開頁面：flush 完成後不能讀到已卸載的 autosave，也不能把人導回來 */
it("does not publish or report a TypeError when leaving during the publish flush", async () => {
  let resolveSave;
  mocks.saveDraft.mockImplementationOnce(() => new Promise((resolve) => { resolveSave = resolve; }));
  await renderNew(initial);
  await flush();
  const publish = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.publishLabel"));
  await act(async () => publish.click());
  await flush();
  expect(mocks.saveDraft).toHaveBeenCalledTimes(1);
  await act(async () => root.unmount());
  await act(async () => resolveSave({ ...initial, id: "env-1", version: 1 }));
  await flush();
  expect(mocks.publish).not.toHaveBeenCalled();
  expect(mocks.toast.error).not.toHaveBeenCalledWith(expect.stringContaining("Cannot read properties of null"));
});

it("does not pull the user back or toast when leaving while a publish request is in flight", async () => {
  let resolvePublish;
  mocks.publish.mockImplementationOnce(() => new Promise((resolve) => { resolvePublish = resolve; }));
  function LeaveToElsewhere() {
    const navigate = useNavigate();
    return <button type="button" onClick={() => navigate("/elsewhere")}>Leave to elsewhere</button>;
  }
  sessionStorage.setItem("courseTemplateEditorDraft:test:new", JSON.stringify(initial));
  /* gcTime 要留著：卸載後才能查到發布回來寫進快取的那份 */
  const queryClient = createQueryClient({ queries: { retry: false, staleTime: 0, gcTime: 60_000, refetchInterval: false, refetchOnWindowFocus: false } });
  await act(async () => {
    root.render(withQueryClient(<MemoryRouter initialEntries={["/course-template-management/new?tab=machines&returnTo=/done"]}>
      <LeaveToElsewhere />
      <Routes>
        <Route path="/course-template-management/new" element={<CourseTemplateEditorPage />} />
        <Route path="/done" element={<p>Published</p>} />
        <Route path="/elsewhere" element={<p>Elsewhere</p>} />
      </Routes>
    </MemoryRouter>, queryClient));
  });
  await flush();
  const publish = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.publishLabel"));
  await act(async () => publish.click());
  await flush();
  expect(mocks.publish).toHaveBeenCalledTimes(1);
  const leave = [...host.querySelectorAll("button")].find((button) => button.textContent === "Leave to elsewhere");
  await act(async () => leave.click());
  await flush();
  expect(host.textContent).toContain("Elsewhere");
  await act(async () => { resolvePublish({ ...initial, id: "env-1", status: "published" }); });
  await flush();
  await flush();
  expect(host.textContent).toContain("Elsewhere");
  expect(host.textContent).not.toContain("Published");
  expect(mocks.toast.success).not.toHaveBeenCalled();
  expect(mocks.toast.error).not.toHaveBeenCalled();
  /* 離開時發布仍成功：快取要跟著更新，免得清單一直顯示草稿 */
  expect(queryClient.getQueryData(courseEnvironmentKeys.detail("env-1"))?.status).toBe("published");
});

it("reports a publish failure even when leaving while the publish request is in flight", async () => {
  let rejectPublish;
  mocks.publish.mockImplementationOnce(() => new Promise((_resolve, reject) => { rejectPublish = reject; }));
  function LeaveToElsewhere() {
    const navigate = useNavigate();
    return <button type="button" onClick={() => navigate("/elsewhere")}>Leave to elsewhere</button>;
  }
  sessionStorage.setItem("courseTemplateEditorDraft:test:new", JSON.stringify(initial));
  await act(async () => {
    root.render(withQueryClient(<MemoryRouter initialEntries={["/course-template-management/new?tab=machines&returnTo=/done"]}>
      <LeaveToElsewhere />
      <Routes>
        <Route path="/course-template-management/new" element={<CourseTemplateEditorPage />} />
        <Route path="/done" element={<p>Published</p>} />
        <Route path="/elsewhere" element={<p>Elsewhere</p>} />
      </Routes>
    </MemoryRouter>));
  });
  await flush();
  const publish = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.publishLabel"));
  await act(async () => publish.click());
  await flush();
  expect(mocks.publish).toHaveBeenCalledTimes(1);
  const leave = [...host.querySelectorAll("button")].find((button) => button.textContent === "Leave to elsewhere");
  await act(async () => leave.click());
  await flush();
  expect(host.textContent).toContain("Elsewhere");
  await act(async () => { rejectPublish(new Error("boom")); });
  await flush();
  expect(mocks.toast.error).toHaveBeenCalledWith("boom");
  expect(host.textContent).toContain("Elsewhere");
  expect(host.textContent).not.toContain("Published");
});

/* 後端上限 255／2000：欄位先擋，舊草稿超長時送出前也要擋下來並指出是哪一欄 */
it("limits the environment name and description fields to the backend maximums", async () => {
  await renderPublished();
  expect(host.querySelector("input").getAttribute("maxLength")).toBe("255");
  expect(host.querySelector("textarea").getAttribute("maxLength")).toBe("2000");
});

it("refuses to publish when the description is too long", async () => {
  await renderNew({ ...initial, description: "x".repeat(2001) });
  await flush();
  const publish = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.publishLabel"));
  await act(async () => publish.click());
  await flush();
  expect(mocks.confirm).not.toHaveBeenCalled();
  expect(mocks.publish).not.toHaveBeenCalled();
  expect(host.querySelector("textarea").getAttribute("aria-invalid")).toBe("true");
  expect(host.textContent).toContain("CourseTemplateEditorPage.descriptionTooLongError");
});

it("refuses to save basics when the name is too long", async () => {
  await renderPublished();
  const name = host.querySelector("input");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(name, "x".repeat(256));
    name.dispatchEvent(new Event("input", { bubbles: true }));
  });
  const save = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("CourseTemplateEditorPage.saveBasicsBtn"));
  await act(async () => save.click());
  await flush();
  expect(mocks.saveBasics).not.toHaveBeenCalled();
  expect(host.textContent).toContain("CourseTemplateEditorPage.nameTooLongError");
});
