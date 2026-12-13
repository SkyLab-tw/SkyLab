import { createContext, useContext } from "react";

/* useTableFit 的結果，由 <DataTable fit> 提供給表格裡的列與儲存格：
   自己畫 <td> 的列（群組列、建立中的列）要跳過收起的欄，主欄要把收起的內容畫進來，卡片模式只畫主要資訊。
   context 獨立成檔，元件檔混輸出 context 會讓熱更新時 useContext 拿到 null。
   沒有 Provider（表格沒用 fit）時什麼都不收、也不是卡片 */
const NO_FIT = Object.freeze({ isFolded: () => false, cards: false, selectId: null });

export const TableFitContext = createContext(NO_FIT);

export function useTableFitContext() {
  return useContext(TableFitContext);
}

/* 卡片模式「點卡片原地展開」（DataTable 的 cardDetails）：哪些欄列在展開區、哪幾張卡片展開中。
   沒傳 cardDetails 或不是卡片模式時是 null，DataTableCells 就不畫開合鈕與展開區 */
export const DataTableCardContext = createContext(null);

export function useDataTableCardContext() {
  return useContext(DataTableCardContext);
}
