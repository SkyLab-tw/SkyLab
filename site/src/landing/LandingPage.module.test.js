import { readFileSync } from "node:fs";
import { describe, expect, test } from "vitest";

/* 純樣式修正沒有瀏覽器可跑,改以解析 SCSS 原文驗證會被蓋掉的權重、
   虛線週期整除、矮視窗規則與日間換色這些不變量(修正前都會失敗) */
const scss = readFileSync(new URL("./LandingPage.module.scss", import.meta.url), "utf8");

function ruleBody(text, pattern) {
  const match = text.match(new RegExp(`${pattern}\\s*\\{([^}]*)\\}`));
  expect(match, `${pattern} 規則應存在`).not.toBeNull();
  return match[1];
}

function dashPeriod(body) {
  const match = body.match(/stroke-dasharray:\s*(\d+)\s+(\d+)/);
  expect(match, "應有 stroke-dasharray").not.toBeNull();
  return Number(match[1]) + Number(match[2]);
}

function keyframeOffset(name) {
  const match = scss.match(new RegExp(`@keyframes ${name} \\{[^}]*stroke-dashoffset:\\s*-(\\d+)`));
  expect(match, `@keyframes ${name} 應存在`).not.toBeNull();
  return Number(match[1]);
}

describe("段落圖層淡出(L-909)", () => {
  test("同時帶 data-b 的 lcLayer／aiLayer 有高於 [data-b] 的 transition 並保留 visibility 延遲", () => {
    const dataBIndex = scss.indexOf(".sceneSvg [data-b]");
    const layerIndex = scss.indexOf(".sceneSvg .lcLayer");
    // 權重相同(0,2,0)時後寫的才勝,所以這條規則必須排在 [data-b] 之後
    expect(layerIndex).toBeGreaterThan(dataBIndex);

    const block = scss.slice(layerIndex, scss.indexOf("}", layerIndex));
    expect(block).toContain(".sceneSvg .aiLayer");
    expect(block).toMatch(/transition:[^;]*opacity 0\.5s ease/);
    expect(block).toMatch(/transition:[^;]*filter 0\.5s ease/);
    expect(block).toMatch(/transition:[^;]*visibility 0s linear 0\.5s/);
  });
});

describe("虛線循環位移是週期整數倍(L-022)", () => {
  test.each([
    ["flowLines path", "\\.flowLines path", "flow-dash"],
    ["wfTrack", "\\.wfTrack", "flow-dash"],
    ["aiRing", "\\.aiRing", "flow-dash-ring"],
    ["aiBeam", "\\.aiBeam", "flow-dash-beam"],
  ])("%s 用 %s,位移除以虛線週期沒有餘數", (_label, pattern, animation) => {
    const body = ruleBody(scss, pattern);
    expect(body).toContain(`animation: ${animation} `);
    expect(keyframeOffset(animation) % dashPeriod(body)).toBe(0);
  });

  test("lcBeam 沿用 flow-dash,週期 11 也整除 88", () => {
    expect(scss).toContain(".lcBeam { animation: lc-beam 8s linear infinite, flow-dash 1s linear infinite; }");
    expect(keyframeOffset("flow-dash") % dashPeriod(ruleBody(scss, "\\.lcBeam"))).toBe(0);
  });
});

describe("network 段矮視窗不溢出頂列(L-910)", () => {
  test(".valignBottom 讓開固定頂列,矮視窗時 network 兩張卡改並排", () => {
    const bottom = ruleBody(scss, "\\.valignBottom");
    const paddingTop = Number(bottom.match(/padding-top:\s*(\d+)px/)[1]);
    expect(paddingTop).toBeGreaterThanOrEqual(64);

    const shortIndex = scss.indexOf("@media (max-height: 760px)");
    expect(shortIndex).toBeGreaterThan(-1);
    const shortBlock = scss.slice(shortIndex, shortIndex + 1200);
    expect(shortBlock).toContain('.valignBottom');
    expect(shortBlock).toContain('padding-bottom: 24px');
    expect(shortBlock).toContain('section[data-section="network"] .hudCol');
    expect(shortBlock).toContain("flex-direction: row");
    expect(shortBlock).toContain('section[data-section="network"] .hudCard');
  });
});

