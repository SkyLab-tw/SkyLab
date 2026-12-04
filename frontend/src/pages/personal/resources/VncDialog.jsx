import { useEffect, useId, useRef, useState } from "react";
import Modal from "../../../components/Modal/Modal";
import VncConsole from "./VncConsole";
import styles from "./ConsoleDialog.module.scss";

/**
 * VM 控制台的彈出視窗。這裡只有外框與關閉動畫；標題列與遠端畫面是 VncConsole，
 * 詳情頁的「畫面」分頁用的是同一個。
 */
export default function VncDialog({ resource, onClose }) {
  const [closing, setClosing] = useState(false);
  const closeTimerRef = useRef(null);
  const dialogRef = useRef(null);
  const titleId = useId();

  /* 卸載時清掉離場動畫的計時器，不讓已消失的元件回頭呼叫 onClose */
  useEffect(() => () => window.clearTimeout(closeTimerRef.current), []);

  function handleClose() {
    // 先播放離場動畫，再通知父層卸載
    if (closing) return;
    setClosing(true);
    closeTimerRef.current = window.setTimeout(onClose, 150);
  }

  return (
    /* 畫面型：蓋過 AI 助手，鍵盤全部交給遠端桌面，所以 Esc 不關 */
    <Modal
      ref={dialogRef}
      bare
      layer="screen"
      size="xl"
      className={styles.dialog}
      closing={closing}
      onClose={handleClose}
      aria-labelledby={titleId}
    >
      <VncConsole resource={resource} frameRef={dialogRef} titleId={titleId} onClose={handleClose} />
    </Modal>
  );
}
