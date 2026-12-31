// @vitest-environment happy-dom
/**
 * 總覽分頁：狀態徽章、未登記機器的憑證說明、即時用量的新鮮度與補抓。
 * 用真的 i18n（Vitest 固定 zh-TW），假資料照後端 ResourcePublic／CurrentStatsResponse。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { resources, toastApi } = vi.hoisted(() => ({
  resources: {
    get: vi.fn(),
    getCurrentStats: vi.fn(),
    getSshKey: vi.fn(),
    getTemplateManual: vi.fn(),
    downloadTemplateManual: vi.fn(),
  },
  toastApi: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock("../../../../services/resources", () => ({ ResourcesService: resources }));
vi.mock("../../../../services/api", () => ({
  downloadBlob: vi.fn(),
  isNotFound: (error) => error?.status === 404,
}));
vi.mock("../../../../hooks/useToast", () => ({ useToast: () => toastApi }));
vi.mock("../../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: null }) }));

import "../../../../i18n";
import OverviewTab from "./OverviewTab";
import ov from "./OverviewTab.module.scss";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";
import { resourceDetailKeys } from "../../../../queries/resourceDetail";

const GB = 1024 ** 3;

const baseResource = {
  vmid: 105,
  name: "lab-vm",
  status: "stopped",
  type: "qemu",
  node: "pve-a",
  access_role: "owner",
  created_at: "2026-01-01T00:00:00Z",
  maxcpu: 4,
  maxmem: 4 * GB,
  cpu: null,
  mem: null,
  uptime: null,
  ip_address: null,
  public_urls: [],
  ssh_public_key: null,
};

const stoppedStats = {
  cpu: 0, maxcpu: 4, mem: 0, maxmem: 4 * GB, disk: 0, maxdisk: 20 * GB,
  netin: 0, netout: 0, uptime: 0, status: "stopped",
};

let host, root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function render(resourceOverrides = {}, client = createTestQueryClient()) {
  resources.get.mockResolvedValue({ ...baseResource, ...resourceOverrides });
  await act(async () => root.render(withQueryClient(<OverviewTab vmid={105} />, client)));
  await flush();
  await flush();
  return client;
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  resources.getSshKey.mockResolvedValue({
    vmid: 105, login_username: "ubuntu", ssh_public_key: null, ssh_private_key: null,
    login_password: null, login_password_custom: false, login_password_pending: false,
    uses_template_credentials: false,
  });
  resources.getTemplateManual.mockResolvedValue({ count: 0, data: [] });
  resources.getCurrentStats.mockResolvedValue(stoppedStats);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  vi.useRealTimers();
  await act(async () => root.unmount());
  host.remove();
});

describe("指標格容器", () => {
  it("kpiGrid 的父元素是 kpiGridWrap，容器查詢才有祖先可量", async () => {
    await render();

    const grid = [...host.querySelectorAll("div")].find((el) =>
      el.className.split(" ").includes(ov.kpiGrid),
    );
    expect(grid).not.toBeUndefined();
    expect(grid.parentElement.className.split(" ")).toContain(ov.kpiGridWrap);
  });
});

describe("狀態徽章", () => {
  it("開機中顯示翻譯過的文字，而不是原始代碼", async () => {
    await render({ status: "starting" });
    expect(host.textContent).toContain("開機中");
    expect(host.textContent).not.toContain("starting");
  });

  it("狀態未知顯示翻譯過的文字，而不是原始代碼", async () => {
    await render({ status: "unknown" });
    expect(host.textContent).toContain("狀態未知");
    expect(host.textContent).not.toContain("unknown");
  });

  it("未知的狀態值也顯示通用的狀態未知", async () => {
    await render({ status: "suspended" });
    expect(host.textContent).toContain("狀態未知");
    expect(host.textContent).not.toContain("suspended");
  });
});

describe("連線與憑證", () => {
  it("沒有登記在平台的機器不抓憑證，改顯示沒有代管憑證的說明", async () => {
    await render({ access_role: "admin", created_at: null });

    expect(resources.getSshKey).not.toHaveBeenCalled();
    expect(host.textContent).toContain("這台機器沒有登記在平台，所以沒有代管的憑證。");
    expect(host.textContent).not.toContain("發生錯誤");
  });

  it("管理員看有登記在平台的機器照樣抓憑證", async () => {
    await render({ access_role: "admin" });

    expect(resources.getSshKey).toHaveBeenCalled();
    expect(host.textContent).toContain("ubuntu");
  });
});

describe("到期截止時刻", () => {
  it("到期日當天台北 07:00 顯示 08:00 截止，10:00 顯示已到期", async () => {
    const originalTz = process.env.TZ;
    process.env.TZ = "Asia/Taipei";
    vi.useFakeTimers();
    try {
      const flushFake = async () => {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
          for (let i = 0; i < 5; i += 1) await Promise.resolve();
        });
      };
      const renderAt = async (instant) => {
        vi.setSystemTime(new Date(instant));
        resources.get.mockResolvedValue({ ...baseResource, expiry_date: "2026-12-20" });
        await act(async () => root.render(withQueryClient(<OverviewTab vmid={105} />, createTestQueryClient())));
        await flushFake();
        await flushFake();
      };

      await renderAt("2026-12-19T23:00:00Z"); // 台北 12/20 07:00
      expect(host.textContent).toContain("今天到期");
      expect(host.textContent).toContain("08:00 截止");

      await renderAt("2026-12-20T02:00:00Z"); // 台北 12/20 10:00
      expect(host.textContent).toContain("已到期");
      expect(host.textContent).not.toContain("08:00 截止");
    } finally {
      if (originalTz === undefined) delete process.env.TZ;
      else process.env.TZ = originalTz;
      vi.useRealTimers();
    }
  });
});

describe("即時用量", () => {
  it("狀態已是執行中但即時讀數還停在關機時，用詳情的數值而不是舊的 0", async () => {
    resources.getCurrentStats.mockResolvedValue(stoppedStats);
    await render({
      status: "running", cpu: 0.5, mem: 2 * GB, maxmem: 4 * GB, uptime: 3600,
    });

    expect(host.textContent).toContain("目前使用 50%");
    expect(host.textContent).not.toContain("目前使用 0%");
    expect(host.textContent).toContain("1 小時 0 分");
    expect(host.textContent).not.toContain("機器未運行");
  });

  it("狀態由關機變成執行中時立即補抓即時用量，不等下一個輪詢間隔", async () => {
    resources.getCurrentStats
      .mockResolvedValueOnce(stoppedStats)
      .mockResolvedValue({
        ...stoppedStats, cpu: 0.25, mem: GB, uptime: 60, status: "running",
      });
    const client = await render();
    expect(resources.getCurrentStats).toHaveBeenCalledTimes(1);

    await act(async () => {
      client.setQueryData(resourceDetailKeys.detail(105), {
        ...baseResource, status: "running", cpu: 0.5, mem: 2 * GB, uptime: 3600,
      });
    });
    await flush();

    expect(resources.getCurrentStats.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("關機時第一次抓即時用量失敗，拿到資料前繼續重試，磁碟容量補回來", async () => {
    vi.useFakeTimers();
    resources.getCurrentStats
      .mockRejectedValueOnce(new Error("boom"))
      .mockResolvedValue(stoppedStats);
    resources.get.mockResolvedValue({ ...baseResource });
    resources.getSshKey.mockResolvedValue({
      vmid: 105, login_username: "ubuntu", ssh_public_key: null, ssh_private_key: null,
      login_password: null, login_password_custom: false, login_password_pending: false,
      uses_template_credentials: false,
    });
    resources.getTemplateManual.mockResolvedValue({ count: 0, data: [] });

    const flushFake = async () => {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
        for (let i = 0; i < 5; i += 1) await Promise.resolve();
      });
    };

    await act(async () => root.render(withQueryClient(<OverviewTab vmid={105} />, createTestQueryClient())));
    await flushFake();
    await flushFake();

    expect(host.textContent).toContain("未回報用量");

    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    await flushFake();
    await flushFake();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(100);
    });
    expect(resources.getCurrentStats.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(host.textContent).toContain("20");
    expect(host.textContent).toContain("已配置");
  });
});
