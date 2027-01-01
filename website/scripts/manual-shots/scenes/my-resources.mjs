// Manual page: manual/my-resources.md
import { D, H, MIN, ago, later } from "../lib/mock.mjs";
import {
  BACKUP_VM, VNC_FIX, desktopJpeg, groupResources, quickSession, registerResources, studentMachines,
  teacherMachines, termServer, vncServer,
} from "../mocks/resources.mjs";

const row = (s, name) => s.page.locator("tbody tr", { hasText: name }).first();
const cell = (s, name, i) => row(s, name).locator("td").nth(i);
// The table folds columns into others by its width (at 1440 px: Environment goes under the name,
// Expiry Date under the status), so a cell is found by its column header.
const COLS = {
  name: ["Name", "名稱"], kind: ["Source", "來源"], env: ["Environment / OS", "環境／系統"], status: ["Status", "狀態"],
  ip: ["IP Address", "IP 位址"], expiry: ["Expiry Date", "到期日"], actions: ["Actions", "操作"],
};
async function col(s, name, key) {
  const label = s.t(...COLS[key]);
  const i = await s.page.locator("table").first().locator("thead th")
    .evaluateAll((ths, l) => ths.findIndex((th) => th.textContent.trim() === l), label);
  if (i < 0) throw new Error(`no column "${label}"`);
  return cell(s, name, i);
}
const statusBadge = async (s, name) => (await col(s, name, "status")).locator("span").first();
// The box of `text` inside the element, for one part of a line such as "Virtual Machine (VM) · pve-02";
// without `text`, the box of the element's content (block elements are as wide as their cell).
const textPart = (loc, text = null) => ({
  scrollIntoViewIfNeeded: () => loc.scrollIntoViewIfNeeded(),
  evaluateHandle: (fn) => loc.evaluateHandle(fn),
  boundingBox: () => loc.evaluate((el, t) => {
    const r = document.createRange();
    if (t === null) r.selectNodeContents(el);
    else {
      const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      let found = false;
      for (let n = walker.nextNode(); n && !found; n = walker.nextNode()) {
        const i = n.data.indexOf(t);
        if (i < 0) continue;
        r.setStart(n, i);
        r.setEnd(n, i + t.length);
        found = true;
      }
      if (!found) return null;
    }
    const b = r.getBoundingClientRect();
    return { x: b.x, y: b.y, width: b.width, height: b.height };
  }, text),
  toString: () => `${loc} text "${text ?? "(all)"}"`,
});
const moreBtn = (s, name) => row(s, name).getByRole("button", { name: s.t("More actions", "更多操作") });
const powerMenu = (s) => s.page.locator('[data-guide="resource-power-menu"]');
const menuItem = (s, en, zh) => powerMenu(s).getByRole("menuitem", { name: s.t(en, zh), exact: true });
const confirmDialog = (s) => s.page.getByRole("alertdialog");
const confirmBtn = (s) => confirmDialog(s).getByRole("button").last();

// The machine table scrolls sideways at 1440 px: show the left or right end.
const scrollTable = (s, side) => s.page.evaluate((side) => { const w = document.querySelector("table")?.parentElement; if (w) w.scrollLeft = side === "right" ? 99999 : 0; }, side);

const tableBox = (s) => s.page.locator("table").first().locator("..");
const T = (s, extra = {}) => ({ scroll: false, crop: tableBox(s), pad: 12, ...extra });

// Crop around several elements (pad px around their union).
async function area(locs, pad = 12) {
  const bs = [];
  for (const l of locs) {
    const b = await l.boundingBox();
    if (b) bs.push(b);
  }
  const x = Math.min(...bs.map((b) => b.x)) - pad;
  const y = Math.min(...bs.map((b) => b.y)) - pad;
  return { x, y, width: Math.max(...bs.map((b) => b.x + b.width)) + pad - x, height: Math.max(...bs.map((b) => b.y + b.height)) + pad - y };
}
// The visible part of an element inside the sideways-scrolling table (a row is wider than the view),
// dx px narrower on each side so outlines of neighbouring cells do not overlap.
const inView = (s, loc, dx = 0) => ({
  scrollIntoViewIfNeeded: () => loc.scrollIntoViewIfNeeded(),
  evaluateHandle: (fn) => loc.evaluateHandle(fn),
  boundingBox: async () => {
    const b = await loc.boundingBox();
    const v = await tableBox(s).boundingBox();
    if (!b || !v) return b;
    const x = Math.max(b.x, v.x) + dx;
    return { x, y: b.y, width: Math.min(b.x + b.width, v.x + v.width) - dx - x, height: b.height };
  },
  toString: () => String(loc),
});
// The page header (title and buttons) and the quota card under it.
const headerCrop = async (s) => ({ scroll: false, crop: await area([s.page.locator("h1").first(), s.page.getByRole("button", { name: s.t("Request Resource", "申請資源") }), s.page.locator('[data-guide="resource-quota"]')], 24) });

