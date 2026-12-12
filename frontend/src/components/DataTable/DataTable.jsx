import { useId, useState } from "react";
import { flexRender } from "@tanstack/react-table";
import { useTranslation } from "react-i18next";
import Collapse from "../Collapse/Collapse";
import MIcon from "../MIcon";
import { DataTableCardContext, TableFitContext, useDataTableCardContext, useTableFitContext } from "./TableFitContext";

/**
 * TanStack Table 的共用渲染：表頭與列都從 table 實例來，樣式仍是各頁自己的 SCSS Module class
 * （全站表格 mixin 見 website/guides/frontend-style-guide.md 的 Tables）。輸出的 DOM 與手寫的
 * `<table><thead>…</thead><tbody>…</tbody></table>` 相同，換上來不改畫面。
 *
 * 欄位的樣式掛在 columnDef.meta：
 *   meta: { thClassName, tdClassName, thProps, tdProps, align }
 *   tdClassName／tdProps 可以是 (row) => …（每列不同的 class、title）
 *   align: "end" 讓表頭與儲存格靠右（操作欄一律這樣設），th／td 標 data-align="end"，樣式在 table-base；
 *   自己畫 <td> 的列（群組列、建立中的列）要自己標 data-align="end"
 *
 * 會影響畫面的頁面狀態（操作中、展開、勾選、目前時間…）建議經 renderRow 的 rowState 或放進 data：
 * DataTableCells／DataTableHead 已退出 React Compiler 快取，預設列在 meta／columns 改變時會重算；
 * 但 renderRow 的列元件是頁面自己的（會被編譯、依 props 快取），只改 meta 時它不會重畫，狀態要走它的 props／rowState。
 *
 * 列：
 *   - 預設每列一個 `<tr>`，class 由 `rowClassName(row)`、其他屬性由 `rowProps(row)` 決定
 *   - 列本身有互動狀態（選單、操作中…）時傳 `renderRow(row)`，由頁面的列元件自己畫 `<tr>`，
 *     列元件裡用 `<DataTableCells row={row} rowState={…} />` 把狀態交給各欄的 cell
 *
 * `children` 會放在 `<tbody>` 最前面（例如群組列）；`colgroup` 原樣放在表頭前；
 * `bodyProps` 給 `<tbody>`（虛擬化的 ref、data-* 屬性）；`before`／`after` 放在列的前後（虛擬化的空白列）。
 *
 * 窄版收欄：傳 `fit`（hooks/useTableFit 的結果）時，`<colgroup>` 與 min-width 由 fit 的欄寬畫，
 * 收起的欄不畫表頭與儲存格；fit 也經 TableFitContext 交給列與儲存格（useTableFitContext）。
 * 收起的欄寫在 `data-folded`（空白分隔，SCSS 用 `[data-folded~="id"]`）。
 * 收到底仍放不下時標 `data-layout="cards"`（一列一張卡片，全站不橫捲），不畫 colgroup 與 min-width，
 * 排版由 table-base／table-wrap 的卡片樣式接手；勾選框欄（fit 欄位設 select）的儲存格標 `data-card-part="select"`，放卡片左上。
 *
 * 卡片點了原地展開：沒有詳情頁的表格傳 `cardDetails`（欄位 id 陣列，例如 ["vmid", "ip_address"]），
 * 卡片模式時每張卡片右上多一顆開合鈕、底下多一段展開區，依序列出這些欄的「表頭：儲存格」；
 * 點卡片空白處也會開合（點按鈕、連結、輸入框與展開區本身不算）。展開區的標籤預設取表頭，
 * 表頭不是純文字（排序鈕）時在欄位 meta 設 `cardLabel`（字串或 ({ lang }) => 字串）。
 * 不是欄位的項目（例如表格裡跟名稱寫在同一格的描述）寫成 `{ id, label, render: ({ row, rowState }) => 內容 }`，
 * render 回傳 null／空字串時那一項不列；加 `wide: true` 時欄名與內容各佔一整行（圖表這類放不進值那一欄的內容）。
 * 展開過才畫，render 裡要抓資料的元件（趨勢圖）點開才會抓。
 * 有詳情頁／詳情彈窗的表格不傳，列自己的 onClick（進詳情）照舊。
 *
 * 表身要自己組的頁面（例如兩個 tbody：群組列一個、虛擬化的列一個）用 `DataTableShell`：
 * 它畫 <table>、收欄的 colgroup／min-width／data-* 屬性與 TableFitContext，表頭與表身由 children 給。
 */
