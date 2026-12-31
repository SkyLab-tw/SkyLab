// @vitest-environment happy-dom
/*
 * 「用自己的 WireGuard 連線」對話框：
 * 還沒有設定檔時產生並下載（私鑰只進檔案、送出去的只有公鑰），不能產生金鑰的瀏覽器改貼公鑰；
 * 有設定檔之後啟用、延長、中斷、重新產生、移除。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const { service, toastApi, i18n, keygen, download, confirmApi } = vi.hoisted(() => ({
  /* 參數接在 key 後面，測試才看得到插進去的值 */
  i18n: {
    t: (key, params) => (params ? `${key}(${Object.values(params).join(",")})` : key),
    i18n: { language: "zh-TW" },
  },
  service: {
    getManualConfig: vi.fn(),
    registerManualConfig: vi.fn(),
    activateManualConfig: vi.fn(),
    deactivateManualConfig: vi.fn(),
    removeManualConfig: vi.fn(),
  },
  toastApi: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  keygen: vi.fn(),
  download: vi.fn(),
  confirmApi: vi.fn(),
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("../../../services/wireguard", () => ({ WireGuardService: service }));
vi.mock("../../../services/api", async (original) => ({ ...await original(), downloadBlob: download }));
vi.mock("../../../utils/wireguardConfig", async (original) => ({
  ...await original(),
  generateWireGuardKeyPair: keygen,
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toastApi }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => confirmApi }));

import WireGuardConfigDialog from "./WireGuardConfigDialog";
import { withQueryClient } from "../../../queries/testing";
import { formatShortDateTime } from "../../../utils/formatDate";

const PUBLIC_KEY = "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=";
const PRIVATE_KEY = "AgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgI=";
const EXPIRES_AT = "2026-12-06T15:30:00Z";

const UNCONFIGURED = { configured: false, active: false, session_ttl_seconds: 28800, connections: [] };
const IDLE = {
  configured: true,
  active: false,
  interface_address: "10.250.0.2/32",
  expires_at: "2026-12-05T01:00:00Z",
  session_ttl_seconds: 28800,
  connections: [],
};
const ACTIVE = {
  ...IDLE,
  active: true,
  expires_at: EXPIRES_AT,
  connections: [
    { vmid: 101, name: "linux", service: "ssh", host: "10.10.1.10", port: 22 },
    { vmid: 102, name: "windows", service: "ssh", host: "10.10.1.11", port: 22 },
    { vmid: 102, name: "windows", service: "rdp", host: "10.10.1.11", port: 3389 },
  ],
};
const CONFIG = {
  interface_address: "10.250.0.2/32",
  gateway_public_key: "CQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQkJCQk=",
  endpoint: "vpn.example.edu:51821",
  allowed_ips: ["10.10.0.0/16"],
  persistent_keepalive: 25,
  expires_in: 28800,
  expires_at: EXPIRES_AT,
  connections: ACTIVE.connections,
};

const K = (name) => `WireGuardConfigDialog.${name}`;

let host;
let root;
let onClose;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function open(...statuses) {
  for (const status of statuses.slice(0, -1)) service.getManualConfig.mockResolvedValueOnce(status);
  service.getManualConfig.mockResolvedValue(statuses.at(-1));
  await act(async () => {
    root.render(withQueryClient(<WireGuardConfigDialog closing={false} onClose={onClose} />));
  });
  await flush();
}

const text = () => document.body.textContent;

function button(label) {
  const found = [...document.body.querySelectorAll("button")].find((el) => el.textContent.includes(label));
  if (!found) throw new Error(`找不到按鈕：${label}`);
  return found;
}

const hasButton = (label) => [...document.body.querySelectorAll("button")].some((el) => el.textContent.includes(label));

async function click(label) {
  await act(async () => { button(label).click(); });
  await flush();
}

