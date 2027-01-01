---
description: "SkyLab 前端的樣式規範：SCSS Modules、色彩系統與主題變數、共用 mixin、圖示、命名、頁面版面、元件慣例、動畫與深色模式。"
---

# SkyLab Frontend — 樣式規範

> 本文件說明前端樣式架構與撰寫規範，適用於前端所有頁面與元件：新頁面、元件都應遵循此指南，確保視覺與程式碼風格一致。若想自行變更 `_variables.scss`、`_themes.scss` 兩個檔案，請事先與前端討論。

> **真元件對照頁 `/dev/style`**：`cd frontend && bun run dev` 後開 `http://localhost:5173/dev/style`。本文每一條規範都用真元件渲染，旁邊標元件路徑與 mixin 名稱，頂欄可切亮／暗、介面風格與語言；只在開發模式註冊（`import.meta.env.DEV`），正式 build 不含這頁，不需登入、不打後端。claude.ai 的「樣式對照」「流程對照」Artifact 仍並存：真元件頁永不過時，Artifact 不用登入可給組員看。

---

## 目錄結構

```
src/assets/styles/
├── global.scss       # 全域樣式入口（@use themes、backgrounds、reset；全頁背景層、toast 樣式）
├── _themes.scss      # CSS 自訂屬性（亮色 / 深色主題）
├── _backgrounds.scss # 背景花色，由 body[data-bg] 切換
├── _variables.scss   # SCSS 結構變數（間距、字體、斷點、圓角）
├── _mixins.scss      # 可重用的 SCSS mixin
└── _reset.scss       # CSS Reset
```

元件 / 頁面的樣式請以 **CSS Modules** 撰寫，放在元件旁：

```
src/pages/personal/resources/
├── ResourcesPage.jsx
└── ResourcesPage.module.scss   ← 與元件同名，同目錄
```

---

## 在 SCSS Module 中使用共用變數與 mixin

`vite.config.js` 已透過 `css.preprocessorOptions.scss.additionalData` 對**所有** SCSS 檔全域注入：

```scss
@use "@/assets/styles/variables" as *;
@use "@/assets/styles/mixins" as *;
```

因此 `.module.scss` 內可直接使用 `$spacing-*`、`$font-size-*`、`@include flex-center` 等，**不需要（也不應）在檔案開頭手動再加 `@use variables / mixins`**——手動引入是冗餘的。舊檔殘留的手動引入無害，重構經過時順手移除即可。

> 注意：全域注入僅涵蓋 `variables` 與 `mixins` 兩檔；`_themes.scss` 的顏色是 CSS 自訂屬性（`var(--color-*)`），本來就不需引入。

---

## ⚠️ 變數使用原則

**禁止在元件 SCSS 中自行新增新的 SCSS 變數或 CSS 自訂屬性。**

請優先查閱並沿用 `_variables.scss`（間距、字體、圓角等）與 `_themes.scss`（顏色）中已定義的變數。若確實找不到對應的變數，應先討論是否有必要加入全域定義，而非在元件內自行宣告。

---

## 顏色系統

**所有顏色一律使用 `_themes.scss` 中定義的 CSS 自訂屬性**，不可在元件 SCSS 內直接寫死 HEX 色碼。狀態色也一律走 `--color-success` 等變數（僅下方明列的例外可寫死色碼）。

### 主要變數

#### 背景
| 變數 | 用途 |
|------|------|
| `--color-bg-base` | 頁面底色 |
| `--color-bg-gradient-blue/yellow/green` | 三色暈染背景漸層 |

#### 表面
| 變數 | 用途 |
|------|------|
| `--color-surface` | 卡片、面板背景 |
| `--color-surface-glass` | 毛玻璃效果背景 |
| `--color-surface-glass-border` | 毛玻璃邊框 |
| `--color-sidebar` | 側邊欄背景 |

#### 品牌色
| 變數 | 用途 |
|------|------|
| `--color-primary` | 主色（藍紫） |
| `--color-primary-dark` | 深色主色（**僅作底色**，如 primary 按鈕 hover；深色模式仍為深色，當文字會不可讀）|
| `--color-primary-light` | 淺色主色 |
| `--color-primary-on-surface` | 品牌色**文字／邊框**用；亮暗兩色都達 AA。勿與 `--color-text-primary` 混淆（語序相反、兩者皆為藍色）|

#### 文字
| 變數 | 用途 |
|------|------|
| `--color-text` | 一般文字 |
| `--color-text-primary` | 標題、強調文字 |
| `--color-text-secondary` | 次要文字 |
| `--color-text-muted` | 輔助說明、placeholder |
| `--color-text-on-primary` | 主色背景上的文字（白色，主色偏亮時為深墨色） |
| `--color-text-on-danger` | 紅色（危險）背景上的文字（固定白色） |

#### 邊框與互動
| 變數 | 用途 |
|------|------|
| `--color-border` | 一般邊框 |
| `--color-divider` | 分隔線 |
| `--color-hover` | Hover 背景 |
| `--color-row-hover` | 表格列 hover 背景（比 `--color-hover` 深，避免與表頭同色） |
| `--color-track` | 進度條、量表的軌道（還沒填滿的部分）：muted 文字色 28%，亮暗與自訂主色都看得到。不要用 `--color-hover` 當軌道：自訂主色的淺色 hover 會等於頁面底色，軌道在卡片上幾乎看不見 |
| `--color-overlay` | Modal 遮罩：淺色模式從深陰影色衍生（壓暗後取 25%），自訂主色時跟著換色調；深色模式固定黑 60%。不要寫死帶色相的遮罩，暖色主題下毛玻璃對話框會透出藍色 |

#### 陰影
| 變數 | 用途 |
|------|------|
| `--shadow-sm` | 細微陰影 |
| `--shadow-md` | 中等陰影（卡片） |
| `--shadow-lg` | 大陰影（Dialog） |
| `--shadow-glass` | 毛玻璃陰影 |

專用色票各自只給一個元件用：`--color-flow-*`（拓撲畫布，見「卡片」）、`--color-code-*`（範例程式碼，見下方例外）、`--color-terminal-*`（首頁機器卡的終端輸出）、`--color-folder-*`（快速練習資料夾）、`--color-kind-shared`（機器來源徽章 `MachineKindBadge`）。

### 狀態色

前端使用以下五種語意顏色，**黃橙色僅限「待審核 / pending」語意，不作為警示色**——警示、錯誤一律紅色，統一走 `--color-danger`（不另設 `--color-warning`）：

| 變數 | 亮色值 | 深色值 | 語意 | 使用情境 |
|------|--------|--------|------|----------|
| `--color-success` | `#28a745` | 同左 | 🟢 正常 | 運行中、已連接、成功 |
| `--color-info` | `#2b4d98` | `#89a5e0` | 🔵 一般 | 進行中、說明、一般標記 |
| `--color-pending` | `#d97706` | `#f59e0b` | 🟠 待審核 | 待審核、草稿、排程中、等待處理 |
| `--color-danger` | `#dc3545` | 同左 | 🔴 危險 | 錯誤、失敗、危險操作 |
| `--color-status-neutral` | `#6b7280` | `#9ca3af` | — | ⚫ 未啟用 | 已停止、已暫停、disabled |

危險操作的 hover 加深色用 `--color-danger-dark`（`#b91c1c`）。

> **例外**：終端機式的內容面固定深色、不隨主題切換——VNC / xterm 畫面底（ConsoleDialog、Classroom 的 `#1e1e1e`），以及錯誤頁插圖的白底（`NotFoundPage` 的雲朵、`CrashState` 的應用程式視窗、`ConnectionLostState` 的雲與視窗皆為 `#fff`，內部色塊也跟 `#fff` 混色——插圖在亮暗主題是同一張圖，亮色模式靠 drop-shadow 描輪廓）。
>
> **例外**：範例程式碼區塊（AI API 快速開始的程式碼範例、API 聊天回覆裡的程式碼區塊）固定深底、不隨主題切換，比照 VS Code 深色編輯器；色票統一用 `_themes.scss` 的 `--color-code-*`（bg／header／border／hover／text／muted），不要在頁面裡另寫一組深色。
>
> **例外**：Gateway 頁的類 VSCode 設定檔編輯器（`ConfigCodeEditor.module.scss`）整組寫死 vs-dark 色票（`#1e1e1e`、`#252526`、`#007acc` 等）與 13px/12px 字級，刻意不隨主題切換——外框需與 Monaco `theme="vs-dark"` 一致，模擬 VSCode 視窗本身即為獨立配色的容器。

#### 狀態 Badge 的標準寫法

新程式一律用共用元件 `components/StatusBadge`，不要再在頁面 SCSS 手抄色調類別：

```jsx
<StatusBadge tone="success" icon="check_circle">已通過</StatusBadge>
```

- `tone`：`success`／`danger`／`info`／`pending`／`muted`，外加 `primary`（「老師有回覆」這類非狀態的主色標記）。
- `icon` 選填，放在文字前面；旁邊已經有同義的狀態圖示（例如列首的打勾、檢查點標題列的圖示）就不要再放。
- `className` 只拿來放位置（grid 欄位、對齊），不要覆寫顏色。
- 同一個狀態在不同頁面要長得一樣：AI 導師檢查的老師端（導師核查）和學生端（週次頁、課程頁）已經共用同一組 tone 與圖示，例如「待老師確認」兩端都是 `pending`＋`person_search`。

還沒換成元件的舊頁面仍是下面這套手寫法（膠囊外形與字級由 `@include badge-base;` 提供：inline-flex、膠囊圓角、12px／500、不換行，再加上內距與其中一組顏色），之後逐批改用元件：

