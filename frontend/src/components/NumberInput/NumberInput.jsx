import { useState } from "react";
import { snapToRange } from "../../utils/quotaLimits";

/**
 * 可鍵入的數字框：輸入中只要是範圍內的數字就即時往上傳，超出範圍的夾值留到離開欄位（blur／Enter）。
 *
 * 更早之前是在 onChange 就 clamp：全選後打「3」會被立刻壓成下限 20，再打「0」就變 200，
 * 使用者怎麼打都打不出 30。所以這裡用字串草稿接住輸入過程，允許暫時是空白或超出範圍，
 * 欄位顯示的永遠是使用者打的字；但不能等 blur 才更新：配額檢查、規格摘要、送出鈕都要跟著
 * 鍵盤與上下鍵即時變，所以草稿落在 min～max 內時就先 onCommit（對齊步進），
 * 空白、打到一半或超出範圍則先不動定稿值，等離開欄位再一次夾值定稿。
 *
 * - value：目前定稿值（與 min／max／step 同單位）
 * - onCommit(n)：收到夾過、對齊步進後的數字。輸入中（範圍內）與離開欄位時都會呼叫，
 *   值沒變不呼叫；清空或亂打離開欄位就回到原值、不呼叫
 * - 其餘 props（className、disabled、aria-label…）直接落到 <input>
 */
export default function NumberInput({
  value, min, max, step = 1, onCommit, onChange, onBlur, onKeyDown, ...props
}) {
  const [draft, setDraft] = useState(null);

  const toNumber = (raw) => {
    const n = Number(raw);
    return raw.trim() === "" || !Number.isFinite(n) ? null : n;
  };
  const emit = (n) => {
    const snapped = snapToRange(n, { min, max, step });
    if (Number.isFinite(snapped) && snapped !== Number(value)) onCommit(snapped);
  };

  const commit = () => {
    if (draft == null) return;
    setDraft(null);
    const n = toNumber(draft);
    if (n != null) emit(n);
  };

  return (
    <input
      {...props}
      type="number"
      min={min}
      max={max}
      step={step}
      value={draft ?? value}
      onChange={(e) => {
        const raw = e.target.value;
        setDraft(raw);
        /* 範圍內就即時定稿（打字、上下鍵、滾輪都走這裡）；範圍外留給 blur 夾值，免得打「30」的「3」先被壓成 20 */
        const n = toNumber(raw);
        if (n != null && !(n < min) && !(n > max)) emit(n);
        onChange?.(e);
      }}
      onBlur={(e) => { commit(); onBlur?.(e); }}
      onKeyDown={(e) => {
        /* Enter 只定稿、不送出表單；真正送出要按送出鈕 */
        if (e.key === "Enter") { e.preventDefault(); e.currentTarget.blur(); }
        onKeyDown?.(e);
      }}
    />
  );
}