// The floating AI assistant button sits over the bottom-right of long tables.
const hideFab = (s) => s.page.addStyleTag({ content: '[class*="_fab_"]{visibility:hidden !important}' });

// The "no connection app yet?" card covers the top of the table: dismissed before the page loads,
// except for the page header pictures (appCard: true), where it belongs.
async function goList(s, { appCard = false } = {}) {
  if (!appCard) {
    const key = `skylab:desktop-client-prompt:${s.m.users[s.m.state.role].id}`;
    await s.page.addInitScript((k) => localStorage.setItem(k, "1"), key);
  }
  await s.go("/my-resources", { wait: 700 });
  await hideFab(s);
}

async function openList(s, opts) {
  await goList(s, opts);
  await row(s, "ubuntu-desktop").waitFor().catch(() => {});
}

// Requests still being created: one per stage of the "Creating" row.
function creatingRequests(m) {
  const base = { resource_type: "lxc", storage: "local-lvm", gpu_mapping_id: null, desired_node: null, requested_mode: "manual", review_comment: null, vmid: null, created_at: ago(D), end_at: later(90 * D), reason: "" };
  return [
    { ...base, id: "req-11", hostname: "react-todo-app", status: "pending", provisioning_status: null, cores: 2, memory: 2048, start_at: later(D), assigned_node: null, os_info: "Ubuntu 24.04 (LXC)" },
    { ...base, id: "req-12", hostname: "redis-cache-lab", status: "approved", provisioning_status: "pending", cores: 1, memory: 1024, start_at: later(2 * D + 3 * H), assigned_node: "pve-03", os_info: "Debian 12 (LXC)" },
    { ...base, id: "req-13", hostname: "spring-api-lab", status: "approved", provisioning_status: "running", cores: 2, memory: 4096, start_at: ago(4 * MIN), assigned_node: "pve-01", os_info: "Ubuntu 24.04 (LXC)" },
    { ...base, id: "req-14", hostname: "nodejs-chat", status: "approved", provisioning_status: "pending", cores: 2, memory: 2048, start_at: ago(25 * MIN), assigned_node: "pve-03", os_info: "Ubuntu 24.04 (LXC)" },
    { ...base, id: "req-15", hostname: "kali-security-lab", resource_type: "vm", status: "approved", provisioning_status: "failed", cores: 4, memory: 8192, start_at: ago(2 * H), assigned_node: "pve-02", os_info: "Kali Linux 2024.3" },
  ];
}

// Failed placeholder rows: creation failed (no vmid) and start failed (vmid present).
function failedRows(m) {
  const ph = (o) => ({
    request_id: null, teaching_class_id: null, allocation_scope: "personal", is_placeholder: true, status: "failed",
    can_control: false, can_delete: true, access_role: "owner", can_manage: true, machine_kind: "personal",
    environment_type: m.L("Resource request", "資源申請"), expiry_date: null, public_urls: [], ip_address: null, ...o,
  });
  return [
    ph({ vmid: null, request_id: "req-21", name: "postgres-lab", type: "lxc", node: "pve-03", os_info: "Debian 12 (LXC)" }),
    ph({ vmid: 10533, request_id: "req-22", name: "win-server-lab", type: "qemu", node: "pve-02", os_info: "Windows Server 2022" }),
  ];
}

async function startVnc(s) {
  const jpg = await desktopJpeg(s);
  s.m.ws = (p, ws) => { if (p.startsWith("/ws/vnc/")) vncServer(ws, jpg); };
  await openList(s);
  await s.page.evaluate(VNC_FIX);
  await s.click(row(s, "ubuntu-desktop").getByRole("button", { name: s.t("Enter", "進入機器"), exact: true }), { wait: 400 });
  await s.page.locator('[role="dialog"] canvas').first().waitFor({ timeout: 10000 });
  await s.page.getByRole("dialog").getByText(s.t("Connected", "已連線"), { exact: true }).waitFor({ timeout: 10000 });
  await s.page.waitForTimeout(1200);
}