async function type(input, value) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
  await act(async () => {
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  onClose = vi.fn();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("沒有設定檔", () => {
  test("先講這是什麼、一次啟用能用多久", async () => {
    await open(UNCONFIGURED);

    expect(text()).toContain(K("intro"));
    expect(text()).toContain(`${K("noteLease")}(${K("hours")}(8))`);
    expect(hasButton(K("generate"))).toBe(true);
  });

  test("啟用時間不是整點時用分鐘講", async () => {
    await open({ ...UNCONFIGURED, session_ttl_seconds: 5400 });

    expect(text()).toContain(`${K("noteLease")}(${K("minutes")}(90))`);
  });

  test("產生時只把公鑰送出去，私鑰寫進下載的檔案、不顯示在畫面上", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockResolvedValue(CONFIG);
    await open(UNCONFIGURED, ACTIVE);

    await click(K("generate"));

    expect(service.registerManualConfig.mock.calls).toEqual([[PUBLIC_KEY]]);
    expect(download).toHaveBeenCalledTimes(1);
    const [blob, filename] = download.mock.calls[0];
    expect(filename).toBe("skylab-manual.conf");
    const file = await blob.text();
    expect(file).toContain(`PrivateKey = ${PRIVATE_KEY}`);
    expect(file).toContain("Address = 10.250.0.2/32");
    expect(file).toContain("Endpoint = vpn.example.edu:51821");
    expect(text()).not.toContain(PRIVATE_KEY);
    expect(text()).toContain(K("freshDownloadedTitle"));
    expect(text()).toContain(K("statusActive"));
  });

  test("剛產生的設定檔在對話框關掉前可以再下載一次", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockResolvedValue(CONFIG);
    await open(UNCONFIGURED, ACTIVE);
    await click(K("generate"));

    await click(K("downloadAgain"));

    expect(download).toHaveBeenCalledTimes(2);
    expect(await download.mock.calls[1][0].text()).toBe(await download.mock.calls[0][0].text());
    expect(service.registerManualConfig).toHaveBeenCalledTimes(1);
  });

  test("瀏覽器不能產生金鑰時改成貼上自己的公鑰", async () => {
    keygen.mockRejectedValue(Object.assign(new Error("unsupported"), { code: "unsupported" }));
    await open(UNCONFIGURED);

    await click(K("generate"));

    expect(service.registerManualConfig).not.toHaveBeenCalled();
    expect(text()).toContain(K("keygenUnsupported"));
    expect(document.body.querySelector("#wg-public-key")).not.toBeNull();
  });

  test("貼上的不是公鑰就標出來，不送出", async () => {
    await open(UNCONFIGURED);
    await click(K("modeOwn"));
    await type(document.body.querySelector("#wg-public-key"), "not-a-key");

    await click(K("submitOwn"));

    expect(service.registerManualConfig).not.toHaveBeenCalled();
    expect(text()).toContain(K("publicKeyInvalid"));
  });

  test("用自己的金鑰：送出公鑰後顯示要填進通道的內容，不下載檔案", async () => {
    service.registerManualConfig.mockResolvedValue(CONFIG);
    await open(UNCONFIGURED, ACTIVE);
    await click(K("modeOwn"));
    await type(document.body.querySelector("#wg-public-key"), `  ${PUBLIC_KEY} `);

    await click(K("submitOwn"));

    expect(service.registerManualConfig.mock.calls).toEqual([[PUBLIC_KEY]]);
    expect(keygen).not.toHaveBeenCalled();
    expect(download).not.toHaveBeenCalled();
    const snippet = document.body.querySelector("pre").textContent;
    expect(snippet).toContain("Address = 10.250.0.2/32");
    expect(snippet).toContain("[Peer]");
    expect(snippet).not.toContain("PrivateKey");
    expect(text()).toContain(K("freshOwnTitle"));
  });

  test("註冊逾時時保留同一對金鑰，再按一次用同一把公鑰重送並下載", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockRejectedValueOnce({ status: 408, timeout: true, message: "逾時" });
    service.registerManualConfig.mockResolvedValue(CONFIG);
    await open(UNCONFIGURED, IDLE);

    await click(K("generate"));

    expect(toastApi.error).toHaveBeenCalledWith("逾時");
    expect(text()).toContain(K("registerUncertain"));
    expect(keygen).toHaveBeenCalledTimes(1);
    expect(download).not.toHaveBeenCalled();

    await click(K("generate"));

    /* 重送的是同一把公鑰，沒有再生一對 */
    expect(keygen).toHaveBeenCalledTimes(1);
    expect(service.registerManualConfig.mock.calls).toEqual([[PUBLIC_KEY], [PUBLIC_KEY]]);
    expect(download).toHaveBeenCalledTimes(1);
    expect(text()).not.toContain(K("registerUncertain"));
  });

  test("後端拒絕時顯示它給的原因，可以再試", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockRejectedValue({ status: 400, message: "Gateway VM 尚未設定" });
    await open(UNCONFIGURED);

    await click(K("generate"));

    expect(toastApi.error).toHaveBeenCalledWith("Gateway VM 尚未設定");
    expect(download).not.toHaveBeenCalled();
    expect(button(K("generate")).disabled).toBe(false);
  });
});