export default function DataTable({
  table,
  className,
  colgroup = null,
  fit = null,
  style,
  headerRowClassName,
  rowClassName,
  rowProps,
  renderRow,
  bodyProps,
  children = null,
  before = null,
  after = null,
  rows,
  hideHeader = false,
  cardDetails = null,
  ...rest
}) {
  /* 同 DataTableCells：rows 陣列只在 data 變時換，Compiler 依它快取的話，只改 meta／columns 時整段列不會重畫 */
  "use no memo";
  const bodyRows = rows ?? table.getRowModel().rows;
  return (
    <DataTableShell table={table} fit={fit} className={className} style={style} colgroup={colgroup} cardDetails={cardDetails} {...rest}>
      {!hideHeader && <DataTableHead table={table} rowClassName={headerRowClassName} />}
      <tbody {...bodyProps}>
        {children}
        {before}
        {bodyRows.map((row) => (renderRow
          ? renderRow(row)
          : (
            <tr key={row.id} className={rowClassName?.(row)} {...rowProps?.(row)}>
              <DataTableCells row={row} />
            </tr>
          )))}
        {after}
      </tbody>
    </DataTableShell>
  );
}

/* 點卡片開合時不算的地方：卡片上的按鈕、連結、輸入框、選單，以及展開區本身（裡面的字要能選取複製） */
const CARD_CLICK_IGNORE = "a, button, input, select, textarea, label, summary, [role='button'], [role='menu'], [role='menuitem'], [role='checkbox'], [role='switch'], [data-card-part='details']";

/** <table> 外框：收欄時畫 colgroup、min-width、data-* 屬性並提供 TableFitContext；沒傳 fit 就是一般的 <table> */
export function DataTableShell({ table, fit = null, className, style, colgroup = null, cardDetails = null, onClick, children, ...rest }) {
  "use no memo"; // fit 換了（收起的欄變了）整個外框要重畫
  const [openCards, setOpenCards] = useState(() => new Set());
  /* 卡片模式（fit.cards）：沒有欄寬可言，不畫 colgroup、不撐 min-width */
  const fitStyle = fit && (fit.cards ? style : { ...style, minWidth: fit.minWidth });
  const cardContext = fit?.cards && cardDetails?.length
    ? {
      details: cardDetails,
      isOpen: (rowId) => openCards.has(rowId),
      toggle: (rowId) => setOpenCards((previous) => {
        const next = new Set(previous);
        if (next.has(rowId)) next.delete(rowId);
        else next.add(rowId);
        return next;
      }),
    }
    : null;
  /* 點卡片空白處＝按那張卡片的開合鈕。用委派而不是每列掛 onClick：列可能是頁面自己畫的 <tr>（renderRow）。
     只認 DOM 裡真的在表格內的點擊：從列裡開出的對話框、選單是 portal，React 事件會冒泡上來，不能算 */
  const handleClick = (event) => {
    onClick?.(event);
    if (!cardContext || event.defaultPrevented) return;
    const { target } = event;
    if (!(target instanceof Element) || !event.currentTarget.contains(target)) return;
    if (target.closest(CARD_CLICK_IGNORE)) return;
    if (globalThis.getSelection?.()?.toString()) return; // 剛選取了一段字，不是要開合
    const toggleCell = [...(target.closest("tr")?.children ?? [])].find((cell) => cell.dataset.cardPart === "toggle");
    if (toggleCell) cardContext.toggle(toggleCell.dataset.rowId);
  };
  const content = (
    <table
      className={className}
      style={fit ? fitStyle : style}
      data-folded={fit?.foldedIds.length ? fit.foldedIds.join(" ") : undefined}
      data-layout={fit?.cards ? "cards" : undefined}
      onClick={cardContext || onClick ? handleClick : undefined}
      {...rest}
    >
      {fit ? (!fit.cards && <FitColgroup table={table} fit={fit} />) : colgroup}
      {children}
    </table>
  );
  if (!fit) return content;
  return (
    <TableFitContext.Provider value={fit}>
      <DataTableCardContext.Provider value={cardContext}>{content}</DataTableCardContext.Provider>
    </TableFitContext.Provider>
  );
}

/* 收欄表格的欄寬：每個顯示中的欄一個 <col>，寬度取 fit（欄寬只寫在 useTableFit 的欄位表一處） */
/* grow 的欄不寫寬度：fixed layout 把表格多出來的寬度全給沒寫寬度的欄，min-width 保證它不小於設定值 */
function FitColgroup({ table, fit }) {
  return (
    <colgroup>
      {table.getAllLeafColumns()
        .filter((column) => !fit.isFolded(column.id))
        .map((column) => (
          <col key={column.id} style={fit.grows?.(column.id) ? undefined : { width: fit.widthOf(column.id) }} />
        ))}
    </colgroup>
  );
}

/** 表頭：每個 header group 一列，`th` 的 class 取 columnDef.meta.thClassName；同 DataTableCells 訂閱語系 */
export function DataTableHead({ table, rowClassName }) {
  "use no memo"; // 同 DataTableCells：header 物件跨 render 不變，快取後 meta／columns 改了表頭不會更新
  const { i18n } = useTranslation();
  const lang = i18n?.language;
  const fit = useTableFitContext();
  return (
    <thead>
      {table.getHeaderGroups().map((headerGroup) => (
        <tr key={headerGroup.id} className={rowClassName}>
          {headerGroup.headers.filter((header) => !fit.isFolded(header.column.id)).map((header) => {
            const meta = header.column.columnDef.meta ?? {};
            return (
              <th
                key={header.id}
                className={meta.thClassName}
                colSpan={header.colSpan > 1 ? header.colSpan : undefined}
                data-align={meta.align}
                {...meta.thProps}
              >
                {header.isPlaceholder ? null : flexRender(header.column.columnDef.header, { ...header.getContext(), lang })}
              </th>
            );
          })}
        </tr>
      ))}
    </thead>
  );
}

