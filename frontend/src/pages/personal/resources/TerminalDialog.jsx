import { useId, useRef, useState } from "react";
import Modal from "../../../components/Modal/Modal";
import TerminalConsole from "./TerminalConsole";
import styles from "./ConsoleDialog.module.scss";

/**
 * LXC 終端機的彈出視窗。這裡只有外框與關閉動畫；標題列與終端本體是 TerminalConsole，
 * 詳情頁的「畫面」分頁用的是同一個。
 */
export default function TerminalDialog({ resource, onClose }) {
  const [closing, setClosing] = useState(false);
  const dialogRef = useRef(null);
  const titleId = useId();

  // 先播放離場動畫，再通知父層卸載
  function handleClose() {
    if (closing) return;
    setClosing(true);
    setTimeout(onClose, 150);
  }

  return (
    /* 畫面型：蓋過 AI 助手，鍵盤全部交給終端機（Tab 補全、vim 的 Esc），所以 Esc 不關；
       點到視窗旁邊也不關（誤點會打斷正在做的事），只能按標題列的 × */
    <Modal
      ref={dialogRef}
      bare
      layer="screen"
      backdropClose={false}
      size="lg"
      className={styles.dialog}
      closing={closing}
      onClose={handleClose}
      aria-labelledby={titleId}
    >
      <TerminalConsole resource={resource} frameRef={dialogRef} titleId={titleId} onClose={handleClose} />
    </Modal>
  );
}
