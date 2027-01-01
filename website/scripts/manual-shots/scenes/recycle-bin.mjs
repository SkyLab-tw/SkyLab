// Manual page: manual/recycle-bin.md (Recycle Bin, /recycle-bin, every role)
import { D, H, NOW, ago, iso } from "../lib/mock.mjs";
import { people } from "../mocks/common.mjs";

const RETENTION = 30 * D;
const RESTORE_DELAY = "recycleRestoreDelay";

// What the recycle bin holds, newest first (the backend sorts by deletion time).
// `by` is who pressed Delete: everyone sees what they deleted themselves, an administrator sees it all.
// The ages put the "Remaining" column through its range: 29 days down to less than one day,
// with two rows inside the three-day warning.
function binItems(m) {
  const U = m.users;
  const P = people(m);
  const chen = P[5];
  const emily = P[0];
  const iris = P[4];
  const uuid = (n) => `8c1e0000-0000-4000-8000-${String(n).padStart(12, "0")}`;
  const item = (kind, id, name, detail, age, by) => ({
    kind, id: String(id), name, detail, trashed_at: ago(age), expires_at: iso(NOW - age + RETENTION), by,
  });
  return [
    item("resource", 10288, "docker-practice", "VMID 10288", 2 * H, U.student),
    item("backup", uuid(1), m.L("Before upgrading pandas to 2.2", "升級 pandas 2.2 前"),
      "VMID 10318 · vzdump-qemu-10318-2026_10_08-21_05_33.vma.zst", D + 3 * H, U.student),
    item("class_week_file", uuid(2), "schema-v1.sql",
      m.L("Cloud Computing Practice (IM 3A) · 2026-10-05", "雲端運算實務（資管三甲） · 2026-10-05"), 2 * D + 5 * H, U.teacher),
    item("template", uuid(3), m.L("CentOS 7 (legacy)", "CentOS 7（舊版）"), "VMID 9108", 4 * D, U.teacher),
    item("template_attachment", uuid(4), m.L("docker-compose-examples.zip", "docker-compose 範例.zip"),
      m.L("Docker Lab (Ubuntu 24.04)", "Docker 實驗環境（Ubuntu 24.04）"), 6 * D + 2 * H, U.teacher),
    item("resource", 10276, "go-api-lab", "VMID 10276", 8 * D + 4 * H, U.student),
    item("course_environment", uuid(5), m.L("Network Security Lab", "網路安全攻防環境"), null, 9 * D, chen),
    item("course_environment_file", uuid(6), m.L("Lab handout - week 1.pdf", "第一週實作講義.pdf"),
      m.L("Web Full-Stack Lab", "Web 全端開發環境"), 12 * D + 6 * H, U.teacher),
    // An administrator deleted a student's machine: the detail line names the owner.
    item("resource", 10305, "web-final-project", `VMID 10305 · ${emily.full_name}`, 15 * D + H, U.admin),
    item("user_group", uuid(7), m.L("IM Year 2 Class A (2025)", "資管二甲（114 學年）"), null, 19 * D, U.admin),
    item("user", uuid(8), m.L("Tina Huang", "黃郁婷"), "11056077@ntub.edu.tw", 24 * D + 2 * H, U.admin),
    item("feedback", uuid(9), m.L("On mobile the Create Backup button is hidden by the menu", "手機版的「建立備份」按鈕被底部選單擋住，按不到"),
      iris.full_name, 26 * D + 20 * H, U.admin),
    item("resource", 10197, "redis-cache-old", "VMID 10197", 29 * D + 18 * H, U.student),
  ];
}

const ADMIN_ONLY = new Set(["user", "user_group", "feedback"]);

function useRecycleBin(m) {
  const st = m.state;
  st.bin = binItems(m);
  const admin = () => m.currentUser().role === "admin";
  const visible = () => st.bin.filter((it) => admin() || (it.by.id === m.currentUser().id && !ADMIN_ONLY.has(it.kind)));
  const take = (kind, id) => { st.bin = st.bin.filter((it) => !(it.kind === kind && it.id === id)); };
  m.use([
    ["GET", /^\/api\/v1\/recycle-bin$/, () => ({
      items: visible().map(({ by, ...it }) => ({
        ...it, trashed_by_name: admin() ? by.full_name : null, trashed_by_email: admin() ? by.email : null,
      })),
      retention_days: 30,
      can_see_all: admin(),
    })],
    ["POST", /^\/api\/v1\/recycle-bin\/([^/]+)\/([^/]+)\/restore$/, ({ mt }) => {
      take(decodeURIComponent(mt[1]), decodeURIComponent(mt[2]));
      const body = { message: m.L("Restored", "已還原") };
      return st[RESTORE_DELAY] ? { __delay: st[RESTORE_DELAY], __body: body } : body;
    }],
    ["DELETE", /^\/api\/v1\/recycle-bin\/([^/]+)\/([^/]+)$/, ({ mt }) => {
      take(decodeURIComponent(mt[1]), decodeURIComponent(mt[2]));
      return { message: m.L("Deleted permanently", "已永久刪除") };
    }],
  ]);
}