describe("已經有設定檔", () => {
  test("沒啟用時說明要先啟用，按下去之後列出到期時間與連得到的機器", async () => {
    service.activateManualConfig.mockResolvedValue(CONFIG);
    await open(IDLE, ACTIVE);
    expect(text()).toContain(K("statusInactive"));
    expect(text()).toContain(K("inactiveHint"));
    expect(text()).toContain("10.250.0.2");

    await click(K("activate"));

    expect(service.activateManualConfig).toHaveBeenCalledTimes(1);
    expect(text()).toContain(K("statusActive"));
    expect(text()).toContain(`${K("activeUntil")}(${formatShortDateTime(EXPIRES_AT)})`);
    expect(text()).toContain("linux");
    expect(text()).toContain("10.10.1.10:22");
    expect(toastApi.success).toHaveBeenCalledTimes(1);
  });

  test("同一台機器的 SSH 與遠端桌面排在同一列", async () => {
    await open(ACTIVE);

    const rows = [...document.body.querySelectorAll("ul[aria-labelledby='wg-machines-label'] > li")];
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain("linux");
    expect(rows[1].textContent).toContain("windows");
    expect(rows[1].textContent).toContain("10.10.1.11:22");
    expect(rows[1].textContent).toContain("10.10.1.11:3389");
    expect(rows[1].textContent).toContain(K("serviceRdp"));
  });

  test("啟用中但沒有開著的機器時說明多久連得到", async () => {
    await open({ ...ACTIVE, connections: [] });

    expect(text()).toContain(K("machinesEmpty"));
  });

  test("啟用中可以延長，也可以立刻中斷", async () => {
    service.activateManualConfig.mockResolvedValue(CONFIG);
    service.deactivateManualConfig.mockResolvedValue(IDLE);
    await open(ACTIVE);
    expect(hasButton(K("activate"))).toBe(false);

    await click(K("extend"));
    expect(service.activateManualConfig).toHaveBeenCalledTimes(1);

    await click(K("deactivate"));
    expect(service.deactivateManualConfig).toHaveBeenCalledTimes(1);
    expect(text()).toContain(K("statusInactive"));
    expect(hasButton(K("deactivate"))).toBe(false);
  });

  test("管理員改過連線設定時，啟用照樣成功，但提醒要重新產生並下載設定檔", async () => {
    service.activateManualConfig.mockResolvedValue({ ...CONFIG, config_outdated: true });
    await open(IDLE, ACTIVE);
    expect(text()).not.toContain(K("configOutdated"));

    await click(K("activate"));

    expect(toastApi.success).toHaveBeenCalledTimes(1);
    expect(text()).toContain(K("statusActive"));
    expect(text()).toContain(K("configOutdated"));
    expect(button(K("regenerate")).disabled).toBe(false);
  });

  test("設定沒變就不提醒；重新產生之後提醒就收起來", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockResolvedValue(CONFIG);
    service.activateManualConfig.mockResolvedValueOnce({ ...CONFIG, config_outdated: false });
    await open(IDLE, ACTIVE);

    await click(K("activate"));
    expect(text()).not.toContain(K("configOutdated"));

    service.activateManualConfig.mockResolvedValueOnce({ ...CONFIG, config_outdated: true });
    await click(K("extend"));
    expect(text()).toContain(K("configOutdated"));

    await click(K("regenerate"));
    await click(K("generate"));
    expect(text()).not.toContain(K("configOutdated"));
  });

  test("啟用失敗時顯示原因，狀態不變", async () => {
    service.activateManualConfig.mockRejectedValue({ status: 502, message: "無法在 Gateway VM 上同步 WireGuard peer" });
    await open(IDLE);

    await click(K("activate"));

    expect(toastApi.error).toHaveBeenCalledWith("無法在 Gateway VM 上同步 WireGuard peer");
    expect(text()).toContain(K("statusInactive"));
    expect(button(K("activate")).disabled).toBe(false);
  });

  test("移除前先確認；取消就什麼都不做", async () => {
    confirmApi.mockResolvedValue(false);
    await open(IDLE);

    await click(K("remove"));

    // 確認鈕寫出動作本身（「移除設定檔」），不是通用的「確定」
    expect(confirmApi).toHaveBeenCalledWith(
      expect.objectContaining({ danger: true, confirmText: "WireGuardConfigDialog.remove" }),
    );
    expect(service.removeManualConfig).not.toHaveBeenCalled();
  });

  test("確認移除後回到還沒有設定檔的畫面", async () => {
    confirmApi.mockResolvedValue(true);
    service.removeManualConfig.mockResolvedValue(UNCONFIGURED);
    await open(IDLE);

    await click(K("remove"));

    expect(service.removeManualConfig).toHaveBeenCalledTimes(1);
    expect(hasButton(K("generate"))).toBe(true);
    expect(text()).toContain(K("intro"));
  });

  test("重新產生前提醒舊檔會失效，可以取消", async () => {
    await open(IDLE);

    await click(K("regenerate"));
    expect(text()).toContain(K("replaceWarning"));
    expect(hasButton(K("generate"))).toBe(true);

    await click(K("cancelReplace"));
    expect(text()).not.toContain(K("replaceWarning"));
    expect(text()).toContain(K("statusInactive"));
  });

  test("重新產生逾時後取消仍保留警告，啟用後警告還在，再產生用同一把金鑰", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockRejectedValueOnce({ status: 408, timeout: true, message: "逾時" });
    service.registerManualConfig.mockResolvedValue(CONFIG);
    service.activateManualConfig.mockResolvedValue({ ...CONFIG, config_outdated: false });
    await open(IDLE);
    expect(service.getManualConfig).toHaveBeenCalledTimes(1);

    await click(K("regenerate"));
    await click(K("generate"));

    expect(toastApi.error).toHaveBeenCalledWith("逾時");
    expect(text()).toContain(K("registerUncertain"));
    /* 失敗後重讀狀態確認後端有沒有換好金鑰 */
    expect(service.getManualConfig.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(keygen).toHaveBeenCalledTimes(1);

    await click(K("cancelReplace"));
    /* 結果不明時取消只收起表單，狀態頁要警告舊檔可能已不能用 */
    expect(text()).toContain(K("registerUncertainOnStatus"));
    expect(text()).toContain(K("statusInactive"));

    await click(K("activate"));
    expect(service.activateManualConfig).toHaveBeenCalledTimes(1);
    /* 啟用成功也不能蓋掉警告：舊檔可能已經不能用 */
    expect(text()).toContain(K("registerUncertainOnStatus"));

    await click(K("regenerate"));
    await click(K("generate"));

    /* 重送同一把公鑰，沒有再生一對；成功後警告消失 */
    expect(keygen).toHaveBeenCalledTimes(1);
    expect(service.registerManualConfig.mock.calls).toEqual([[PUBLIC_KEY], [PUBLIC_KEY]]);
    expect(text()).not.toContain(K("registerUncertainOnStatus"));
    expect(download).toHaveBeenCalledTimes(1);
  });

  test("切到用自己的金鑰再切回來仍保留結果不明的金鑰對，用自己的金鑰註冊成功後才清掉", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockRejectedValueOnce({ status: 408, timeout: true, message: "逾時" });
    service.registerManualConfig.mockResolvedValue(CONFIG);
    await open(IDLE);

    await click(K("regenerate"));
    await click(K("generate"));
    expect(text()).toContain(K("registerUncertain"));

    await click(K("modeOwn"));
    await click(K("modeGenerate"));
    expect(text()).toContain(K("registerUncertain"));

    await click(K("generate"));
    expect(keygen).toHaveBeenCalledTimes(1);
    expect(service.registerManualConfig.mock.calls).toEqual([[PUBLIC_KEY], [PUBLIC_KEY]]);
    expect(text()).not.toContain(K("registerUncertain"));
  });

  test("用自己的金鑰註冊成功後清掉結果不明的警告", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockRejectedValueOnce({ status: 408, timeout: true, message: "逾時" });
    service.registerManualConfig.mockResolvedValue(CONFIG);
    await open(IDLE);

    await click(K("regenerate"));
    await click(K("generate"));
    expect(text()).toContain(K("registerUncertain"));

    await click(K("modeOwn"));
    await type(document.body.querySelector("#wg-public-key"), PUBLIC_KEY);
    await click(K("submitOwn"));

    expect(service.registerManualConfig.mock.calls).toEqual([[PUBLIC_KEY], [PUBLIC_KEY]]);
    expect(text()).not.toContain(K("registerUncertain"));
    expect(text()).not.toContain(K("registerUncertainOnStatus"));
  });

  test("反向代理回 502 時視為結果不明，保留金鑰對並顯示警告", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockRejectedValueOnce({ status: 502, message: "Bad Gateway" });
    service.registerManualConfig.mockResolvedValue(CONFIG);
    await open(IDLE);

    await click(K("regenerate"));
    await click(K("generate"));

    expect(text()).toContain(K("registerUncertain"));

    await click(K("generate"));
    expect(keygen).toHaveBeenCalledTimes(1);
    expect(service.registerManualConfig.mock.calls).toEqual([[PUBLIC_KEY], [PUBLIC_KEY]]);
  });

  test("明確拒絕時不顯示結果不明的警告", async () => {
    keygen.mockResolvedValue({ privateKey: PRIVATE_KEY, publicKey: PUBLIC_KEY });
    service.registerManualConfig.mockRejectedValue({ status: 400, message: "Gateway VM 尚未設定" });
    await open(IDLE);

    await click(K("regenerate"));
    await click(K("generate"));

    expect(toastApi.error).toHaveBeenCalledWith("Gateway VM 尚未設定");
    expect(text()).not.toContain(K("registerUncertain"));
  });
});

describe("讀不到狀態", () => {
  test("顯示錯誤並可重試", async () => {
    service.getManualConfig.mockRejectedValueOnce({ status: 500, message: "boom" });
    service.getManualConfig.mockResolvedValue(IDLE);
    await act(async () => {
      root.render(withQueryClient(<WireGuardConfigDialog closing={false} onClose={onClose} />));
    });
    await flush();
    expect(text()).toContain("Error.title");

    await click("Error.retry");

    expect(text()).toContain(K("statusInactive"));
  });
});