describe("日間模式防火牆拓撲換色(L-911)", () => {
  const dayStart = scss.indexOf('.landing[data-mode="day"] {');
  const day = scss.slice(dayStart, scss.indexOf("/* ── 行動版", dayStart));

  test("topoNode 換淺底、topoHub 排在後面壓過它、勾勾與阻擋徽章不再用深底", () => {
    expect(dayStart).toBeGreaterThan(-1);
    expect(day.indexOf(".topoHub")).toBeGreaterThan(day.indexOf(".topoNode"));

    const nodeFill = ruleBody(day, "\\.topoNode").match(/fill:\s*#(......)/);
    expect(nodeFill).not.toBeNull();
    const [r, g, b] = [1, 3, 5].map((i) => parseInt(nodeFill[1].slice(i - 1, i + 1), 16));
    expect(r).toBeGreaterThanOrEqual(200);
    expect(g).toBeGreaterThanOrEqual(200);
    expect(b).toBeGreaterThanOrEqual(200);

    expect(ruleBody(day, "\\.topoHub")).toMatch(/fill:\s*#/);
    expect(ruleBody(day, "\\.topoShieldTick")).toContain("stroke: var(--landing-glow)");
    expect(ruleBody(day, "\\.topoShieldTick")).not.toContain("#cfe3ff");
    expect(ruleBody(day, "\\.topoBlockBadge circle")).not.toContain("#221523");
  });
});

describe("影片展示區矮視窗寬度下限(L-023)", () => {
  test(".demo 依高度計算的寬度有 480px 下限,橫放手機不會縮到 100px 甚至 0", () => {
    const body = ruleBody(scss, "\\.demo");
    const width = body.match(
      /width:\s*min\(1080px,\s*92vw,\s*max\((\d+)px,\s*calc\(\(100vh - 330px\) \* 1\.6\)\)\)/,
    );
    expect(width, ".demo 寬度應是 min(1080px, 92vw, max(下限, 依高度計算))").not.toBeNull();
    expect(Number(width[1])).toBeGreaterThanOrEqual(480);
  });

  test("橫放手機改左右兩欄:隱藏標題、分頁直排,瀏覽器框與四個分頁都落在頂列下方到視窗底部", () => {
    const shortIndex = scss.indexOf("@media (max-height: 500px) and (min-width: 768px)");
    expect(shortIndex, "應有高 500px 以下、寬 768px 以上的矮視窗版面").toBeGreaterThan(-1);
    // 權重相同時後寫的才勝:這組規則必須排在 .demo、.demoTitle、.demoTabs、.demoTab 基本樣式之後
    for (const selector of [".demo {", ".demoTitle {", ".demoTabs {", ".demoTab {"]) {
      expect(shortIndex, `矮視窗版面應排在 ${selector} 基本樣式之後`).toBeGreaterThan(scss.indexOf(selector));
    }

    const block = scss.slice(shortIndex, scss.indexOf("@media", shortIndex + 1));
    expect(block).toContain("flex-direction: row");
    expect(block).toContain(".demoTitle { display: none; }");
    expect(block).toContain("flex-direction: column");
    expect(block).toContain("min-width: 300px");
    expect(block).toContain("flex: 0 0 200px");
    expect(block).toContain("gap: 12px");
    expect(block).toContain("max-height: calc(100dvh - 56px)");
    expect(block).toContain("margin-top: 56px");

    // 依寬度公式反推:瀏覽器框寬＝總寬−間距 12−分頁欄 200,框高＝網址列與邊框 38＋影片高(16:10)
    const width = block.match(/width:\s*min\(92vw,\s*calc\(\(100dvh - (\d+)px\) \* ([\d.]+) \+ (\d+)px\)\)/);
    expect(width, ".demo 寬度應依可用高度反推").not.toBeNull();
    const [, heightOffset, factor, extra] = width;
    for (const [vw, vh] of [[844, 390], [932, 430], [800, 340]]) {
      const total = Math.min(0.92 * vw, (vh - Number(heightOffset)) * Number(factor) + Number(extra));
      const browser = total - 12 - 200;
      expect(browser, `${vw}x${vh} 瀏覽器框寬`).toBeGreaterThanOrEqual(300);
      expect(38 + browser / 1.6, `${vw}x${vh} 瀏覽器框高`).toBeLessThanOrEqual(vh - 56 + 1);
    }
  });
});

describe("日間道具頂面與框線不被通用規則蓋掉(L-024)", () => {
  const dayStart = scss.indexOf('.landing[data-mode="day"] {');
  const day = scss.slice(dayStart, scss.indexOf("/* ── 行動版", dayStart));
  const genericFaceTop = day.indexOf(".faceTop {");
  const genericIsoBox = day.indexOf(".isoBox polygon");

  test("申請單、VM、核心與快照分身的日間規則排在通用規則之後且保留各自顏色", () => {
    expect(dayStart).toBeGreaterThan(-1);
    expect(genericFaceTop).toBeGreaterThan(-1);
    expect(genericIsoBox).toBeGreaterThan(-1);

    for (const selector of [".pkPending polygon", ".pkApproved polygon", ".aiVm polygon", ".lcCore polygon", ".lcGhostBox polygon"]) {
      expect(day.indexOf(selector), `${selector} 應排在通用 .isoBox polygon 之後`).toBeGreaterThan(genericIsoBox);
    }

    expect(ruleBody(day, "\\.pkPending polygon")).toContain("fill: var(--landing-pending)");
    expect(ruleBody(day, "\\.pkPending polygon")).toContain("stroke: rgba(10, 14, 24, 0.45)");
    expect(ruleBody(day, "\\.pkApproved polygon")).toContain("fill: var(--landing-approve)");
    expect(ruleBody(day, "\\.aiVm polygon")).toContain("fill: var(--landing-approve)");
    expect(ruleBody(day, "\\.lcCore polygon")).toContain("fill: var(--landing-flow-in)");
    expect(ruleBody(day, "\\.lcGhostBox polygon")).toContain("stroke: var(--landing-approve)");
    expect(ruleBody(day, "\\.lcGhostBox polygon")).toContain("stroke-dasharray: 3 3");
    expect(ruleBody(day, "\\.lcGhostBox polygon")).not.toContain("#f2f6fd");
  });

  test("玻璃範本、AI 分數柱與車輛的日間頂面維持各自顏色,不變成通用不透明白", () => {
    expect(day.indexOf(".lcTemplate .faceTop")).toBeGreaterThan(genericFaceTop);
    expect(ruleBody(day, "\\.lcTemplate \\.faceTop")).toContain("fill: rgba(43, 125, 224, 0.28)");
    expect(ruleBody(day, "\\.lcTemplate polygon")).toContain("stroke: var(--landing-flow-in)");

    const barTop = ruleBody(day, "\\.aiBar \\.faceTop");
    const winTop = ruleBody(day, "\\.aiBarWin \\.faceTop");
    expect(barTop).toContain("fill: #cbbcff");
    expect(winTop).toContain("fill: #d4fff0");
    expect(barTop).not.toBe(winTop);

    const carTops = {
      car: "#56719f",
      carCab: "#b9d0f2",
      carBlue: "#4d6cae",
      carPurple: "#6d5a92",
      carTeal: "#47797a",
    };
    for (const [name, color] of Object.entries(carTops)) {
      const body = ruleBody(day, `\\.${name} \\.faceTop`);
      expect(body, `${name} 頂面應是 ${color}`).toContain(`fill: ${color}`);
      expect(body).not.toContain("#f2f6fd");
    }
  });
});

describe("日間座位與 network 光幕的狀態覆寫(L-025)", () => {
  test("日間＋運鏡關閉時座位亮滿,規則排在日間 .seat 之後", () => {
    const combined = '.landing[data-mode="day"].noMotion .seat';
    const index = scss.indexOf(combined);
    expect(index, "應有日間＋noMotion 的座位規則").toBeGreaterThan(-1);
    expect(index).toBeGreaterThan(scss.indexOf(".seat { fill: #b9c9e4; }"));
    expect(scss.slice(index, index + 80)).toContain("fill: #b7d3ff");
  });

  test("日間＋network 段時光幕增亮到 0.2,規則排在日間 .fwCurtain 之後", () => {
    const combined = '.landing[data-mode="day"][data-active="network"] .fwCurtain';
    const index = scss.indexOf(combined);
    expect(index, "應有日間＋network 的光幕規則").toBeGreaterThan(-1);
    expect(index).toBeGreaterThan(scss.indexOf(".fwCurtain { fill: rgba(43, 125, 224, 0.12); }"));
    expect(scss.slice(index, index + 110)).toContain("rgba(43, 125, 224, 0.2)");
  });
});

describe("日文頂列在 360px 寬塞得下(L-912)", () => {
  test("400px 以下再收緊品牌、按鈕與間距,並排在行動版規則之後", () => {
    const narrowIndex = scss.indexOf("@media (max-width: 400px)");
    expect(narrowIndex).toBeGreaterThan(scss.indexOf("@include respond-below(md)"));
    expect(narrowIndex).toBeLessThan(scss.indexOf("@media (prefers-reduced-motion: reduce)"));

    const narrow = scss.slice(narrowIndex, narrowIndex + 800);
    expect(narrow).toContain(".topBar");
    expect(narrow).toContain("padding: 10px");
    expect(narrow).toContain("font-size: 15px");
    expect(narrow).toContain(".topActions { gap: 4px; }");
    expect(narrow).toContain(".langBtn");
    expect(narrow).toContain("padding: 3px 6px");
    expect(narrow).toContain(".topContact");
    expect(narrow).toContain("padding: 6px 10px");
    // 兩組按鈕都降到 12px:日文聯繫鈕六個全形字才不超過 360px
    expect(narrow.match(/font-size: 12px/g)).toHaveLength(2);
  });
});