// ---------------------------------------------------------------- helpers

const COLS = {
  name: ["Name", "名稱"], kind: ["Source", "來源"], by: ["Deleted by", "刪除者"],
  remaining: ["Remaining", "剩餘"], actions: ["Actions", "操作"],
};
const table = (s) => s.page.locator("table").first();
const row = (s, name) => s.page.locator("tbody tr", { hasText: name }).first();
async function cell(s, name, key) {
  const label = s.t(...COLS[key]);
  const i = await table(s).locator("thead th").evaluateAll((ths, l) => ths.findIndex((th) => th.textContent.trim() === l), label);
  if (i < 0) throw new Error(`no column "${label}"`);
  return row(s, name).locator("td").nth(i);
}
const tick = (s, name) => row(s, name).locator("td").first().locator("label");
// The row buttons are named after their item ("Restore “docker-practice”").
const restoreBtn = (s, name) => row(s, name).getByRole("button", { name: s.t(`Restore “${name}”`, `還原「${name}」`), exact: true });
const purgeBtn = (s, name) => row(s, name).getByRole("button", { name: s.t(`Delete “${name}” forever`, `永久刪除「${name}」`), exact: true });
// The source filter is a SegmentedControl (RecycleBinPage.sourceLabel): expanded it
// shows every segment at once, collapsed it is one trigger button opening a listbox.
const sourceGroup = (s) => s.page.getByRole("group", { name: s.t("Source", "來源"), exact: true });
const confirmBox = (s) => s.page.getByRole("alertdialog");
const toast = (s) => s.page.locator("[data-sonner-toast]").first();

// The page from its title down to the bottom of the table (the content column, sidebar left out).
async function pageCrop(s, pad = 16) {
  const t = await table(s).boundingBox();
  return { x: 340, y: 0, width: 1100, height: Math.round(t.y + t.height + pad) };
}

async function open(s) {
  await s.go("/recycle-bin", { wait: 700 });
  // The floating AI assistant button sits over the bottom-right of the table.
  await s.page.addStyleTag({ content: '[class*="_fab_"]{visibility:hidden !important}' });
  await table(s).locator("tbody tr").first().waitFor();
  await s.settle(300);
}

// Headless Chrome paints no native title tooltips: draw a box like the browser's
// under (or beside) an element.
async function drawBox(s, id, lines, at, extra = "") {
  await s.page.evaluate(({ id, lines, at, extra }) => {
    const d = document.createElement("div");
    d.id = id;
    for (const l of lines) {
      const p = document.createElement("div");
      p.textContent = l.text;
      if (l.selected) p.style.cssText = "background:#1a73e8;color:#fff";
      p.style.padding = "2px 8px";
      d.appendChild(p);
    }
    d.style.cssText = `position:fixed;left:${at.x}px;top:${at.y}px;background:#fff;color:#222;border:1px solid #767676;` +
      "box-shadow:1px 2px 4px rgba(0,0,0,.25);font:13px 'Segoe UI','Microsoft JhengHei',sans-serif;z-index:99999;" + extra;
    document.body.appendChild(d);
  }, { id, lines, at, extra });
  return s.page.locator(`#${id}`);
}

