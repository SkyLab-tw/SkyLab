/* 圖表 y 軸的整數刻度：給資料最大值，回傳等距的刻度（由 0 起算）。
   用在數值沒有天然上限的圖（Tokens 用量）：直接拿「最大值 × 1.3」當上限會得到 163027 這種零頭，
   而且最上面一格跟其他格不等距。這裡把每格的間距取成好讀的數（1、1.5、2、2.5、3、4、5、6、8 × 10 的次方），
   最上面一格留至少一成的空間，線不會頂到圖框。
   獨立成檔：元件檔混著輸出函式會破壞 Vite 的熱更新。 */

const NICE_STEPS = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10];

export function niceTicks(dataMax, intervals = 4, { integer = true } = {}) {
  const max = Number.isFinite(dataMax) && dataMax > 0 ? dataMax : 0;
  /* 沒有資料或全是 0：畫 0～intervals，每格 1 */
  if (max === 0) return Array.from({ length: intervals + 1 }, (_, index) => index);
  const rawStep = (max * 1.1) / intervals;
  const magnitude = 10 ** Math.floor(Math.log10(rawStep));
  const factor = NICE_STEPS.find((candidate) => candidate * magnitude >= rawStep) ?? 10;
  /* 整數資料（次數、Tokens）的間距取整數，不出現 0.5、1.5 這種刻度 */
  const step = integer ? Math.max(Math.ceil(factor * magnitude), 1) : factor * magnitude;
  /* 乘完再四捨五入到合理位數，避免 1.5 × 1000 變成 1500.0000000000002 */
  return Array.from({ length: intervals + 1 }, (_, index) => Number((step * index).toPrecision(12)));
}