/**
 * 一列的所有儲存格。`rowState` 會跟 cell context 一起傳進每欄的 cell（cell 是元件，可以直接用 hook）：
 *   cell: ({ row, rowState }) => …
 *
 * 語系：formatDate／formatNumber 這類 helper 是呼叫當下才讀 i18n.language，靠重繪換格式；
 * 但資料沒變時，編譯後的列與儲存格依 row 快取不會重繪，切換語言後日期會一直是舊格式。
 * 所以這裡訂閱語系，並把 `lang` 放進傳給 cell 的 props：語言一換，每格都拿到新的 props 而重繪。
 */
export function DataTableCells({ row, rowState }) {
  /* 不讓 React Compiler 依 row 快取：v9 的 row 物件跨 render 不變，快取後只改 useTable 的 meta 或 columns
     時儲存格不會重繪（已實測）。外層一重畫就整列重算，與手寫表格相同 */
  "use no memo";
  const { i18n } = useTranslation();
  const lang = i18n?.language;
  /* 收欄時跳過收起的欄；訂閱 context，視窗變寬變窄時即使列元件被快取，儲存格也會重畫 */
  const fit = useTableFitContext();
  const card = useDataTableCardContext();
  const cells = row.getAllCells();
  const shown = cells.filter((cell) => !fit.isFolded(cell.column.id)).map((cell) => {
    const meta = cell.column.columnDef.meta ?? {};
    const tdClassName = typeof meta.tdClassName === "function" ? meta.tdClassName(row) : meta.tdClassName;
    const tdProps = typeof meta.tdProps === "function" ? meta.tdProps(row) : meta.tdProps;
    return (
      <td key={cell.id} className={tdClassName} data-card-part={cell.column.id === fit.selectId ? "select" : undefined} data-align={meta.align} {...tdProps}>
        {flexRender(cell.column.columnDef.cell, { ...cell.getContext(), rowState, lang })}
      </td>
    );
  });
  if (!card) return shown;
  return (
    <>
      {shown}
      <CardExpand row={row} cells={cells} card={card} rowState={rowState} lang={lang} />
    </>
  );
}

/* 卡片的開合鈕（右上）與展開區（按鈕列上方）：展開區依 cardDetails 的順序列出「表頭：儲存格」（或項目自己的 label 與 render）。
   展開過才畫內容（收合時留著，動畫才播得完）；沒展開過的卡片不畫，長清單不用先算每一列的明細 */
function CardExpand({ row, cells, card, rowState, lang }) {
  "use no memo";
  const { t } = useTranslation("components");
  const detailsId = useId();
  const open = card.isOpen(row.id);
  const [rendered, setRendered] = useState(open);
  if (open && !rendered) setRendered(true);
  const table = cells[0]?.getContext().table;
  const headers = rendered ? table?.getFlatHeaders() ?? [] : [];
  /* 字串是欄位 id（找對應的儲存格），物件是不是欄位的項目（自己帶 label 與 render） */
  const items = rendered
    ? card.details
        .map((detail) => (typeof detail === "string" ? cells.find((cell) => cell.column.id === detail) : detail))
        .filter(Boolean)
    : [];
  const label = t("DataTable.cardDetails");
  return (
    <>
      <td data-card-part="toggle" data-row-id={row.id}>
        <button
          type="button"
          aria-expanded={open}
          aria-controls={detailsId}
          aria-label={label}
          title={label}
          onClick={() => card.toggle(row.id)}
        >
          <MIcon name="expand_more" size={20} />
        </button>
      </td>
      <td data-card-part="details" id={detailsId}>
        <Collapse open={open}>
          {rendered && (
            <dl>
              {items.map((item) => {
                if (!item.column) {
                  const value = item.render({ row, rowState, lang });
                  if (value == null || value === "") return null;
                  return (
                    <div key={item.id} data-wide={item.wide || undefined}>
                      <dt>{item.label}</dt>
                      <dd>{value}</dd>
                    </div>
                  );
                }
                const meta = item.column.columnDef.meta ?? {};
                const header = headers.find((candidate) => candidate.column.id === item.column.id);
                const cardLabel = typeof meta.cardLabel === "function" ? meta.cardLabel({ lang }) : meta.cardLabel;
                return (
                  <div key={item.id}>
                    <dt>{cardLabel ?? (header ? flexRender(header.column.columnDef.header, { ...header.getContext(), lang }) : item.column.id)}</dt>
                    <dd>{flexRender(item.column.columnDef.cell, { ...item.getContext(), rowState, lang, cardDetail: true })}</dd>
                  </div>
                );
              })}
            </dl>
          )}
        </Collapse>
      </td>
    </>
  );
}