```scss
.badge_success { background: color-mix(in srgb, var(--color-success) 12%, transparent); color: var(--color-success); }
.badge_info    { background: color-mix(in srgb, var(--color-info)    12%, transparent); color: var(--color-info); }
.badge_pending { background: color-mix(in srgb, var(--color-pending) 12%, transparent); color: var(--color-pending); }
.badge_danger  { background: color-mix(in srgb, var(--color-danger)  12%, transparent); color: var(--color-danger); }
.badge_muted   { background: color-mix(in srgb, var(--color-status-neutral) 12%, transparent); color: var(--color-status-neutral); }
```

> 一律用 `var(--color-*)`，不要把狀態色寫死成 HEX——深色模式的 info / pending 亮色值才吃得到。

> **徽章一律不加外框**：只用「狀態色 12% 淡底＋狀態色文字」，不要再加 `border`（實線、虛線都不要）。狀態、類型、範圍這類膠囊標籤都算徽章，非狀態的中性標籤用上面的 `badge_muted`。疊在畫布等會透出底圖的地方時，淡底改混 `var(--color-surface)`（`color-mix(in srgb, <色> 12%, var(--color-surface))`）讓它不透明，仍然不加框。
> 分頁、SegmentedControl、Stepper 的選中框不在此列。

---

## SCSS 變數（\_variables.scss）

### 間距

```scss
$spacing-4: 4px   $spacing-8: 8px   $spacing-16: 16px
$spacing-24: 24px  $spacing-32: 32px  $spacing-48: 48px
```

### 字體大小

```scss
$font-size-10: 10px   $font-size-12: 12px   $font-size-14: 14px   $font-size-16: 16px
$font-size-18: 18px   $font-size-24: 24px   $font-size-28: 28px   $font-size-32: 32px
```

> `$font-size-10` **僅限資料密集區**（密集網格、卡片 meta 列）的次要標籤使用；一般內文、說明文字最小 `$font-size-12`。

### 字重

```scss
$font-weight-400: 400   $font-weight-500: 500   $font-weight-700: 700
```

### 圓角

```scss
$radius-8: 8px   $radius-12: 12px   $radius-16: 16px   $radius-pill: 999px
```

### 動畫

```scss
$transition-base: 0.2s ease   $transition-slow: 0.3s ease
```

### 斷點

```scss
$breakpoint-sm: 576px   $breakpoint-md: 768px
$breakpoint-lg: 992px   $breakpoint-xl: 1200px
$breakpoint-sidebar: 1024px   // 側邊欄在抽屜與固定欄之間切換的寬度
```

### 其他

```scss
$font-family-base   $line-height-base: 1.6   $form-control-padding-x: 12px
$font-family-mono   // 指令、程式碼、原始輸出；不要只寫 monospace（Windows 繁中會落到細明體）
$header-height: 60px   $sidebar-width: 260px   $sidebar-width-collapsed: 72px
$content-padding: 40px   $container-max-width: 1200px
$z-ai-assistant: 2000   $z-screen-dialog: 2100   // 見 z-index 層級
```

---

## Mixin（\_mixins.scss）

### Flex 排版

```scss
@include flex-center;    // display:flex; align-items:center; justify-content:center
@include flex-between;   // display:flex; align-items:center; justify-content:space-between
@include flex-column;    // display:flex; flex-direction:column
```

### 文字截斷

```scss
@include text-truncate;     // 單行截斷＋省略號
@include text-clamp(3);     // 多行截斷（預設 2 行）
```

### 容器

```scss
@include container;   // max-width: 1200px; margin-inline: auto; padding-inline: 16px
```

### 毛玻璃效果

```scss
@include glass-surface;                                // 預設玻璃陰影 var(--shadow-glass)
@include glass-surface($shadow: var(--shadow-sm));    // 換陰影
@include glass-surface($shadow: none);                // 不輸出 box-shadow
@include glass-surface(8px, 1.2);                     // 固定濾鏡參數（不跟隨風格切換，特殊情況才用）
@include popover-glass;                               // 浮層選單與側欄彈出：glass-surface＋shadow-lg，液態／深色液態加重
```

玻璃表面的 backdrop-filter 一律走 `var(--glass-backdrop-filter)`
（sidebar 用 `var(--sidebar-backdrop-filter)`），讓「液態玻璃」等
風格變體能整體換濾鏡——**不要在元件裡寫死 `blur(12px) saturate(1.4)`**。

### 響應式斷點

```scss
@include respond-to(md) {
  // min-width: 768px 時套用
}
@include respond-below(md) {
  // 小於 768px 時套用（max-width: 767.98px）
}
```

新版面一律 mobile-first，用 `respond-to`。`respond-below` 是給既有的 desktop-first 版面用的：反轉成 mobile-first 成本太高時，用它取代直接寫 `max-width` media query，讓斷點對齊共用級距。

---

## Icon 使用規範

**所有 Icon 一律透過 `MIcon` 元件呼叫，預設為 outlined 風格**；需要實心（filled）時傳 `filled` prop，不要自己換 class。

```jsx
import MIcon from "../components/MIcon";

<MIcon name="search" size={16} />          {/* material-icons-outlined（預設） */}
<MIcon name="star" size={16} filled />     {/* material-icons（filled，特別強調時才用） */}
```

