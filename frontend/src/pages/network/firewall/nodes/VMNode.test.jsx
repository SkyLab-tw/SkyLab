// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { ReactFlowProvider } from "@xyflow/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import VMNode from "./VMNode";

vi.mock("react-i18next", async (importOriginal) => ({
  ...(await importOriginal()),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));

let host;
let root;

async function renderNode(data) {
  await act(async () => {
    root.render(
      <ReactFlowProvider>
        <VMNode data={data} selected={false} />
      </ReactFlowProvider>,
    );
  });
  /* 來源徽章的 span 也帶 title，標題 span 的 title 一律含完整主機名，用它定位 */
  const titleSpan = [...host.querySelectorAll("span[title]")].find((el) =>
    el.getAttribute("title").includes(data.name),
  );
  return { text: titleSpan.textContent, hint: titleSpan.getAttribute("title") };
}

const teacherData = (name, extra = {}) => ({
  name,
  status: "running",
  ip_address: "10.0.0.10",
  firewall_enabled: true,
  machine_kind: "teaching_class",
  class_relation: "teacher",
  teaching_class_name: "資二甲",
  owner_name: "王小明",
  ...extra,
});

describe("VMNode 老師視角標題", () => {
  beforeEach(async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  it("同一位學生在多節點環境裡，標題接上主機名尾段分得出哪台，辨識段在姓名之前", async () => {
    const web = await renderNode(teacherData("cls-973465c8-1-1"));
    expect(web.text).toBe("1-1 · 王小明");
    expect(web.hint).toBe("王小明 · cls-973465c8-1-1");

    const db = await renderNode(teacherData("cls-973465c8-2-1"));
    expect(db.text).toBe("2-1 · 王小明");
    expect(db.hint).toBe("王小明 · cls-973465c8-2-1");
    expect(db.text).not.toBe(web.text);
  });

  it("補加與重試的主機名中間多了隨機段，尾段仍取節點序號加成員序號", async () => {
    const lateJoin = await renderNode(teacherData("cls-973465c8-2-j1a2b3c4d-1"));
    expect(lateJoin.text).toBe("2-1 · 王小明");
    expect(lateJoin.hint).toBe("王小明 · cls-973465c8-2-j1a2b3c4d-1");

    const retry = await renderNode(teacherData("cls-973465c8-2-r1a2b3c4d-1"));
    expect(retry.text).toBe("2-1 · 王小明");
    expect(retry.hint).toBe("王小明 · cls-973465c8-2-r1a2b3c4d-1");
  });

  it("姓名較長或用 email 當名稱時，兩台的開頭文字仍不同", async () => {
    const johnWeb = await renderNode(teacherData("cls-973465c8-1-1", { owner_name: "John Smith" }));
    const johnDb = await renderNode(teacherData("cls-973465c8-2-1", { owner_name: "John Smith" }));
    expect(johnWeb.text).toBe("1-1 · John Smith");
    expect(johnDb.text).toBe("2-1 · John Smith");

    const emailWeb = await renderNode(
      teacherData("cls-973465c8-1-1", { owner_name: "s11156001@ntub.edu.tw" }),
    );
    const emailDb = await renderNode(
      teacherData("cls-973465c8-2-1", { owner_name: "s11156001@ntub.edu.tw" }),
    );
    expect(emailWeb.text).toBe("1-1 · s11156001@ntub.edu.tw");
    expect(emailDb.text).toBe("2-1 · s11156001@ntub.edu.tw");
    expect(emailWeb.text.slice(0, 3)).not.toBe(emailDb.text.slice(0, 3));
  });

  it("防火牆狀態不明時標題仍以節點序號開頭", async () => {
    const { text, hint } = await renderNode(
      teacherData("cls-973465c8-2-1", { firewall_read_failed: true }),
    );
    expect(text).toBe("2-1 · 王小明");
    expect(hint).toBe("王小明 · cls-973465c8-2-1");
  });

  it("主機名沒有分段時退回只寫學生名，滑過仍看得到完整主機名", async () => {
    const { text, hint } = await renderNode(teacherData("webserver"));
    expect(text).toBe("王小明");
    expect(hint).toBe("王小明 · webserver");
  });

  it("學生視角（沒有擁有者名）標題仍是主機名本身", async () => {
    const { text, hint } = await renderNode(
      teacherData("cls-973465c8-2-1", { owner_name: undefined, class_relation: "student" }),
    );
    expect(text).toBe("cls-973465c8-2-1");
    expect(hint).toBe("cls-973465c8-2-1");
  });

  it("自己的機器標題是主機名本身", async () => {
    const { text, hint } = await renderNode({
      name: "my-vm-1",
      status: "running",
      ip_address: "10.0.0.20",
      firewall_enabled: false,
      machine_kind: "personal",
    });
    expect(text).toBe("my-vm-1");
    expect(hint).toBe("my-vm-1");
  });
});

async function renderRaw(data) {
  await act(async () => {
    root.render(
      <ReactFlowProvider>
        <VMNode data={data} selected={false} />
      </ReactFlowProvider>,
    );
  });
  return host;
}

const iconNames = (hostEl) =>
  [...hostEl.querySelectorAll(".material-icons-outlined, .material-icons")].map((el) => el.textContent);

describe("VMNode 防火牆讀取失敗", () => {
  beforeEach(async () => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });

  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });

  it("讀取失敗時顯示狀態不明，不論 firewall_enabled 是什麼都不畫成關閉或啟用", async () => {
    for (const firewall_enabled of [false, true]) {
      const rendered = await renderRaw({
        name: "my-vm-1",
        status: "running",
        ip_address: "10.0.0.20",
        firewall_enabled,
        firewall_read_failed: true,
        machine_kind: "personal",
      });
      expect(iconNames(rendered)).toContain("help");
      expect(iconNames(rendered)).not.toContain("shield");
      expect(iconNames(rendered)).not.toContain("security");
      const chip = [...rendered.querySelectorAll("span[title]")].find(
        (el) => el.getAttribute("title") === "VMNode.firewallUnknownHint",
      );
      expect(chip).toBeTruthy();
      expect(chip.textContent).toContain("VMNode.firewallUnknown");
    }
  });

  it("讀取成功時照 firewall_enabled 顯示啟用或關閉圖示，不顯示狀態不明", async () => {
    const enabled = await renderRaw({
      name: "my-vm-1",
      status: "running",
      firewall_enabled: true,
      firewall_read_failed: false,
      machine_kind: "personal",
    });
    expect(iconNames(enabled)).toContain("security");
    expect(enabled.textContent).not.toContain("VMNode.firewallUnknown");

    const disabled = await renderRaw({
      name: "my-vm-2",
      status: "running",
      firewall_enabled: false,
      machine_kind: "personal",
    });
    expect(iconNames(disabled)).toContain("shield");
    expect(disabled.textContent).not.toContain("VMNode.firewallUnknown");
  });
});