async function openTerminal(s) {
  await s.click(row(s, "flask-blog-lab").getByRole("button", { name: s.t("Enter", "進入機器"), exact: true }), { wait: 400 });
  await s.page.getByRole("dialog").locator(".xterm").first().waitFor();
  await s.page.waitForTimeout(900);
}

export default {
  page: "my-resources",
  role: "student",
  mocks(m) {
    registerResources(m);
  },
  sections: [
    // s01 Check your quota
    {
      mocks(m) {
        m.state.quota = {
          used_cpu_cores: 15, used_memory_mb: 20480, used_disk_gb: 112, used_instances: 3,
          quota: { max_cpu_cores: 16, max_memory_mb: 32768, max_disk_gb: 0, max_instances: 5 },
        };
      },
      run: async (s) => {
        await openList(s);
        const card = s.page.locator('[data-guide="resource-quota"]');
        const meter = (label) => card.getByText(label, { exact: true }).locator("xpath=..");
        await s.shot(1, card, { scroll: false });
        await s.shot(2, [meter(s.t("Disk", "磁碟"))], { scroll: false });
        await s.shot(3, [meter("CPU"), card.locator("p")], { scroll: false });
      },
    },
    // s02 Read the machine list
    async (s) => {
      await openList(s);
      // Environment / OS, Node and Expiry Date are folded into the name and status cells at this
      // width (the manual says so); the marks are spread over the rows so they do not overlap.
      const n = "ubuntu-desktop";
      const name = await col(s, n, "name");
      await s.shot(1, [textPart(name.locator('[data-guide="resource-open-detail"]')), textPart(name.locator("small").first(), s.t("Virtual Machine (VM)", "虛擬機 (VM)"))], T(s));
      await s.shot(2, (await col(s, n, "kind")).locator("span").first(), T(s));
      await s.shot(3, textPart((await col(s, "mysql-team-db", "name")).locator("small").nth(1)), T(s));
      await s.shot(4, await statusBadge(s, n), T(s));
      const ip = await col(s, n, "ip");
      await s.shot(5, [ip.locator("span").first(), ip.locator("a").first()], T(s));
      const expiry = async (r) => textPart((await col(s, r, "status")).locator('[class*="_foldedLine_"]'));
      await s.shot(6, [await expiry("flask-blog-lab"), await expiry("jupyter-ml-lab"), await expiry("win11-office")], T(s));
      const actions = await col(s, n, "actions");
      await s.shot(7, [actions.getByRole("button", { name: s.t("Enter", "進入機器"), exact: true }), actions.getByRole("button", { name: s.t("More actions", "更多操作") })], T(s));
    },
    // s03 Open a machine's detail page
    async (s) => {
      await openList(s);
      await s.shot(1, inView(s, row(s, "flask-blog-lab")), T(s));
      await s.click(cell(s, "flask-blog-lab", 2), { wait: 900 });
      await s.page.getByRole("heading", { name: "flask-blog-lab" }).waitFor();
      await s.shot(2, s.page.locator("h1").first(), { crop: "viewport" });
    },
    // s04 Enter a machine
    {
      // jupyter-ml-lab's time window ended (shown in s02); here it stands for an ordinary stopped
      // machine so the picture shows an enabled "Launch".
      mocks(m) {
        m.state.patch = { [BACKUP_VM]: { start_blocked_reason: null, window_end_at: later(30 * D) } };
      },
      run: async (s) => {
        s.m.ws = (p, ws) => { if (p.startsWith("/ws/terminal/")) termServer(ws); };
        await openList(s);
        await scrollTable(s, "right");
        // The main button follows the machine's state: running, stopped, starting.
        await s.shot(1, [
          row(s, "flask-blog-lab").getByRole("button", { name: s.t("Enter", "進入機器"), exact: true }),
          row(s, "ubuntu-desktop").getByRole("button", { name: s.t("Enter", "進入機器"), exact: true }),
          row(s, "jupyter-ml-lab").getByRole("button", { name: s.t("Launch", "啟動並進入") }),
          row(s, "win11-office").getByRole("button", { name: s.t("Starting…", "正在啟動…") }),
        ], T(s));
        await openTerminal(s);
        await s.shot(2, s.page.getByRole("dialog").getByRole("button", { name: s.t("Close", "關閉") }));
      },
    },
    // s05 Use the VM console
    async (s) => {
      await startVnc(s);
      const dlg = s.page.getByRole("dialog");
      await s.shot(1, dlg.getByRole("button", { name: "Ctrl+Alt+Del" }));
      await s.shot(2, dlg.getByRole("button", { name: s.t("Paste text", "貼上文字") }));
      await s.shot(3, dlg.locator("button[title]").filter({ has: s.page.locator("span", { hasText: /^fullscreen$/ }) }));
    },
    // s06 Use the container terminal
    async (s) => {
      let drop = false;
      s.m.ws = (p, ws) => { if (p.startsWith("/ws/terminal/")) termServer(ws, { drop }); };
      await openList(s);
      await openTerminal(s);
      const dlg = s.page.getByRole("dialog");
      // Select the "Flask 3.0.3" line with the mouse, as a user would before copying.
      const screen = dlg.locator(".xterm-screen");
      const box = await screen.boundingBox();
      const lineH = 17;
      await s.page.mouse.move(box.x + 4, box.y + lineH * 4 + 8);
      await s.page.mouse.down();
      await s.page.mouse.move(box.x + 300, box.y + lineH * 5 + 8, { steps: 8 });
      await s.page.mouse.up();
      await s.page.waitForTimeout(300);
      await s.shot(1, screen);
      await s.shot(2, [dlg.getByRole("button", { name: s.t("Clear screen", "清除畫面") }), dlg.getByRole("button", { name: s.t("Reset terminal", "重設終端機") })]);
      await s.shot(3, dlg.locator("button").filter({ has: s.page.locator("span", { hasText: /^fullscreen$/ }) }));
      // Reopen with a connection that drops.
      await s.click(dlg.getByRole("button", { name: s.t("Close", "關閉") }), { wait: 500 });
      drop = true;
      await s.click(row(s, "flask-blog-lab").getByRole("button", { name: s.t("Enter", "進入機器"), exact: true }), { wait: 1500 });
      await s.page.getByRole("dialog").getByText(s.t("Connection Lost", "連線已中斷"), { exact: true }).waitFor();
      await s.shot(4, s.page.getByRole("dialog").getByText(s.t("Connection Lost", "連線已中斷"), { exact: true }).locator(".."));
    },
    // s07 Power a machine on or off
    async (s) => {
      await openList(s);
      await scrollTable(s, "right");
      await s.click(moreBtn(s, "flask-blog-lab"), { wait: 400 });
      await s.shot(1, moreBtn(s, "flask-blog-lab"), T(s));
      await s.shot(2, powerMenu(s), T(s));
      await s.click(menuItem(s, "Reboot", "重新啟動"), { wait: 600 });
      await s.page.mouse.move(700, 880);
      await s.shot(3, await statusBadge(s, "flask-blog-lab"), T(s, { newFrame: true }));
    },
    // s08 Delete a machine
    async (s) => {
      await openList(s);
      await scrollTable(s, "right");
      await s.click(moreBtn(s, "flask-blog-lab"), { wait: 400 });
      await s.shot(1, menuItem(s, "Delete", "刪除"), T(s));
      await s.click(menuItem(s, "Delete", "刪除"), { wait: 400 });
      await s.shot(2, confirmBtn(s));
      await s.click(confirmBtn(s), { wait: 300 });
      const toast = s.page.locator("[data-sonner-toast]").first();
      await toast.waitFor();
      await s.page.waitForTimeout(600);
      await s.shot(3, toast, { crop: { x: 330, y: 0, width: 1110, height: 420 }, scroll: false });
    },
    // s09 Convert a machine to a template (teachers and administrators)
    {
      role: "teacher",
      mocks(m) { m.state.list = teacherMachines(m); },
      run: async (s) => {
        await goList(s);
        await row(s, "k8s-demo-master").waitFor();
        await scrollTable(s, "right");
        await s.click(moreBtn(s, "k8s-demo-master"), { wait: 400 });
        const menu = { scroll: false, crop: await area([tableBox(s), powerMenu(s)]) };
        await s.shot(1, moreBtn(s, "k8s-demo-master"), menu);
        await s.shot(2, menuItem(s, "Convert to template", "轉成範本"), menu);
        await s.click(menuItem(s, "Convert to template", "轉成範本"), { wait: 600 });
        const dlg = s.page.getByRole("dialog");
        const name = dlg.locator("input[type=text], input:not([type])").first();
        await s.fill(name, s.t("Kubernetes lab (Ubuntu 24.04)", "Kubernetes 實驗環境（Ubuntu 24.04）"));
        await s.shot(2, name);
      },
    },
    // s10 Follow a request that is being created
    {
      mocks(m) { m.state.requests = creatingRequests(m); },
      run: async (s) => {
        await openList(s);
        await s.shot(1, await statusBadge(s, "react-todo-app"), T(s));
        await s.shot(2, await statusBadge(s, "redis-cache-lab"), T(s));
        await s.shot(3, await statusBadge(s, "spring-api-lab"), T(s));
        await s.shot(4, await statusBadge(s, "nodejs-chat"), T(s));
        await s.shot(5, await statusBadge(s, "kali-security-lab"), T(s));
      },
    },
    // s11 Retry or remove a machine that failed
    {
      mocks(m) { m.state.list = [...failedRows(m), ...studentMachines(m).slice(0, 2)]; },
      run: async (s) => {
        await goList(s);
        await row(s, "postgres-lab").waitFor();
        await scrollTable(s, "right");
        await s.click(moreBtn(s, "postgres-lab"), { wait: 400 });
        await s.shot(1, [await statusBadge(s, "postgres-lab"), menuItem(s, "Rebuild", "重建")], T(s));
        await s.shot(2, menuItem(s, "Delete", "刪除"), T(s));
        // The machine that was created but could not start offers Restart instead.
        await s.press("Escape", { wait: 300 });
        await s.click(moreBtn(s, "win-server-lab"), { wait: 400 });
        await s.shot(1, [await statusBadge(s, "win-server-lab"), menuItem(s, "Restart", "重新開機")], T(s, { newFrame: true }));
      },
    },
    // s12 Work with course and quick practice environments
    {
      mocks(m) {
        m.state.list = [...groupResources(m), ...studentMachines(m).slice(0, 2)];
        m.state.sessions = [quickSession(m)];
      },
      run: async (s) => {
        await goList(s);
        const qp = s.t("Docker Compose practice", "Docker Compose 練習");
        await row(s, qp).waitFor();
        const grp = row(s, qp);
        // The environment type is folded under the group name at this width.
        const groupName = await col(s, qp, "name");
        await s.shot(1, [groupName.locator("button").first(), textPart(groupName.locator("strong").locator("xpath=ancestor::div[1]"))], T(s));
        await s.shot(2, textPart(await col(s, qp, "ip")), T(s));
        await scrollTable(s, "right");
        const menuBtn = grp.getByRole("button", { name: s.t("Group power", "整組電源") });
        await s.click(menuBtn, { wait: 400 });
        await s.shot(3, [menuBtn, powerMenu(s)], T(s));
        await s.click(menuItem(s, "End Practice", "結束練習"), { wait: 400 });
        await s.shot(4, confirmBtn(s));
      },
    },
    // s13 Download the connection app
    async (s) => {
      await openList(s, { appCard: true });
      await s.shot(0, s.page.getByRole("link", { name: s.t("Download Connection App", "下載連線 App") }).first(), await headerCrop(s));
    },
    // s14 Request a new resource
    async (s) => {
      await openList(s, { appCard: true });
      await s.shot(0, s.page.getByRole("button", { name: s.t("Request Resource", "申請資源") }), await headerCrop(s));
    },
    // s15 Connect with your own WireGuard
    async (s) => {
      const openBtn = () => s.page.getByRole("button", { name: s.t("WireGuard Config", "WireGuard 設定檔"), exact: true });
      const dlg = s.page.getByRole("dialog");
      await openList(s);
      await s.shot(1, openBtn(), await headerCrop(s));
      await s.click(openBtn(), { wait: 500 });
      const generate = dlg.getByRole("button", { name: s.t("Generate and Download Config", "產生並下載設定檔") });
      await s.shot(2, generate);
      // The key pair is made in the page and the file is saved by the browser.
      await Promise.all([s.page.waitForEvent("download"), generate.click()]);
      await s.settle(500);
      // The status line: the badge and "You can connect until ..." beside it.
      const statusLine = dlg.getByText(s.t("You can connect until", "可以連到")).locator("xpath=..");
      await s.shot(3, [statusLine, dlg.locator('ul[aria-labelledby="wg-machines-label"]')]);
      // Later, after the time ran out: the same window offers to activate again.
      s.m.state.wireGuard = "idle";
      await openList(s);
      await s.click(openBtn(), { wait: 500 });
      await s.shot(4, dlg.getByRole("button", { name: s.t("Activate Connection", "啟用連線") }));
    },
  ],
};
