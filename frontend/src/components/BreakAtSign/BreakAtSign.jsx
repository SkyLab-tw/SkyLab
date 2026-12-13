/**
 * 信箱在 @ 後面給一個換行點（<wbr>）：窄欄放不下時整段「帳號@」留在上一行、網域換到下一行，
 * 不會從帳號中間隨便折開；<wbr> 不是字元，複製出來的信箱不受影響。不是信箱（沒有 @）就原樣顯示。
 * 外層要允許換行（不能是 text-truncate 的 nowrap）才有作用。資源回收桶、使用者管理的手機卡片在用。
 */
export default function BreakAtSign({ text }) {
  const at = text.indexOf("@");
  if (at < 0) return text;
  return <>{text.slice(0, at + 1)}<wbr />{text.slice(at + 1)}</>;
}
