import { useLayoutEffect, useState } from "react";

/**
 * 表格窄版（樣式規範「表格」規則四）：依表格區寬度把次要欄位收進主欄，
 * 收到底還放不下就改成一列一張卡片。全站表格不橫捲。
 *
 * columns 依表格欄位順序列出每欄的寬度與收合順序：
 *   [{ id: "name", width: 230 }, …, { id: "node", width: 85, fold: 1 }]
 *   fold      小的先收；沒有 fold 的欄永遠顯示（名稱、狀態、操作這類）
 *   select    勾選框欄（第一欄）：卡片模式放在卡片左上，不算進名稱／狀態／操作的位置
 *   cardFold  表格模式照樣顯示、卡片模式才收起：內容已經畫進卡片主欄的欄（例如監控頁 VM 的名稱欄）
 *   grow      表格比欄寬合計寬時，多出來的寬度全給這欄（通常是會換行的名稱欄），其他欄固定在設定的寬度；
 *             不設的話多出的寬度按比例分給每一欄，操作欄、徽章欄會空出一截、名稱反而照樣折行。
 *             width 仍是它的最小寬度，收欄照算
 *   columns 要放模組層級（常數），每次 render 新建的話會一直重新量。
 *
 * 回傳的 fit 交給 `<DataTable fit={fit}>`，ref 掛在表格外框（.tableWrap）：
 *   isFolded(id)  這欄是否已收起。DataTable 會跳過收起的表頭與儲存格；
 *                 收起的內容改畫在哪一欄由頁面決定（儲存格用 useTableFitContext() 判斷）
 *   foldedIds     收起的欄。DataTable 寫在 <table data-folded="node env">，
 *                 SCSS 可用 [data-folded~="env"] 調整窄版樣式
 *   widthOf(id)   欄寬，DataTable 用來畫 <colgroup>
 *   grows(id)     這欄是否吸收多出來的寬度（grow）：<col> 不寫寬度
 *   minWidth      目前顯示中各欄的寬度合計，給 <table> 的 min-width
 *   cards         收到底仍放不下：一列一張卡片。DataTable 寫 data-layout="cards"，
 *                 table-base／table-wrap 依它排版（第一行名稱＋狀態、最底下一行操作靠右，見 table-cards）；
 *                 卡片上畫什麼由各欄的儲存格依 cards 決定（只留認得出是哪一列＋狀態＋1～2 項關鍵資訊）
 *   selectId      勾選框欄的 id（沒有就是 null），DataTableCells 給它標 data-card-part="select"
 *
 * 量不到寬度（還沒掛上、測試環境）時不收任何欄，跟原本的表格一樣。
 */
export function fitColumns(columns, available) {
  const total = columns.reduce((sum, column) => sum + column.width, 0);
  const folded = new Set();
  if (!(available > 0)) return { folded, minWidth: total, cards: false };
  let width = total;
  const foldOrder = columns.filter((column) => column.fold != null).sort((a, b) => a.fold - b.fold);
  for (const column of foldOrder) {
    if (width <= available) break;
    folded.add(column.id);
    width -= column.width;
  }
  if (width <= available) return { folded, minWidth: width, cards: false };
  /* 卡片：收起的欄照樣收著（卡片只畫主要資訊，其餘點卡片看），不撐 min-width */
  for (const column of columns) {
    if (column.cardFold) folded.add(column.id);
  }
  return { folded, minWidth: 0, cards: true };
}

function buildFit(columns, available, ref) {
  const { folded, minWidth, cards } = fitColumns(columns, available);
  const widths = new Map(columns.map((column) => [column.id, column.width]));
  const growing = new Set(columns.filter((column) => column.grow).map((column) => column.id));
  const selectId = columns.find((column) => column.select)?.id ?? null;
  return {
    /* 收起哪些欄、寬度、是否卡片、勾選欄都一樣時沿用同一個物件，拖拉視窗不會每一像素都重畫整張表。
       勾選欄要算進 key：卡片模式下兩組欄位表收起的欄與 minWidth 可能完全相同，
       只差有沒有勾選欄，沿用舊物件會讓 selectId 停在舊值、勾選格標不到 data-card-part */
    key: `${[...folded].join()}|${minWidth}|${cards}|${selectId ?? ""}`,
    ref,
    foldedIds: [...folded],
    isFolded: (id) => folded.has(id),
    widthOf: (id) => widths.get(id),
    grows: (id) => growing.has(id),
    minWidth,
    cards,
    selectId,
  };
}

/**
 * @param {Array} columns 模組層級的欄位表（見上）
 */
export default function useTableFit(columns) {
  const [element, setElement] = useState(null);
  const [fit, setFit] = useState(() => buildFit(columns, 0, setElement));

  /* layout effect：第一次量完在畫面出現前就重排，不會先閃一下完整欄位再收。
     量的是外框的 clientWidth：卡片模式只換外框的底色、不動框線與內距，切換前後量到的寬度一樣，不會來回跳 */
  useLayoutEffect(() => {
    if (!element) return undefined;
    const update = () => {
      const next = buildFit(columns, element.clientWidth, setElement);
      setFit((previous) => (previous.key === next.key ? previous : next));
    };
    update();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(update);
    observer.observe(element);
    return () => observer.disconnect();
  }, [element, columns]);

  return fit;
}