- 字型是 Material Icons（`@material-design-icons/font`），不是 Material Symbols。Icon 名稱請到 [Material Icons 圖示集](https://fonts.google.com/icons?icon.set=Material+Icons) 查詢（outlined 與 filled 同名）；只有 Material Symbols 才有的名稱會直接顯示成文字
- 禁止直接使用 `<span className="material-icons">`、`material-icons-outlined` 或其他 Icon 庫
- 禁止使用 SVG inline、emoji、或其他圖示系統混搭

---

## 命名規範

### CSS Modules 類別名稱

使用 **camelCase**：

```scss
.cardHeader { }
.statusDot  { }
.headerBtn  { }
```

### BEM 風格的子變體

用底線 `_` 區隔變體，而非 BEM 的 `--`：

```scss
.badge_success { }
.badge_danger  { }
.dot_connected { }
.dot_error     { }
```

### 動畫 / 狀態後綴

| 後綴 | 用途 |
|------|------|
| `Out` | 元素離場動畫（如 `.powerMenuOut`） |
| `Active` | 主動選中狀態（如 `.tabActive`）；能用 `aria-selected`、`aria-expanded` 表達的狀態優先寫在屬性選擇器 |
| `Disabled` | 禁用樣式（優先用 CSS `:disabled` 偽類） |

---

## 頁面版面（Page Layout）

**頁面根容器（`.page`）一律滿寬**：不設 `max-width`、不使用 `margin: 0 auto` 置中，讓內容吃滿 DashboardLayout 的內容區。全站頁面留白因此一致，寬螢幕下不會出現「某些頁置中留白、某些頁滿寬」的落差。

標準寫法：

```scss
.page {
  @include flex-column;
  gap: $spacing-24;
  padding: $spacing-8 $spacing-16;
  flex: 1;

  @media (min-width: $breakpoint-sidebar) { padding: 0; }
}
```

> **例外**：表單型窄頁可限制寬度——輸入欄位拉滿寬螢幕反而難用。這類例外限於「單欄表單」頁面，一般內容頁請維持滿寬。

---

## 元件樣式慣例

### 卡片（Card）

```scss
.card {
  @include glass-surface;
  border-radius: $radius-16;
  @include flex-column;
  overflow: hidden;
}
```

- 可點卡片的 hover 只給淡底（`background: var(--color-hover)`）或陰影／上浮，並保留 `transition` 淡入淡出；**不改邊框色**，藍框只留給「選中／目前」狀態（如分頁 active、流程目前步驟）
- 「選中／目前」分兩層，不要混用：
  - **導覽層級**（側欄、`SegmentedControl` 的選中段）：實心主色＋白字。每一層只有一個，標籤短
  - **分頁**（`Tabs`）：選中的圖示方塊換主色實心、字加粗，不鋪整段底色。刻意跟整段填滿的分段切換長得不一樣，同一列並排也分得出「換內容」與「篩選」
  - **內容清單的目前項目**（主從版面左側清單裡、右側正在顯示的那一列，例如 AI 導師檢查的週次清單、申請審核清單、建班時選的教學環境）：`@include item-current;`，8% 主色淡底＋左側 3px 主色條，**不圍框**。淡底單獨跟 hover 的淺藍分不開，主色條才是記號；刻意比導覽輕一階，才不會跟同頁的主要按鈕搶。列本身是白底卡片時傳 `item-current(var(--color-surface))`
- 兩三個字的短選項並排二選一／多選一，一律用 `SegmentedControl`（例如申請表的預約／立即、課堂監看切換機器），不要手寫一排按鈕；切換整塊內容的分頁改用 `Tabs`（見「分頁（Tabs）」）。寬度跟著內容走，放進直排容器也不會被拉滿（軌道後面空一大截）；要撐滿用 `fullWidth`，頁面不用再補 `align-self: flex-start`。放不下時自動收成下拉（一顆顯示目前選項的按鈕，點開是共用的 `ListboxPopover`），外層變寬、放得下再展開回分段，字不會被切掉；頁面不用再加 `overflow-x`
- 帶色票、說明或自己有框的選項鈕（外觀設定、機器範本可見範圍）：選中用 `@include option-selected;`，主色框＋8% 淡底＋主色字。這是「選項」，跟清單的目前項目不同，可以有框
- 展開不是選中：展開的卡片只加深陰影（`var(--shadow-md)`），框色不變；只有一項、沒得選的資訊列不要掛選中樣式
- 淡底不要用 `linear-gradient` 疊層：漸層無法 transition，hover 會瞬間跳色
- 玻璃卡裡的內容區塊（資訊欄位、備註框、程式碼／日誌／金鑰等 `pre`、清單列、統計格）一律 `background: var(--color-surface)`（白）＋ `1px solid var(--color-border)`；不要鋪 `--color-hover`、`--color-bg-base` 等主色系淺藍。它們跟著主色走，使用者換了背景色，疊在透出背景的玻璃上就會糊。淺藍只留給 hover／選中狀態、按鈕、徽章、提示框
- 警示提示塊（對話框或卡片裡講「按下去會發生什麼」，例如會自動重新開機、未存檔的工作會遺失）用 `@include warn-notice;`：白底＋`1px solid var(--color-border)`，**紅色只在 `warning` 圖示**，文字維持一般顏色。橘色只給待審核語意，不用在警示；也不要鋪紅色淡底或加紅框，提醒的語氣不要壓過旁邊的主要動作鈕。結構是 `<p><MIcon name="warning" size={16} /><span>說明</span></p>`
- 提示框的例子是老師回覆 `components/TeacherReplyNote`（主色 6% 淡底＋30% 主色框、圓角 12、34px 主色圓頭像）：學生週次頁完整顯示、學生首頁本週卡傳 `clamp={2}` 只留兩行摘要，兩頁共用同一組數值，不要在頁面另抄一套
- 拓撲畫布（React Flow）不在白底規則內：底色、框線、陰影一律用畫布專用 token `background: var(--color-flow-bg)`、`1px solid var(--color-flow-border)`、`box-shadow: 0 4px 24px var(--color-flow-shadow)`，防火牆頁、課程環境編輯器、資源詳情、班級上課環境的唯讀拓撲都同一組

### Dialog / Modal

新對話框**一律用共用的 `<Modal>`**（`components/Modal/Modal`），不要再手寫遮罩與卡片。它統一處理
portal 到 body、遮罩與進出場動畫、`role`／`aria-modal`／`aria-labelledby`、Esc 與點遮罩關閉（`busy` 時不關；疊兩層只關最上層）、
開啟時焦點移進對話框並在關閉後還原、Tab 鎖在對話框內、鎖住底下頁面捲動：

```jsx
const presence = useDialogPresence(show);
{presence.open && (
  <Modal
    as="form" onSubmit={submit}          // 表單型才傳
    closing={presence.closing} onClose={() => setShow(false)} busy={saving}
    title="重設密碼" description="新密碼只會顯示一次"
    size="sm"                            // sm 400／md 640／lg 1100／xl 1280；錯誤 log 等寬內容用 log（560）
    closeButton                          // 欄位多的表單：標題列帶 ×、內容區自己捲、按鈕列固定在底部
    actions={<><button …>取消</button><button type="submit" …>送出</button></>}
  >
    …欄位…
  </Modal>
)}
```

- 精簡卡（預設）：確認框、命名框、小表單；`closeButton` 版：欄位多的表單（如連線對話框），內容只有一兩句的提醒（如工作階段提醒）可加 `dividers={false}` 拿掉標題列與按鈕列的分隔線；`bare`：只給外框，標題列與內容自己排
- 終端機、VNC 這類 AI 讀不到的畫面用 `layer="screen"`（通常搭 `bare`）：蓋過 AI 助手、不讓位；鍵盤全部交給畫面，Esc 不關、Tab 不鎖（Tab 補全、vim 的 Esc 才能用）。全螢幕要的對話框本體用 `ref` 拿。誤點旁邊就會打斷操作的畫面（終端機）另外傳 `backdropClose={false}`：點遮罩不關、焦點也不會跑掉，只能用畫面自己的 × 關
- 終端機與 VNC 控制台拆成外框與本體：`TerminalDialog`／`VncDialog` 只是 `Modal` 外框，`TerminalConsole`／`VncConsole`（標題列加畫面，自己沒有外框）同時嵌在資源詳情頁的「畫面」分頁。主控台的新行為要寫在本體，兩邊才會一起有。包住本體的外框要是直欄的 flex 容器並給定高度
- 導覽用的 `data-guide` 等屬性直接傳給 `Modal`（掛在對話框本體），×、按鈕列分別用 `closeProps`、`actionsProps`
- 前端所有對話框都建在 `Modal` 上，包括 `useConfirm`、`ConnectionDialog` 與終端機／VNC／課堂觀看畫面；不要再手寫遮罩
- Esc（疊好幾層只關最上層）、Tab 鎖定、焦點移入與還原寫在 `hooks/useDialogKeyboard`，`Modal` 用的就是它。不是 `Modal` 但會蓋住整頁的東西（AI 助手的覆蓋模式）也用這個 hook，不要自己寫按鍵處理
- 寬度分級（`size`）：確認框／命名框 `sm` 400px；小型單欄表單 `md` 640px；一般 `lg` 1100px；寬版（如 VNC）`xl` 1280px；錯誤 log 等寬內容 `log` 560px
- 高度：`Modal` 卡片最高 `90vh`；畫面型對話框（VNC／終端機主控台、課堂觀看）自己把高度固定在 `88vh`
- 全螢幕：可以全螢幕的對話框用 `:fullscreen` 偽類設 `max-width: 100%; height: 100%; border-radius: 0`（見 `ConsoleDialog.module.scss`）
- 遮罩：`var(--color-overlay)` 加 `backdrop-filter: blur(4px)`、`z-index: 300`，portal 到 `document.body`：祖先有 `backdrop-filter`／`transform` 時，`position: fixed` 會被困在那一層、蓋不滿整個畫面。AI 助手面板開著時，遮罩會讓出面板的寬度（`dialog-overlay-avoid-ai`），對話框改在剩下的空間置中
- AI 助手在 ≥1440 時跟頁面並排、<1440 時蓋在畫面上。頁面自己有對話欄（例如 AI 導師檢查的檢查助理）時，掛載期間呼叫版面 context 的 `setAssistantOverlay(true)`、卸載時還原：AI 助手改用覆蓋層開啟，不擠窄版面、也不會兩個輸入框並排
- 卡片陰影：精簡卡用 `glass-surface` 預設陰影；`closeButton` 版用 `var(--shadow-lg)`，浮在遮罩上比較突出
- 危險操作的確認傳 `role="alertdialog"`（`useConfirm` 已經這樣做）

#### 確認彈窗（全站統一）

危險操作／二選一確認**一律用共用的 `useConfirm()`**（`components/ConfirmDialog/ConfirmProvider`），
不要在頁面內自建本地 ConfirmModal：

```jsx
const confirm = useConfirm();
if (!(await confirm({ title, message, confirmText, danger: true }))) return;
// …按下確認後彈窗即關閉，進度用按鈕 disabled + toast 呈現，不在彈窗內轉圈
```

外觀來自 `Modal` 的精簡卡：400px 的毛玻璃卡、`$spacing-24` 內距，標題／內文／按鈕列之間的間距全交給 `$spacing-16` 的 gap，不用 margin。

- 標題：`$font-size-16` / `$font-weight-700`，danger 帶紅色 `warning` 圖示、一般帶琥珀色 `help` 圖示
- 內文：`$font-size-14` 次要色，加 `overflow-wrap: anywhere`（常插入主機名稱等連續長字串）
- 進出場：遮罩 fadeIn 0.15s、卡片 slideUp 0.18s，Esc 可關閉

#### 移到資源回收桶之後的提示

刪除是「移到資源回收桶」的功能，成功後**一律用共用的 `useTrashedToast()`**（`hooks/useTrashedToast`），不要各頁自己寫 `toast.success("已移到資源回收桶")`：

```jsx
const trashedToast = useTrashedToast();
trashedToast({ items: [{ kind: "template", id: template.id }], name: template.name });
// 批量：items 放所有成功移進回收桶的項目，不給 name，提示寫「已將 N 筆移到資源回收桶」
```

- 文字統一成「已將「名稱」移到資源回收桶」，旁邊一顆「復原」；提示停 8 秒（滑鼠停在上面暫停倒數）
- 按「復原」直接從回收桶還原（逐筆），成功後全站查詢失效、東西回到原本的清單；畫面自己存了一份資料的（編輯器、對話框）傳 `onRestored` 重抓
- `kind`／`id` 跟資源回收桶 API 一致；後端刪除回應沒帶回收桶 id 的（例如備份要回 `trash_id`），先讓後端回傳再接
- 直接刪除、不進回收桶的（平台沒登記的機器、快照）照舊用一般 toast，不放「復原」
- toast 上的按鈕配色（`global.scss`）：結果型 toast（success／error／warning／info）的動作鈕跟著 toast 的語意色走——語意色字＋同色 14% 淡底，不放實心主色鈕（綠色成功提示裡一顆實心藍鈕會撞色）；無型別的詢問型 toast（桌面通知「允許」）要使用者做決定，維持實心主要鈕

### 按鈕

按鈕一律使用 `_mixins.scss` 的按鈕 mixin 組（六款），**不要在頁面內重抄整組樣式**：

```scss
.btnPrimary       { @include btn-primary; }        // 主要動作：每個畫面至多一顆
.btnSecondary     { @include btn-secondary; }      // 並列的一般動作、返回
.btnDanger        { @include btn-danger; }         // 只用在確認彈窗／最終確認步驟
.btnDangerOutline { @include btn-danger-outline; } // 頁面內破壞性動作的「入口」，點了才進 useConfirm
.btnGhost         { @include btn-ghost; }          // 低強調輔助動作：淡底文字鈕（平常即有 --color-hover 淡底，hover 深一階）
.btnGhostDanger   { @include btn-ghost($danger: true); }  // 淡紅底紅字變體（窄空間的刪除）
.iconBtn          { @include btn-icon; }           // 32×32 圖示鈕，JSX 必帶 aria-label
.iconBtnDanger    { @include btn-icon($danger: true); }   // 未 hover 前文字即為紅色
.menuBtn          { @include btn-icon-secondary; } // 表格列的動作選單鈕（白底描邊），icon 一律 more_vert（⋮）；選單開著（aria-expanded="true"）時維持 hover 樣子
.rowBtn           { @include btn-secondary; @include btn-row-compact; } // 表格列／卡片上跟 ⋮ 並排的文字鈕：高度壓到 32px，危險款換成 btn-danger-outline
.dialogClose      { @include btn-dialog-close; }   // Dialog 專用右上關閉鈕：同 btn-icon($danger: true)，僅未 hover 無底色
```

- 共用基底（mixin 內建）：高 36px、圓角 `$radius-8`、字級 14／500、
  hover 一律 `:not(:disabled)`、disabled 一律 `opacity: 0.5; cursor: not-allowed`
- 頁面差異（寬度、margin、grid 位置）寫在 `@include` 之後；要更矮更小請先問是不是真的需要。
  唯一的例外是表格列／卡片上跟 ⋮ 並排的文字鈕：疊一層 `btn-row-compact`（32px、字級 13），不要自己寫高度
- ⋮ 的「選單開著」不用另加 class：觸發鈕帶 `aria-expanded`，`btn-icon-secondary` 會自己顯示成按下的樣子
- 既有頁面的「修飾類」家族（如表格列的 `.actionBtn.actionBtnDanger`）維持基類＋修飾寫法，
  但危險修飾類**未 hover 前文字就要是紅色**，且 hover 同樣必加 `:not(:disabled)`
- 下拉選單裡的危險項（PowerMenu、頁首的 ⋮ ActionMenu）屬選單樣式，不在此六款之列

#### 滑過才浮出的控制項

列尾的刪除鈕、側邊欄的釘選鈕、拓撲節點的連接點這類「平常隱形、滑到那一列才出現」的控制項，
隱形一律用 `@include reveal-on-hover`，浮出條件照舊寫在呼叫端（父層 `:hover`／`:focus-within` 時 `opacity: 1`）：

```scss
.removeBtn { @include btn-icon($danger: true); @include reveal-on-hover; }
.row:hover .removeBtn,
.row:focus-within .removeBtn { opacity: 1; }
```

- mixin 只在能滑過的裝置（滑鼠、觸控板，`(hover: hover)`）把它藏起來；觸控裝置沒有滑過，一律常駐顯示
- **不要直接寫 `opacity: 0` 再用 `:hover` 拉回 1**：iOS（iPhone／iPad）點下去時，若 hover 會讓隱藏的東西浮出來，
  第一下只會被當成 hover，要再點一下才算點擊——整列、整個節點、整個側邊欄項目都會變成要點兩下
- 用 JS 狀態做的滑過效果同理（例如拓撲連線滑過才出現標籤）：用 `onPointerEnter`，`pointerType` 是 `touch` 時不設 hover 狀態
- 觸控裝置上不需要的控制項可以整顆收掉（`@media (hover: none) { display: none; }`），例如側邊欄未釘選的釘子：
  新增釘選留給有滑鼠的裝置，已釘選的照常顯示、點了取消

#### 聊天面板（AI 助手、檢查表助理）

兩個聊天面板的標頭圖示鈕、圓角輸入框與送出／附件鈕共用同一組 mixin，不要各自手抄：

```scss
.headerBtn { @include chat-header-btn; }                      // 34px 圓形、平常無底色，hover 淡底
.composer  { @include chat-composer; }                        // 圓角輸入框：textarea 隨內容長高、約 7 行停住在框內捲動，聚焦只換邊框色
.composer  { @include chat-composer($padding: 6px); }         // 兩側都放圓鈕時內距收成 6px
.send      { @include chat-composer-btn; }                    // 36px 主色實心送出鈕
.attach    { @include chat-composer-btn($primary: false); }   // 36px 無底色附件鈕
```

- AI 回覆的 markdown 一律用 `components/Markdown`（AI 助手、PVE 診斷助手、AI API 聊天共用），不要在頁面裡再 import `react-markdown` 或手寫一份 `.markdown` 樣式。清單符號、程式碼、表格、引用都在元件裡；外層訊息框只管字級、行高與文字顏色。`variant="compact"`（預設）給側欄與卡片裡的聊天，`variant="page"` 給整頁聊天（標題分級、深色程式碼區塊）。助手類讀得到畫面與機器資料、可能被帶歪，一律不傳 `trusted`：圖片不顯示、外部連結不能點；只有使用者自己的模型（AI API 聊天）傳 `trusted`，外部連結開新分頁
- 程式碼區塊要能複製時傳 `copyCode`（目前是 AI API 聊天）：右上角放複製鈕，滑過或聚焦區塊才浮出、觸控裝置常駐，鈕放在 `<pre>` 外層，程式碼橫向捲動時不跟著跑
- 複製一段文字一律用 `components/CopyButton`（28px 圖示鈕、平常無底色）：按下圖示換成打勾約 2 秒，名稱同時換成「已複製」，失敗才跳 toast；不另外跳成功 toast。深色程式碼區塊上傳 `tone="onCode"`
- 標頭只有圖示的「新對話」鈕用 `add_comment`，不要用 `refresh`（看起來像重新整理，全站也不放重新整理鈕）
- 回覆下方可點的卡片（相關頁面、流程步驟）共用同一款：白底細框、（序號）＋標題與一行說明，右邊的圖示說點了會怎樣（→ 換頁、⚙ 在助手裡就地完成）；hover 只換淡底，停用跟按鈕一樣 `.5`＋`not-allowed`。流程步驟的序號一律 1、2、3，就地完成的步驟也照排
- 快速回覆晶片只有最新一則回覆的能按；使用者往下問了之後，舊回覆的晶片停用，避免把舊答案重送一次
- 「正在查看○○」是一行 12px 的淡色小字，不加底色；查不到頁名就整行不顯示，不寫「SkyLab」
- AI 助手的覆蓋模式（< 1440 或頁面要求覆蓋）蓋住整頁，行為跟對話框一樣：`role="dialog"`＋`aria-modal`、Esc 關閉、Tab 鎖在面板裡、關閉後焦點回到章魚按鈕；鍵盤處理用 `hooks/useDialogKeyboard`（見「Dialog / Modal」）。並排停靠時頁面還能用，不鎖

#### 遠端畫面的標題列（終端機、控制台、教室觀看）

網頁終端機、VM 控制台、教室觀看三種畫面共用 `components/Console`，不要各自手抄標題列：

- `ConsoleHeader`：類型圖示、機器名稱、連線狀態（圓點＋文字）、動作鈕、×。標題只寫機器名稱，類型由圖示帶（滑過圖示看得到「終端機」，報讀時接在名稱前面）
- 動作鈕一律規範款：只有圖示的用 `btn-icon-secondary`（32×32、帶 `aria-label`），帶字的用 `btn-secondary`＋`btn-row-compact`（32px）。終端機的「清除畫面」「重設終端機」標 `danger`，維持紅字細框（同 `btn-danger-outline` 的配色、尺寸不變）；收進 ⋮ 時選項也是紅字
- 寬度不夠時（機器名稱被擠到要截字），標了 `collapsible` 的動作收進最後一顆 ⋮（共用 ActionMenu），全螢幕留在外面；放得下再自動展開。不用固定斷點，名稱長短不同收合時機也不同
- `keepFocus`：按鈕用滑鼠按時不搶走畫面的鍵盤焦點，按完直接繼續打字
- `ConsoleOverlay`：畫面還沒能看時的置中說明（連線中、連線失敗、連線已中斷），連不上與斷線一律帶「重新連線」，不寫「請重新整理」
- 畫面區是深底，顏色一律用 `--color-code-*`；xterm 的配色要在程式裡給，從色票讀出來

### 表單（Form）

表單欄位一律使用 `_mixins.scss` 的表單 mixin 組，**不要在頁面內另立一套字級與內距**：

```scss
.field { @include form-field; }                              // 標籤 + 控制項的直式容器
.field input, .field select, .field textarea { @include form-control; }
.fieldInvalid.fieldInvalid { @include form-control-invalid; } // 送出時未填的欄位
```

```jsx
<label className={styles.field}>
  <span>班級名稱</span>
  <input className={invalid ? styles.fieldInvalid : undefined} aria-invalid={invalid} … />
</label>
```

> **規則一**：控制項高度固定 36px、字級 14px，刻意與 `.btnPrimary` / `.btnSecondary`
> 一致——同一列的欄位與按鈕才會對齊。要更矮更小的表單請先問是不是真的需要，
> 不要在頁面裡改 `min-height` 或 `font-size`。
> 高度的算法跟按鈕相同：全站行高 1.6（14px 字 → 22.4）＋上下內距 6×2＋框 1×2 ≈ 36px。
> 內距寫成 8px 就會變 40px；外框在容器上的搜尋框用 `min-height: 36px`，不要寫 38px。
> 共用的 SegmentedControl 也固定 36px，跟欄位、按鈕放同一列不用另外鎖高度。

- 表單底部可以不填的設定（進階設定）收進共用 `components/Disclosure`：整行可點的白底細框列、14px／500，左邊選填圖示（主色）、右邊選填淡色說明（如「選填」）＋箭頭（展開轉半圈），內容接在列下方 16px、跟上方欄位對齊（不包進框裡），展開收合時高度與淡入淡出動畫由內建的 `Collapse` 負責。不要用瀏覽器原生 ▶ 三角形或手寫 `<details>`（內容會直接出現／消失、沒有動畫）；排版用 `className`（例如 `grid-column: 1 / -1`），欄位 grid 用 `bodyClassName`。建班精靈、首次設定精靈在用
- 補充資訊的行內收合（執行證據、錯誤詳情、工具紀錄、限制與錯誤代碼）用同一個元件的 `variant="inline"`：只有「文字＋向下箭頭」、沒有框，粗細 500、字級跟著外框（頁面用 `className` 設 12／14px），平常淡色、滑過或展開變主色，箭頭轉半圈；內容緊接在下面，間距由內容自己決定。AI 導師檢查、AI API 文件、AI 對話工具紀錄、當機畫面在用。卡片本身的收合標題（班級資訊卡、檢查項群組）結構不同，不套這個元件
- 展開的內容不接在收合列下面時（例如「顯示已失效的金鑰」把列併進上方表格，包不進收合元件裡），用按鈕版 `components/Disclosure/DisclosureToggle`（`open`＋`onToggle`），樣子同行內收合。「顯示更多／已失效」這類切換放在頁面底上，不要用淡底鈕：淡底鈕的色階是給白色卡片用的，低飽和主題（奶茶等）的頁面背景跟它的 hover 色幾乎一樣，滑過去按鈕會像消失
- 自己控制開合的區塊（卡片標題列收合、「預覽」晶片展開的清單）一律包 `components/Collapse/Collapse`（`open`），高度用 grid 0fr↔1fr 過渡、內容同時淡入淡出，收合後內容仍掛著但 `inert`；不要寫 `{open && …}` 直接掛載／卸載，那樣沒有動畫。放在有 gap 的 flex 欄裡要傳 `gap`（px），收合時才不會多留一段空白
- 成對的起訖時間（`input type="time"`）每格要約 130px 才放得下「下午 01:10」＋時鐘圖示；半欄放不下時讓那一列各佔整列（用卡片的 `@container`，不要讓時間欄縮到字被切掉）
- 上限、配額這類「數字或不限」的欄位用共用 `components/LimitField`：數字欄＋下面的「無限制」勾選（值 0，勾了數字欄停用、灰字寫「無限制」）。可以留空回到預設的欄位（使用者管理的個人覆寫）把 `fallback` 設成 `""`，`placeholder` 寫出留空時實際套用的值（「依角色預設（20）」），不要做「依預設／自訂／無限」三選一下拉。選填 `unit`（填了數字才在欄位右側顯示）與 `hint`（欄位下一行說明）。資源政策頁、使用者管理的 AI API 額度在用
> 放進 240px 以下的窄容器（側邊欄分頁）時用它的 `compact`（各段內距 8px）與 `fullWidth`（撐滿、各段平分）prop，
> 不要在頁面 SCSS 覆寫元件內部的按鈕。

> **規則二**：欄位怎麼排（幾欄、哪個跨欄）寫在頁面自己的 grid 上（`.formGrid`、
> `.createFormGrid`、`.fieldFull`），mixin 只負責欄位本身長什麼樣。

> **規則三**：一組「起—迄」的值是**一個**欄位，不是兩個。用 `.timePair` 這種
> 成對控制項，標籤寫「上課時間」，不要拆成「開始時間」「結束時間」兩個 `.field`。

> **規則四**：textarea 一律**固定高**——`_reset.scss` 已全域設 `resize: none`，
> 高度由 JSX 的 `rows` 或頁面 CSS 的 `height` / `min-height` 決定，元件內**不要再寫
> `resize`**。特殊情況（真的需要讓使用者拖高的長文編輯區）才在該頁明確寫回
> `resize: vertical`，讓例外看得見。
> 聊天輸入框、回覆欄這類「一行起跳、隨內容長高」的欄位用 `field-sizing: content` 加 `max-height`，
> 超過就在框內捲動；一樣不寫 `resize`。

### 開關（Switch）與勾選框

「立刻生效」的啟用／停用**一律用共用的 `Switch`**（`components/Switch/Switch`），不要再用開關圖示按鈕（`toggle_on` / `toggle_off`）或勾選框代替：

```jsx
<Switch checked={rule.enable !== 0} onChange={(next) => toggle(rule, next)} disabled={busy} ariaLabel={t("…enableSwitch")} title={t("…enableSwitch")} />
```

- **分工**：一切換就送出 → `Switch`；要按「儲存」才生效的表單欄位 → 勾選框（`.checkRow`）。看到開關就知道會立刻生效，兩者別混用
- 外觀：36×20 膠囊軌道＋16px 白色圓鈕，開＝`--color-primary`、關＝灰，是一個 `button role="switch"`
- 表格、清單列裡**只放開關本體，不寫「啟用」字樣**（欄名或列內容已交代控制什麼），改用 `ariaLabel`＋`title`；真的需要可見文字才給 `label`，寫「控制什麼」、不隨狀態改字
- 目前狀態由軌道位置與顏色表達；列表上停用的那一列，**狀態徽章直接換成紅色「停用」**（例如防火牆規則的「允許」換成「停用」），不另外並排「已停用」徽章
- 停用的那一列只淡化內容，**開關所在的操作欄不淡化**，才看得出能再打開
- 目前用在：資源詳情進階設定的防火牆規則、防火牆頁規則面板、「PVE 管理」頁的節點列表

### 表格（Table）

列表頁表格一律使用 `_mixins.scss` 的表格 mixin 組，**不要在頁面內重抄整組樣式**：

```scss
.tableWrap { @include table-wrap; }        // 玻璃容器 + 圓角
.table     { @include table-base; }        // 內建卡片模式（規則四）
.th        { @include table-th; }
.tr        { @include table-tr; }          // 基底不含 hover，見下方規則
.td        { @include table-td; }
```

- 欄寬、對齊、特殊儲存格（`.thRight`、`.tdNowrap`…）等頁面差異寫在 `@include` 之後
- RWD：表格區變窄時**先收次要欄位，收到底仍放不下就改成卡片**（見規則四）；全站表格不橫捲
- 表格嵌在既有卡片內時可只用 `table-base` / `table-th` / `table-tr` / `table-td`，省略外層 `table-wrap`
- `<table>` 本身由 `components/DataTable`（TanStack Table，見[開發指南](/zh-TW/guides/development)）輸出，class 仍來自頁面自己的 SCSS Module：表格用 `className`、列用 `rowClassName(row)`、各欄在欄位定義的 `meta.thClassName`／`meta.tdClassName`
- **操作欄一律靠右**：欄位 `meta` 設 `align: "end"`，表頭與按鈕都貼齊右緣，各列最右邊的 ⋮ 上下對齊，有幾顆按鈕都一樣。在最後一欄時右側留白 24px（比其他欄多一階），表頭「操作」與按鈕右緣對齊；`useTableFit` 的欄寬要算進左 16＋右 24px 內距（一顆 32px 圖示鈕至少 72px）。樣式由 `table-base` 內建（`data-align="end"`），頁面不另寫 `text-align`／`justify-content`／`padding-right`；自己畫 `<td>` 的列（群組列、建立中的列）要自己標 `data-align="end"`

#### 規則一：整列 hover 變色 = 這一列可以點

整列 hover 變色是**互動訊號，不是裝飾**。列本身不可點（互動都在儲存格內的按鈕上）時，
不要讓整列變色，否則是假的可點暗示。

```scss
.tr          { @include table-tr; }            // 不可點：只有分隔線，無 hover
.trClickable { @include table-tr-clickable; }  // 可點：游標 + hover 一起給
```

- 判斷標準只有一個：**`<tr>` 自己有沒有 `onClick`**（或 `role` / `tabIndex`）
- 同一張表可以混用（監控頁：節點列可點、VM 列不可點），所以用兩支 mixin 疊加，不用布林參數
- 不要自己寫 `cursor: pointer` 或 `&:hover { background: … }`——游標與 hover 會各自漂移
- 需要不同的 hover 色時（例如群組列本身已有底色），可在 `@include` 之後覆寫 `background`

#### 規則二：列數會變的表格要固定欄寬

`table-layout` 預設的 `auto` 依**全部列的內容**計算欄寬。只要展開／收合會增減
**完整欄位的列**，每一欄的內容都變了，整張表就會跳動。

```scss
.table { @include table-base; table-layout: fixed; min-width: 1080px; }

.colStatus { width: 100px; }   // 欄寬集中宣告，搭配 JSX 的 <colgroup>
```

- 只有在展開列是 **`<td colSpan={N}>` 的整寬詳情面板**時才不需要——
  colspan 儲存格不參與個別欄寬計算，不會造成跳動
- 改用 `fixed` 後，要移除儲存格內為了「跟 auto layout 搶寬度」而設的 `min-width`，
  它們只會讓內容溢出欄位
- 不指定寬度的那一欄會吸收剩餘空間（通常留給名稱欄）

#### 規則三：儲存格圖示要帶文字沒有的資訊

`MIcon` 一律 `aria-hidden`，螢幕閱讀器讀不到。若圖示編碼的資訊
就寫在緊鄰的文字裡（型別、分類），它只是版面慣性，拿掉讓文字說話即可。

#### 規則四：窄版先收欄，收到底仍放不下就改成卡片

筆電（1366 寬）的表格區約 944px，1440 寬開著 AI 助手時只剩約 554～567px，手機只有約 325～380px。
欄位多的表格整張橫捲時，第一欄（這一列是誰）與操作鈕會被捲出畫面、切掉一半。所以表格區變窄時：

1. **依重要度收欄**：次要欄位收起，內容改畫在主欄裡的小字行（名稱欄第二行、狀態徽章底下）
2. **收到底仍放不下就改成卡片**（一列一張），任何寬度都一樣，**全站不橫捲**。不為了留住表格去縮欄寬（名稱會更常折行）：1440 開著 AI 助手放不下的表就是卡片

```jsx
// 欄寬與收合順序只寫在這裡（模組層級常數）；fold 小的先收，沒有 fold 的欄永遠顯示
const FIT_COLUMNS = Object.freeze([
  { id: "select", width: 36, select: true },     // 勾選框欄：卡片模式放在卡片左上
  { id: "name", width: 230 },
  { id: "node", width: 85, fold: 1 },
  { id: "status", width: 150 },
  { id: "actions", width: 180 },
]);
const CARD_DETAILS = Object.freeze(["node"]);     // 沒有詳情頁的表：點卡片原地展開列出的欄

const fit = useTableFit(FIT_COLUMNS);             // hooks/useTableFit
<div ref={fit.ref} className={styles.tableWrap}>  // 量表格外框
  <DataTable table={table} fit={fit} cardDetails={CARD_DETAILS} className={styles.table} />
</div>

// 主欄（或自己畫 <td> 的列）用 context 判斷哪些欄收起了、是不是卡片
const fit = useTableFitContext();                 // components/DataTable/TableFitContext
{fit.isFolded("node") && !fit.cards && <small>{resource.node}</small>}
```

- `DataTable` 收到 `fit` 時自己畫 `<colgroup>` 與 `min-width`，跳過收起欄的表頭與儲存格；SCSS 只留 `table-layout: fixed`，**不再寫欄寬 class 與 min-width**
- 表格比欄寬合計寬時，多出來的寬度預設按比例分給每一欄，操作欄、徽章欄會空出一截，長名稱照樣折行。名稱這類會換行的欄設 `grow: true`：多出的寬度全給它，其他欄固定在設定值；`width` 仍是它的最小寬度，收欄照算（資源回收桶）
- 自己畫 `<td>` 的列（群組列、建立中的列）要用 `useTableFitContext()` 跳過收起的欄，欄數才會對齊
- 收起的內容放進「意思最近」的主欄：身分類（節點、環境、來源、VMID）進名稱欄，狀態類（IP、到期日、可見範圍）進狀態欄；光看值看不出是什麼的加欄名（「到期日 2026/12/31」）
- 至少算到兩個寬度：1366 筆電（944px）不用收到底；1440 開著 AI 助手（約 554px）放不下就是卡片，要確認卡片看起來對
- 有自己底色的列（群組列、hover、勾選）用 `@include table-row-bg(色)` 設底色，卡片模式整張卡片吃這個色
- 表身要自己組（例如群組列和虛擬化的列各一個 tbody）時用 `DataTableShell`，收欄的 colgroup、min-width、卡片模式與 context 由它處理

**卡片模式**（`data-layout="cards"`，樣式由 `table-base`／`table-wrap` 內建）：

- **版面依「第幾個一般儲存格」排**：第 1 格（名稱＋一行灰色說明）在左上、第 2 格（狀態徽章或主要數值）靠右；第 3 格起各佔一整行；三格以上時最後一格是操作，排在最底下、按鈕靠右（左邊可以放 IP 這類資訊，給它 `margin-right: auto`；一行放不下時按鈕整組換到下一行，不擠壓按鈕）。只有名稱與操作兩格（沒有狀態欄）時，操作欄標了 `align: "end"` 就照樣排在最底下，不擠在名稱右邊。表頭不顯示
- **卡片不是把表格內容照搬**：只留「認得出是哪一列＋狀態＋1～2 項關鍵資訊」，儲存格用 `useTableFitContext().cards` 只畫主要資訊；收起欄的小字行在卡片上不畫。收到底後的欄位組合不適合這個排法（例如第二格是一大段文字）時，在欄位設 `cardFold: true`：表格模式照樣顯示、卡片模式才收，內容改畫進主欄
- **其餘資訊點卡片看**：有詳情頁／詳情彈窗的表，點卡片走原本入口（列自己的 `onClick`）；沒有的傳 `cardDetails`（欄位 id 陣列），卡片右上多一顆開合鈕，點卡片（按鈕、連結、輸入框以外的地方）原地展開（共用 `Collapse`），依序列出「欄名：值」。欄名取表頭，表頭不是純文字時在欄位 `meta` 設 `cardLabel`；不是一欄的資訊（例如表格裡寫在名稱底下的說明）寫成 `{ id, label, render }`，render 回傳空值時那一項不列；儲存格在展開區收到 `cardDetail: true`，需要時畫完整版（例如位址全部列出、不再摺疊）；頁面自己的展開列在卡片模式不畫，內容改放展開區
- **要直接改的欄位**（表格裡可編輯的輸入欄）：卡片上照樣可以改，在欄位 `meta` 設 `tdProps: { "data-card-part": "row" }`，那一格不算進名稱／狀態／操作的位置、自己佔一整行；卡片沒有表頭，欄名寫在輸入欄上一行。狀態欄排在它後面時，徽章改畫在名稱那一格的右邊（資源政策頁的 AI 模型每人上限）
- **操作**：每張卡片只放一顆主要動作（保留文字）＋⋮（`ActionMenu`），其他動作進選單；核准／駁回、編輯／刪除兩顆圖示鈕這種成對的保留兩顆
- **勾選框**：勾選欄在 `FIT_COLUMNS` 設 `select: true`，卡片模式放在卡片左上（儲存格標 `data-card-part="select"`）；自己畫的列在同一個位置放別的控制（群組開合鈕）或留空時也要標，名稱才不會被排到第二格。批量列（`BatchBar`）不變
- 底色分兩種，看外層那張卡片裡除了表格還有沒有別的東西：
  - **外層只裝表格**（`table-wrap`，或外層卡片裡只有一張表，例如資源詳情的快照、備份、操作紀錄）：卡片模式時外層變透明（背景、框線、陰影、模糊都拿掉），每列自己是玻璃卡，直接放在頁面背景上，不要卡片裡再疊卡片。`table-wrap` 內建；自己的外層卡片加 `@include table-cards-bare("> .量寬那一層 > table")`。框線只改透明、內距不動，`useTableFit` 量到的寬度切換前後才會一樣；空狀態、載入中沒有表格，外層照常顯示
  - **外層還有標題或其他內容**（資源監控的節點用量、Top 5、挖礦事件、系統健康任務，資源政策的兩張表，資源詳情的防火牆規則）：外層卡片照舊，小卡片是白底細框（玻璃卡裡的內容區塊一律白底）
- 我的資源：群組列與展開的機器列接成同一張卡；卡片上是「名稱＋狀態」、一行說明（系統，有環境名稱與到期日才多寫；預設的 Custom 不寫）、按鈕列左邊的 IP 與對外網址（機器開著才放）。說明行一段一個 `<span>`、分隔點由樣式畫（`CardMeta`／`.cardMeta`），折行時整段換行，行尾不會掛著一個點
- 目前用在：我的資源、資源管理、機器範本、GPU 管理、我的申請、AI API 金鑰與申請紀錄、AI 金鑰申請審核、AI 金鑰管理、AI 監控、課程環境範本管理、IP 管理、背景任務、稽核日誌、系統監控、資源回收桶、資源政策（個別使用者覆寫、AI 模型每人上限）、資源詳情（快照、備份、操作紀錄、防火牆規則；欄寬集中在 `detail/tableFit.js`，使用導覽的示範表共用同一份）
- 主欄不是第一欄的表（防火牆規則的主欄是 Port，前面還有順序與方向）：前面的欄設 `fold`／`cardFold`，卡片上由主欄那一格畫成標題（方向徽章＋協定 Port）；沒有表頭可看的值帶上欄名（「來源 10.0.0.0/24」），不留一個單獨的「任意」
- 例外：AI 導師檢查的檢查項目表有自己的卡片版（依工作區寬度的容器查詢，窄於 700px 改卡片），不走 `useTableFit`；它一樣不橫捲

#### 規則五：資料多時依性質挑分頁、虛擬捲動或載入更多

| 做法 | 什麼時候用 | 用在哪裡 |
|---|---|---|
| 分頁：`components/Pagination`（每頁 50 筆，「共 N 筆」＋箭頭、頁碼、前往 __ 頁） | 動輒上百上千筆、會往前翻，搭配搜尋與篩選 | 使用者管理、稽核日誌、IP 管理、回饋、AI 金鑰管理、AI API 我的用量明細 |
| 虛擬捲動：`hooks/useVirtualRows`（滿 60 列才啟動） | 要一次看全部、上下捲著比較，不想切頁 | 資源管理 |
| 載入更多（每次 20 筆） | 依時間排序、幾乎只看最近幾筆的紀錄 | 目前沒有（AI API 我的用量明細原本是，近 90 天動輒上百筆、要往前翻，2026-11 改成分頁） |

- 每頁 50 筆是給「整頁只有這張表」的管理清單。清單排在別的內容底下時（AI API 我的用量的細項紀錄，上面還有統計與圖表）改成每頁 10 筆，分頁列才不用捲好幾個螢幕才按得到；頁數變多，要配一個最常用的篩選（那張表是「全部／成功／失敗」），不要讓人一頁一頁翻著找
- 使用者自己的少量資料（自己的金鑰、機器）全部列出就好，次要的（已失效）摺疊起來
- 分頁列一律用 `components/Pagination`，不要在頁面裡手抄。頁面只傳「共 N 筆」（`info`），目前頁由頁碼標示，不再寫「第 x / y 頁」；箭頭與頁碼的文字由元件自己翻譯
- 頁碼固定 7 格（頭尾各一、目前頁前後各一，靠近頭尾改連續五格），換頁時寬度不跳；目前頁主色實心白字，其他頁碼沒底沒框、hover 淡底
- 超過 7 頁才出現「前往 __ 頁」：只收數字，Enter 或離開欄位就跳，超出範圍夾到第一頁／最後一頁
- 容器窄於 520px（開著 AI 助手、手機）頁碼收成「5 / 16」，前往欄一律出現；只有一頁時只剩「共 N 筆」

### 分頁（Tabs）

**切換整塊內容一律用 `components/Tabs`；篩選與選項用 `SegmentedControl`**，兩者不要互換：

| 用途 | 元件 | 例子 |
| --- | --- | --- |
| 分頁：換整頁或整塊內容 | `Tabs` | 頁面標題下方：AI API、帳號設定、資源詳情、班級頁（已啟用）、Gateway、課程內容；卡片裡：AI 用量監控明細、資源監控警告／挖礦 |
| 窄側欄裡的分頁（240px 以下） | `SegmentedControl compact fullWidth` | AI 導師檢查側欄的任務設定／導師核查 |
| 清單篩選：縮小同一份清單（多半帶數量） | `SegmentedControl` | 各審核頁的狀態、資源管理、班級管理、教學環境管理、金鑰管理、背景任務、使用者回饋、儲存 |
| 檢視選項：資料不變，只換呈現 | `SegmentedControl` | 時間區間（AI API 用量、AI 用量監控、資源監控）、圖表指標（AI 用量趨勢、課堂監看、資源監控）、API 文件的端點種類／程式語言 |
| 表單選值：選一個值，送出或儲存才算數 | `SegmentedControl` | 登入方式、申請模式、外觀背景色、回饋分類、題目難度／題型、連線發布方式／方向 |

分不清是分頁還是篩選時，看切過去之後的畫面：同一份清單變少是篩選（徽章數字加起來等於「全部」）；換成版型、欄位不同的另一塊是分頁。

兩個元件各只有一種樣子：`Tabs` 是圖示方塊款（沒有區塊／頁面之分）；`SegmentedControl` 是實心款，只多一組窄容器變體（`compact`＋`fullWidth`）和放不下自動收成下拉，沒有輕量版。

```jsx
<Tabs
  ariaLabel={t("…tabsAriaLabel")}
  value={tab}
  onChange={setTab}
  options={[
    { value: "models", label: t("…tabModels"), icon: "model_training", badge: count, buttonProps: { "data-guide-tab": "…" } },
    …
  ]}
/>
```

- 樣式：每個分頁都要給 `icon`，圖示放進 28px 圓角方塊，選中的方塊換主色實心白圖示、字變深色並加粗到 600（標籤先依粗體預留寬度，切換時後面的分頁不會左右跳；徽章固定 500），不畫字下指示條；hover 淡底。字 16px、列高 44px，份量壓得過旁邊的篩選。整列往左拉一個內距，第一個方塊對齊容器左緣（頁面標題、卡片內容）
- 放在頁面標題下方時，一律放在 `PageHeader` 下方（不放進頁首右側），分頁列用 `@include page-tabs-row` 把到內容的間距收成 12px（標題到分頁維持頁面的 24px），分頁才貼著它控制的內容
- 240px 以下的窄側欄放不下分頁，改用 `SegmentedControl compact fullWidth`（AI 導師檢查側欄）
- `badge` 是數量徽章（0 也顯示、`null`／`undefined` 不畫），選中的分頁換主色淡底主色字；載入失敗時傳「—」
- 放不下時（窄螢幕）：排得下的分頁照常排、一律帶字，其餘收進最右邊的「更多 ▾」，點開是共用 `ListboxPopover`（小一號圖示方塊＋名稱＋徽章）；選中的分頁一定排在外面，從「更多」選了收起來的那個，它會換到外面最後一格。外層變寬一個個排回來，全部放得下「更多」就消失；連一個加「更多」都放不下才橫向捲動（不顯示捲軸）。不要只留圖示（猜不出意思）。頁面不用再包 `overflow-x`；收進「更多」的分頁不在畫面上，掛在它身上的導覽錨點也一樣。頁面的 `className` 只管排版（`align-self` 之類），不要覆寫 `.tab`
- 無障礙：`role="tablist"`／`"tab"`＋`aria-selected`；只有選中的分頁在 Tab 鍵順序裡，左右鍵（頭尾相接）、Home／End 移動並直接切換。導覽錨點用 `buttonProps` 掛 `data-guide-tab`，找目前分頁用 `[aria-selected="true"]`
- 分頁右側可以放工具列（篩選＋搜尋）：分頁靠左、工具列靠右，放不下時工具列換到下一行（AI 用量監控明細）

### 清單工具列與批量操作（DataToolbar）

清單或表格上方的「篩選＋搜尋」與「勾選後的批量操作」**一律用 `components/DataToolbar` 這一組**，不要在頁面裡另做浮動操作列或自己的勾選框：

```jsx
const selection = useRowSelection(shown.filter(canSelect).map((r) => r.id)); // 依畫面順序
const selected = shown.filter((r) => selection.isSelected(r.id));

<DataToolbar
  selecting={selected.length > 0}
  batch={(
    <BatchBar countLabel={t("…selectedCount", { count: selected.length })} onClear={selection.clear} progress={progress}>
      <BatchAction icon="block" label={t("…disable")} onClick={…} />
      <BatchDivider />
      <BatchAction icon="delete" label={t("…delete")} danger onClick={…} />
    </BatchBar>
  )}
>
  <SegmentedControl … />
  <ToolbarSearch value={query} onChange={setQuery} placeholder={t("…searchPlaceholder")} />
</DataToolbar>

<SelectCheckbox checked={selection.isSelected(r.id)} onToggle={(shift) => selection.toggle(r.id, shift)} ariaLabel={…} />
```

- **工具列一直都在**：平常沒有底色，放狀態切換與搜尋，控制項對齊清單左右緣；有勾選時**原地換成批量列**（淡主色底的浮起卡片，黏在頂端）。至少 56px 高，篩選在窄螢幕排成兩行時批量列沿用同一個高度——切換時清單不會跳
- **全選**：表格放在表頭第一欄（`SelectCheckbox cell`）；沒有表頭的清單（使用者、申請、班級卡片）傳 `BatchBar` 的 `selectAll`，放在「已選 N」前面
- **勾選框**：整格或四周都是點擊範圍；列本身可點時，列的 `onClick` 要略過 `label`。Shift＋點連選一段、Esc 清除選取、只勾一部分時全選框顯示「部分」
- **勾選狀態下整列都能點**：已勾了至少一筆後，點整列也是勾選（`onClick={(e) => selection.rowClick(id, e)}`，回傳 `true` 就不要再開詳情）；列裡其他按鈕、連結照舊。原本點了會進詳情的列（表格列、審核列、班級票券）在勾選狀態下改成勾選，取消全部勾選後恢復
- **只勾得到看得見的**：`useRowSelection` 只認傳進去的那些 id；換篩選、翻頁、刷新後消失的自動取消勾選，免得切回來才發現它還勾著、被一起操作
- **動作**：只送給適用的那幾筆（停用只送啟用中的…），全都不適用就停用按鈕，`title` 說明會略過幾筆；送出時 `progress` 讓整條換成「正在…  3 / 10」；做完靜默刷新，成功的取消勾選、**失敗的保留勾選**（`selection.replace`）可以直接再試
- **回不去的動作**（刪除、移除、封存、拒絕）用 `danger`，放在 `BatchDivider` 後面的最右邊，先確認並列出名稱（最多 5 個，其餘「等 N」）
- **窄的時候**（批量列 480px 以下，以容器寬度判斷）動作整組換到下一行靠右，`BatchDivider` 隱藏，不會一顆在上一行、一顆掉到下一行
- **批量審核（核准／拒絕）**用共用的 `components/BatchReviewDialog`：列出這次會處理的項目（最多 5 筆）＋一段共用的審核備註（選填，寫進每一筆）；`tone="reject"` 是紅色警告圖示＋危險鈕，`tone="approve"` 是主色圖示＋主要鈕。核准放一般動作、拒絕放 `BatchDivider` 後面。核准會佔用資源的（申請審核由後端挑節點並預留）`runBatch` 傳 `concurrency: 1` 一筆一筆送，失敗的保留勾選並把原因帶進提示
- 沒有後端批量 API 時用 `utils/runBatch` 逐筆呼叫單筆 API（預設同時 4 筆，一筆失敗不影響其他筆）
- 勾選中的列底色：表格的 `<tr>` 用 `@include table-row-selected;`（表格模式疊在每一格上，改成卡片時淡主色疊在整張卡片的底色上，卡片不會變透）；自己就是卡片的清單列用 `@include row-selected(var(--color-surface));`
- 導覽用的 `data-guide` 等屬性可以直接傳給 `DataToolbar`（掛在工具列外框），讓導覽步驟框住整條「篩選＋搜尋」；只想框住搜尋框時傳給 `ToolbarSearch`
- **搜尋框**一律用 `ToolbarSearch`（36px，Esc 清除），不要手寫；需要明顯的清除鈕時加 `clearable`，有字時右側出現 ✕，清完游標留在框裡
- **加了勾選欄要重算寬度**：清單列用 grid 時，一行排完或分兩行要看**容器寬度**（`container-type: inline-size`＋`@container`），不要看視窗——側邊欄出現（≥1024）後內容比 992 時還窄，用視窗切會在 1024～1180 之間撐出橫向捲動
- 目前用在：資源管理、使用者管理（批量啟用／停用、加入／移出群組、刪除）、申請審核與 AI API 審核（批量核准／拒絕）、班級管理（批量封存並回收）、班級工作頁學生名單（批量移除）

### Dropdown 選單

- 浮在清單上方的選單 portal 到 `document.body`、用 `position: fixed`，由 `hooks/useAnchoredMenu` 定位：捲動與縮放時跟著錨點按鈕重算，依剩餘空間往下或往上展開，錨點捲出視窗就收起，點外面或按 Esc 也會關閉。`PowerMenu`、`ConnectionDialog` 的連接埠建議，以及 AI API 頁與範本頁的選單都用它
- 選單底色一律用 `@include popover-glass`，跟側欄同一套玻璃，隨介面風格與主題色變化（白底／黑底是實色，玻璃／液態透光，液態另外加重模糊與塗層，底下的字不會干擾閱讀）。`ActionMenu`、`ListboxPopover`、`PowerMenu` 已內建，手寫的選單也要用它，不要寫 `background: var(--color-surface)`
- 關閉動畫用 `useDialogPresence(open, 130)` + CSS `transition`，不用 `onAnimationEnd`
- 這類選單的鍵盤操作（打開時移焦點、上下鍵、Esc／Tab 把焦點還給觸發鈕）共用 `hooks/useMenuKeyboard`；`ActionMenu`、`ListboxPopover`、`PowerMenu` 都用它，新選單也用它，不要自己寫按鍵處理
- 從一串項目挑一個、每項要帶第二行說明（狀態、日期）時，用 `components/ListboxPopover`，例如 AI 導師檢查窄版的換週。觸發鈕帶 `aria-haspopup="listbox"`、`aria-expanded`，上下鍵直接展開。開啟時焦點在目前選中那項並捲到中間，上下鍵／Home／End 移動、Enter 選取，Esc 或 Tab 關閉並把焦點交回觸發鈕
- 可捲動的長清單傳 `useAnchoredMenu` 的 `maxHeight`：下方放不下時把清單縮到剩下的空間，不往上推蓋住觸發鈕
- 側欄底部的彈出（語言、帳號、背景任務）傳 `placement="side"`：貼著側欄外緣往右彈出、底緣對齊觸發鈕，側欄展開或收合都同一個位置。語言用 `ListboxPopover`，帳號用帶 `header`（頭像、姓名）的 `ActionMenu`，背景任務面板直接用 `useAnchoredMenu`。底色跟其他選單一樣是 `popover-glass`，不用另外傳參數
- 「更多操作」選單用 `components/ActionMenu`，觸發鈕一律用直的 ⋮（`more_vert`），帶 `aria-haspopup="menu"`、`aria-expanded`。開啟時焦點在第一個可用的選項，上下鍵頭尾相接、Home／End 移動，Esc 或 Tab 關閉並把焦點交回觸發鈕；Esc 會標成已處理，同頁其他聽 Esc 的元件不會跟著動作。危險項放最後、加 `separatorBefore`，紅字用 `danger`，不要用 `!important` 壓顏色。選項上方不能點的說明（帳號選單的頭像、姓名）放 `header`，下面自動接分隔線

### 步驟列（Stepper）

流程分頁／設定步驟**一律用共用的 `Stepper`**（`components/Stepper/Stepper`），不要再手刻箭頭分段（chevron）或自己畫圓點。
目前用在班級工作頁、教學環境編輯頁、一鍵建立班級（`ClassSetupPage`）、首次安裝初始化精靈（`SetupPage`）與首次登入引導（`OnboardingPage`）。

```jsx
<Stepper
  ariaLabel={t("...")}
  steps={[{ key, label, done, disabled }]} // 圓點依序顯示 1、2、3…，done 時換成 ✓；disabled＝精靈還不能跳過去的步驟
  extras={[{ key, label, icon }]}         // 選填：不算步驟的分頁，接在分隔線後面
  activeKey={tab}
  onSelect={(key) => ...}
/>
```

- 外觀是直接放在頁面上的一排「圓點＋標籤」（不鋪底色、不包卡片），步與步之間以連線相接；第一顆圓點貼齊頁面內容左緣
- 狀態只靠圓點表達：未完成＝白底淡藍框編號、已完成＝白底主色框 ✓、目前＝主色實心加光暈；標籤只分目前（粗、深）與其他
- 連線兩端都「走到了」（已完成或目前）才上主色，其餘用淡主色
- 步驟列直接壓在漸層背景上，**不要用 `--color-border` 淺灰或淡色實心底**：跟背景糊在一起看不到，一律用白底＋藍色系框線
- 精靈式流程：已完成的步驟和第一個待辦步驟都能點（退回前面改完可以直接跳回來），再後面的步驟設 `disabled`：只擋點擊、不淡化，不要做成點了沒反應的按鈕。能不能到、打不打勾都看**已存到後端**的實際進度，不看「走過了沒」；網址指到還不能去的步驟時拉回能到的最後一步
- 精靈換步驟不自動存檔：目前這一步有沒存的修改時先 `confirmLeave()`，確認後捨棄再換（一鍵建立班級 `ClassSetupPage`）
- 精靈版面（`ClassSetupPage`）：步驟列下方是「目前這一步的卡片｜右側摘要欄」。每一步都是同一張卡片（標題、內容、底部按鈕列），按鈕列用 `position: sticky; bottom: 0`，卡片因此用 `overflow: clip`（`hidden` 會變成捲動容器，按鈕列就貼不住）；卡片高度跟著內容走，不設 `min-height`。分不分兩欄看頁面實際寬度（`container: wizard / inline-size`，≥760px 才分欄），不夠寬時摘要收成卡片上方可展開的一列；總覽步驟本身就是摘要，不放右欄
- 不算步驟的分頁（班級啟用後的上課進度、AI）放 `extras`：圓點改放圖示、不連線，不要硬塞成第 5、6 步
- 手機只留目前步驟的標籤，其他步驟剩圓點（標籤仍留給螢幕閱讀器）；還放不下時橫向捲動

---

## 動畫規範

### 入場動畫

```scss
@keyframes slideUp {
  from { opacity: 0; transform: translateY(12px); }
  to   { opacity: 1; transform: translateY(0); }
}
// 使用：animation: slideUp 0.18s cubic-bezier(0.25, 0.8, 0.25, 1);
```

```scss
@keyframes fadeIn {
  from { opacity: 0; }
  to   { opacity: 1; }
}
// 使用：animation: fadeIn 0.15s ease;
```

### Dialog / Popup 的進出場（標準作法）

Dialog 一律「遮罩 `fadeIn` + 內容 `slideUp`」進場（`Modal` 已內建）。離場由共用 hook `hooks/useDialogPresence.js` 處理：關閉時先保留 DOM 150ms、設好 `closing` 讓淡出播完，再卸載。照上面的範例把 `presence.closing` 傳給 `Modal` 即可。

```jsx
const dialog = useDialogPresence(editTarget);   // 布林或資料物件皆可
// 關閉期間 dialog.item 會保留最後一筆資料，避免內容閃爍
{dialog.open && <EditDialog target={dialog.item} closing={dialog.closing} … />}
```

共用 Dialog 元件（如 `ConnectionDialog`）接受 `closing` prop，由父層的 `useDialogPresence` 控制。自含式 Dialog（如 `VncDialog`、`TerminalDialog`、`ClassroomWatchDialog`）則在內部 `setClosing(true)` 後 `setTimeout(onClose, 150)`。

### 離場動畫（關閉）

優先使用 **`setTimeout` + CSS `transition`**，不使用 `onAnimationEnd`（有已知邊界問題）。選單可以直接用 `useDialogPresence(open, 130)`，手寫的話長這樣：

```jsx
// JSX
function closeMenu() {
  setClosing(true);
  setTimeout(() => { setOpen(false); setClosing(false); }, 130);
}
```

```scss
// SCSS
.menu {
  opacity: 1;
  transform: translateY(0);
  transition: opacity 0.12s ease, transform 0.12s ease;
}
.menuOut {
  animation: none;   // 覆蓋入場 animation，讓 transition 接管
  opacity: 0;
  transform: translateY(6px);
  pointer-events: none;
}
```

---

## 深色模式

主題切換透過 `body.dark` class 實現，所有顏色均已在 `_themes.scss` 中定義亮色 / 深色兩套值。

元件 SCSS 一律使用 CSS 自訂屬性，**不需要自行寫 `body.dark &` 覆蓋**。

如果某元件有特殊深色需求，把覆寫寫在 `body.dark` 底下：

```scss
:global(body.dark) & {
  color: #xxx;
}
```

---

## z-index 層級

| 層級 | 值 | 用途 |
|------|-----|------|
| 基礎卡片 | 1 | 一般卡片 |
| 卡片 hover / 選單 | 50 | 容器內的 Dropdown 選單 |
| 側邊欄／Sticky Header | 100 | 側邊欄與頁面頂部的列 |
| Portal 浮層 | 150 | portal 到 body 的 Dropdown（如 `components/PowerMenu`）；AI 助手的章魚 FAB 與提示泡泡也在這層。用 `useAnchoredMenu` 的選單從對話框、AI 助手這類較高的浮層裡打開時，會自動疊到那一層之上（不然被畫在對話框後面、點不到），頁面不用自己調 |
| Dialog / Modal | 300 | 全頁覆蓋 Dialog |
| AI 助手 | 2000（`$z-ai-assistant`） | 高於一般對話框，對話框開著時仍可使用 |
| 畫面型對話框 | 2100（`$z-screen-dialog`） | `Modal layer="screen"`（VNC、終端機、課堂觀看）：AI 讀不到的內容直接蓋過助手 |
| 導覽 UserGuide | 3000–3199 | 導覽聚光層必須壓過含 Dialog 在內的一切（overlay 3100、示範視窗 3099）。此區段保留給 UserGuide，一般元件勿用 |
| Toast | sonner 預設值 | sonner 自己的 toaster z-index 高於其他所有層級 |

> ⚠️ 注意：使用 `backdrop-filter` 或 `transform` 的元素會建立新的 stacking context，子元素的 `z-index` 無法穿透至外層。若發現 Dropdown 被其他卡片遮住，請確認父元素是否有這類屬性。
>
> 玻璃表面（`glass-surface`）搭配 `overflow: hidden` 的容器還會**裁掉**溢出的 absolute 選單。浮層若可能超出容器範圍，改用 `createPortal` 掛到 `document.body` 並以 `position: fixed` 定位（範例：`components/PowerMenu`），背景用 `popover-glass`（見上方 Dropdown 選單）。