export default {
  page: "recycle-bin",
  role: "student",
  mocks(m) { useRecycleBin(m); },
  sections: [
    // s01 Read the list (an administrator's view: every column, every source)
    {
      role: "admin",
      run: async (s) => {
        // Tall enough for all 13 rows: in English the two action buttons stack and every row grows.
        await s.page.setViewportSize({ width: 1440, height: 1700 });
        await open(s);
        const name = await cell(s, "web-final-project", "name");
        const warn = (await cell(s, "redis-cache-old", "remaining")).locator("span").first();
        const title = await warn.getAttribute("title");
        const wb = await warn.boundingBox();
        const tip = await drawBox(s, "__bin_tip", [{ text: title }], { x: wb.x - 40, y: wb.y + wb.height + 4 }, "padding:2px 0;white-space:nowrap");
        // The tooltip may run past the table's bottom edge: take the crop down to it.
        const region = await pageCrop(s);
        const tipBox = await tip.boundingBox();
        region.height = Math.max(region.height, Math.round(tipBox.y + tipBox.height + 16));
        const crop = { crop: region, scroll: false };
        await s.shot(1, [name.locator("div").first(), name.locator("div").nth(1)], crop);
        await s.shot(2, (await cell(s, "CentOS 7", "kind")).locator("span").first(), crop);
        await s.shot(3, (await cell(s, "web-final-project", "by")).locator("span").first(), crop);
        // With the administrator's extra "Deleted by" column, 1440 px is too narrow for "Deleted at":
        // it folds under "Remaining" ("Deleted 2026/10/12"), which the manual says.
        await s.shot(4, (await cell(s, "docker-practice", "remaining")).getByText(s.t("Deleted ", "刪除於")), crop);
        await s.shot(5, [warn, (await cell(s, s.t("On mobile the Create Backup", "手機版的「建立備份」"), "remaining")).locator("span").first(), tip], crop);
        await s.shot(6, (await cell(s, "docker-practice", "actions")).locator("div").first(), crop);
      },
    },
    // s02 Show one source only
    {
      role: "admin",
      run: async (s) => {
        await s.page.setViewportSize({ width: 1440, height: 1100 });
        await open(s);
        const group = sourceGroup(s);
        // Expanded, every segment (with its count) is already on screen; collapsed,
        // the only control is the trigger, and the options live in its listbox.
        const trigger = group.locator('button[aria-haspopup="listbox"]');
        // Anchor on the count badge too: "機器" is a prefix of "機器範本", so a
        // bare ^機器 matches both segments and Playwright strict mode throws.
        const machineName = new RegExp(`^${s.t("Machine", "機器")}\\s*\\d+$`);
        if ((await trigger.count()) > 0) {
          await s.click(trigger, { wait: 400 });
          const listbox = s.page.getByRole("listbox", { name: s.t("Source", "來源"), exact: true });
          await listbox.waitFor();
          await s.shot(1, [trigger, listbox], { crop: await pageCrop(s), scroll: false });
          await s.click(listbox.getByRole("option", { name: machineName }), { wait: 400 });
        } else {
          await s.shot(1, group, { crop: await pageCrop(s), scroll: false });
          await s.click(group.getByRole("button", { name: machineName }), { wait: 400 });
        }
        const badges = [];
        for (const n of ["docker-practice", "go-api-lab", "web-final-project", "redis-cache-old"]) {
          badges.push((await cell(s, n, "kind")).locator("span").first());
        }
        await s.shot(2, [group, ...badges], { crop: await pageCrop(s), scroll: false, newFrame: true });
      },
    },
    // s03 Restore an item
    async (s) => {
      await open(s);
      await s.shot(1, restoreBtn(s, "go-api-lab"), { crop: await pageCrop(s), scroll: false });
      await s.click(restoreBtn(s, "go-api-lab"), { wait: 500 });
      await toast(s).waitFor();
      await s.page.mouse.move(700, 880);
      await s.page.waitForTimeout(400);
      await s.shot(2, toast(s), { crop: await pageCrop(s), scroll: false, newFrame: true });
    },
    // s04 Delete an item forever
    async (s) => {
      await open(s);
      await s.shot(1, purgeBtn(s, "docker-practice"), { crop: await pageCrop(s), scroll: false });
      await s.click(purgeBtn(s, "docker-practice"), { wait: 500 });
      await s.shot(2, confirmBox(s).getByRole("button", { name: s.t("Delete forever", "永久刪除"), exact: true }));
      await s.click(confirmBox(s).getByRole("button", { name: s.t("Delete forever", "永久刪除"), exact: true }), { wait: 500 });
      await toast(s).waitFor();
      await s.page.mouse.move(700, 880);
      await s.page.waitForTimeout(400);
      await s.shot(3, toast(s), { crop: await pageCrop(s), scroll: false, newFrame: true });
    },
    // s05 Restore or delete several items at once
    {
      mocks(m) { m.state[RESTORE_DELAY] = 30000; },
      run: async (s) => {
        await open(s);
        const names = ["docker-practice", s.t("Before upgrading pandas", "升級 pandas"), "go-api-lab"];
        for (const n of names) await s.click(tick(s, n), { wait: 120 });
        const bar = s.page.getByRole("region", { name: s.t("3 selected", "已選 3 筆") });
        const head = table(s).locator("thead th").first().locator("label");
        const crop = { crop: await pageCrop(s), scroll: false };
        await s.shot(1, [...names.map((n) => tick(s, n)), head], crop);
        await s.shot(2, [bar.locator('[class*="_batchCount_"]'), bar.getByRole("button", { name: s.t("Restore", "還原"), exact: true }), bar.getByRole("button", { name: s.t("Delete forever", "永久刪除"), exact: true })], crop);
        await s.shot(5, bar.getByRole("button", { name: s.t("Clear selection", "取消選取") }), crop);
        await s.click(bar.getByRole("button", { name: s.t("Delete forever", "永久刪除"), exact: true }), { wait: 500 });
        const dlg = confirmBox(s);
        await s.shot(3, dlg.getByRole("button", { name: s.t("Delete 3 forever", "永久刪除 3 筆") }));
        await s.click(dlg.getByRole("button", { name: s.t("Cancel", "取消") }), { wait: 400 });
        await bar.getByRole("button", { name: s.t("Restore", "還原"), exact: true }).click();
        await s.page.waitForTimeout(800);
        await s.shot(4, s.page.getByRole("status").filter({ hasText: s.t("Restoring", "正在還原") }), { ...crop, newFrame: true });
      },
    },
  ],
};
