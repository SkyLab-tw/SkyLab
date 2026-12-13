// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { withQueryClient } from "../../../queries/testing";
import CourseTemplateEditorPage from "./CourseTemplateEditorPage";

const mocks = vi.hoisted(() => ({
  saveDraft: vi.fn(), publish: vi.fn(), get: vi.fn(), saveBasics: vi.fn(), uploadFile: vi.fn(), removeFile: vi.fn(), confirm: vi.fn(), downloadFile: vi.fn(), downloadBlob: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
  t: (key) => key,
}));
vi.mock("../../../services/courseEnvironments", () => ({
  courseNodeHasUsableSource: () => true,
  CourseEnvironmentsService: { saveDraft: mocks.saveDraft, publish: mocks.publish, get: mocks.get, saveBasics: mocks.saveBasics, uploadFile: mocks.uploadFile, removeFile: mocks.removeFile, downloadFile: mocks.downloadFile },
}));
vi.mock("../../../services/templates", () => ({ TemplatesService: { list: async () => [] } }));
vi.mock("../../../services/api", () => ({ apiGet: async () => [], downloadBlob: mocks.downloadBlob }));
vi.mock("../../../services/reverseProxy", () => ({ ReverseProxyService: { setupContext: async () => ({ enabled: false, zones: [] }), checkDomainAvailability: async () => ({ available: true }) } }));
vi.mock("../../../services/firewall", () => ({ getTopology: async () => ({ nodes: [] }), createConnection: vi.fn(), createVmRule: vi.fn(), publishService: vi.fn(), replacePublishedService: vi.fn() }));
vi.mock("../../../services/auth", () => ({ AuthStorage: { getSnapshot: () => ({ sessionId: "test" }) } }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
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
  sessionStorage.clear();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
  mocks.confirm.mockResolvedValue(true);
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
  expect(host.textContent).not.toContain("CourseTemplateEditorPage.saveDraftBtn");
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
