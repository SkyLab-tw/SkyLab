// @vitest-environment happy-dom
/**
 * 導覽示範頁：六個分頁都要畫得出來、版面照正式分頁（工具列按鈕、表格、進階設定卡片順序），
 * 而且整頁不打任何後端。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import ResourceDetailGuideDemo from "./ResourceDetailGuideDemo";
import ov from "./OverviewTab.module.scss";

const { chartCalls } = vi.hoisted(() => ({ chartCalls: [] }));

vi.mock("../../../../components/RrdChart/RrdChart", () => ({
  default: (props) => {
    chartCalls.push(props);
    return <div data-chart={props.series[0].key}>{props.unit}</div>;
  },
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));

vi.mock("../../../../contexts/ThemeContext", async (importOriginal) => ({
  ...await importOriginal(),
  useTheme: () => ({ theme: "light" }),
}));

let host, root, toolbar, fetchSpy;

async function render(tab, props = {}) {
  await act(async () => root.render(<ResourceDetailGuideDemo tab={tab} toolbar={toolbar} {...props} />));
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  chartCalls.length = 0;
  fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(() => Promise.reject(new Error("no network in demo")));
  host = document.createElement("div");
  toolbar = document.createElement("div");
  document.body.append(host, toolbar);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  toolbar.remove();
  fetchSpy.mockRestore();
});

describe("ResourceDetailGuideDemo", () => {
  test.each(["overview", "screen", "monitoring", "specifications", "snapshots", "auditLogs", "advanced"])(
    "%s 分頁畫得出來且不打後端",
    async (tab) => {
      await render(tab);
      expect(host.textContent).not.toBe("");
      expect(fetchSpy).not.toHaveBeenCalled();
    },
  );

  test("總覽的 kpiGrid 父元素是 kpiGridWrap，容器查詢才有祖先可量", async () => {
    await render("overview");

    const grid = [...host.querySelectorAll("div")].find((el) =>
      el.className.split(" ").includes(ov.kpiGrid),
    );
    expect(grid).not.toBeUndefined();
    expect(grid.parentElement.className.split(" ")).toContain(ov.kpiGridWrap);
  });

  test("沒有 Clipboard API 時複製仍走舊式複製並顯示已複製", async () => {
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    let copiedValue;
    document.execCommand = vi.fn((command) => {
      expect(command).toBe("copy");
      copiedValue = document.querySelector("textarea")?.value;
      return true;
    });
    try {
      await render("overview");
      const button = [...host.querySelectorAll("button")].find(
        (b) => b.textContent.includes("OverviewTab.copy"),
      );
      expect(button).not.toBeUndefined();
      await act(async () => button.click());
      expect(document.execCommand).toHaveBeenCalledWith("copy");
      expect(copiedValue).toBe("10.20.0.24");
      expect(document.querySelector("textarea")).toBeNull();
      expect(button.textContent).toContain("OverviewTab.copied");
    } finally {
      delete document.execCommand;
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else delete navigator.clipboard;
    }
  });

  test("畫面分頁是一張示範用的終端畫面，不會真的連線", async () => {
    const sockets = vi.fn();
    vi.stubGlobal("WebSocket", sockets);
    try {
      await render("screen");
      expect(host.textContent).toContain("ResourceDetailPage.guideDemoScreenNote");
      /* 示範頁不是進階設定的卡片（分頁對不上時的預設畫面） */
      expect(host.querySelector('[data-guide="resource-setting-lifecycle"]')).toBeNull();
      expect(sockets).not.toHaveBeenCalled();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  test("監控網路趨勢的單位標成 KB/s（每秒速率，不是累計量）", async () => {
    await render("monitoring");
    const networkButton = [...host.querySelectorAll("button")].find(
      (b) => b.textContent.trim() === "MonitoringTab.network",
    );
    await act(async () => networkButton.click());
    const networkChart = [...chartCalls].reverse().find((c) => c.series[0].key === "netin");
    expect(networkChart.unit).toBe("KB/s");
    expect(networkChart.yAxisWidth).toBe(64);
    expect(networkChart.data[0].netin).toBe(120);
    expect(networkChart.data[0].netout).toBe(55);
  });

  test("監控與快照的控制項放進分頁列右側的工具槽，換分頁就收掉", async () => {
    await render("monitoring");
    expect(toolbar.textContent).toContain("MonitoringTab.timeframeHour");

    await render("snapshots");
    expect(toolbar.textContent).toContain("SnapshotsTab.oneClickReset");
    expect(toolbar.textContent).toContain("SnapshotsTab.createSnapshot");

    await render("specifications");
    expect(toolbar.textContent).toBe("");
  });

  test("示範頁有顯卡卡片且不發請求", async () => {
    await render("specifications");
    const card = host.querySelector('[data-guide="resource-spec-gpu"]');
    expect(card).not.toBeNull();
    /* 照正式卡片「一般使用者、機器掛著一張顯卡」的樣子：目前、選單、原因、送出、驅動提醒 */
    expect(card.querySelector("h2").textContent).toBe("GpuCard.title");
    for (const key of ["GpuCard.current", "GpuCard.selectLabel", "GpuCard.reasonLabel", "GpuCard.reasonHint", "GpuCard.submit", "GpuCard.driverNotice"]) {
      expect(card.textContent, key).toContain(key);
    }
    expect(card.querySelector("select#demo-spec-gpu-gpu")).not.toBeNull();
    /* 卡片裡不另外放導覽錨點；排在規格卡片之後、審核流程之前（同正式分頁） */
    expect(card.querySelectorAll("[data-guide]")).toHaveLength(0);
    expect(host.querySelectorAll("[data-guide]")).toHaveLength(1);
    const titles = [...host.querySelectorAll("h2")].map((h) => h.textContent);
    expect(titles).toEqual(["GpuCard.title", "SpecificationsTab.reviewProcessTitle"]);
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  test("示範頁的顯卡選到別的節點的卡時說明會搬移，送出也不打後端", async () => {
    await render("specifications");
    const card = host.querySelector('[data-guide="resource-spec-gpu"]');
    expect(card.textContent).not.toContain("GpuCard.moveNotice");
    const select = card.querySelector("select#demo-spec-gpu-gpu");
    /* 示範資料裡在另一個節點的那張 */
    await act(async () => {
      select.value = "rtx-4090";
      select.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(card.textContent).toContain("GpuCard.moveNotice");
    const submit = [...card.querySelectorAll("button")].find((b) => b.textContent === "GpuCard.submit");
    await act(async () => submit.click());
    expect(fetchSpy).not.toHaveBeenCalled();
  });

  test("快照：受保護的初始快照只能還原，一般快照多一顆刪除", async () => {
    await render("snapshots");
    const rows = [...host.querySelectorAll("tbody tr")];
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain("SnapshotsTab.protected");
    expect(rows[0].textContent).not.toContain("SnapshotsTab.delete");
    expect(rows[1].textContent).toContain("SnapshotsTab.delete");
  });

  test("操作紀錄的動作顯示翻譯文字，不是原始代碼", async () => {
    await render("auditLogs");
    expect(host.querySelectorAll("tbody tr")).toHaveLength(4);
    expect(host.textContent).toContain("AuditLogsTab.action.resource_start");
  });

  test("進階設定的卡片與正式頁同序：生命週期、防火牆、開機選項、登入憑證、共享與轉移", async () => {
    const onShowOverview = vi.fn();
    await render("advanced", { onShowOverview });
    const guides = [...host.querySelectorAll("[data-guide]")].map((el) => el.dataset.guide);
    expect(guides).toEqual([
      "resource-setting-lifecycle",
      "resource-setting-firewall",
      "resource-setting-boot",
      "resource-setting-credentials",
      "resource-setting-sharing",
    ]);

    const link = [...host.querySelectorAll("button")].find((b) => b.textContent === "CredentialsCard.passwordWhere");
    await act(async () => link.click());
    expect(onShowOverview).toHaveBeenCalledTimes(1);
  });

  describe("示範表格跟正式分頁一樣收欄、改卡片（樣式規範表格規則四）", () => {
    /* happy-dom 沒有版面：表格區（.tableFit）的寬度由測試指定 */
    let tableWidth;
    const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
    beforeEach(() => {
      tableWidth = 0;
      Object.defineProperty(HTMLElement.prototype, "clientWidth", {
        configurable: true,
        get() { return String(this.className).includes("tableFit") ? tableWidth : 0; },
      });
    });
    afterEach(() => {
      if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
    });
    const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);

    test("快照：開著 AI 助手時只剩名稱與操作；手機寬度是卡片", async () => {
      tableWidth = 552;
      await render("snapshots");
      expect(headers()).toEqual(["SnapshotsTab.colName", "SnapshotsTab.colActions"]);
      expect(host.querySelector("table").dataset.layout).toBeUndefined();
      expect(host.querySelector("tbody tr").cells[0].querySelectorAll('[class*="foldedLine"]')).toHaveLength(2);

      await act(async () => root.unmount());
      root = createRoot(host);
      tableWidth = 310;
      await render("snapshots");
      expect(host.querySelector("table").dataset.layout).toBe("cards");
    });

    test("操作紀錄：手機寬度是卡片，時間欄畫出動作徽章與詳細", async () => {
      tableWidth = 310;
      await render("auditLogs");
      expect(host.querySelector("table").dataset.layout).toBe("cards");
      const [main, details] = host.querySelector("tbody tr").cells;
      expect(main.querySelector('[class*="badge"]')).not.toBeNull();
      expect(details.childNodes).toHaveLength(0);
    });

    test("防火牆規則：筆電寬度備註欄換行顯示全文，不用截斷的 detailCell", async () => {
      tableWidth = 897;
      await render("advanced");
      const card = host.querySelector('[data-guide="resource-setting-firewall"]');
      expect(card.querySelector("table").dataset.layout).toBeUndefined();
      const rows = [...card.querySelectorAll("tbody tr")];
      expect(rows).toHaveLength(3);
      /* 一般備註用換行的文字樣式，內容不變 */
      const userNote = rows[0].cells[6];
      expect(userNote.className).toContain("noteCell");
      expect(userNote.className).not.toContain("detailCell");
      expect(userNote.textContent).toBe("SSH");
      expect(userNote.querySelector("[class*='noteText']")).not.toBeNull();
      /* 鎖定規則用換行的提示樣式：鎖頭與文字在同一列 */
      const managedNote = rows[2].cells[6];
      expect(managedNote.className).toContain("noteCell");
      expect(managedNote.className).not.toContain("detailCell");
      expect(managedNote.textContent).toContain("FirewallCard.managedByService");
      expect(managedNote.querySelector("[class*='noteHint']")).not.toBeNull();
      expect(managedNote.querySelector("[class*='noteHintText']")).not.toBeNull();
    });

    test("防火牆規則：手機寬度是卡片，啟用開關照樣能切換，導覽錨點還在", async () => {
      tableWidth = 278;
      await render("advanced");
      const card = host.querySelector('[data-guide="resource-setting-firewall"]');
      expect(card.querySelector("table").dataset.layout).toBe("cards");
      const row = card.querySelector("tbody tr");
      expect(row.textContent).toContain("FirewallCard.peerSource");
      const toggle = row.querySelector('[role="switch"]');
      expect(toggle.getAttribute("aria-checked")).toBe("true");
      await act(async () => toggle.click());
      expect(row.querySelector('[role="switch"]').getAttribute("aria-checked")).toBe("false");
      expect(row.textContent).toContain("FirewallCard.ruleDisabled");
    });
  });
});
