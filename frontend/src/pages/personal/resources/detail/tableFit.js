/* 資源詳情各分頁表格的窄版收欄（hooks/useTableFit，樣式規範「表格」規則四）。
   欄寬只寫在這裡；正式分頁與使用導覽的示範表（ResourceDetailGuideDemo）共用同一份，兩邊收欄與改卡片的寬度才會一致。
   常數獨立成檔：元件檔混著輸出常數會破壞 Vite 的熱更新。
   表格區寬度：1366 筆電約 929px、1440 開著 AI 助手約 552px、手機 360／320 約 326／286px（防火牆在卡片內再少 32px）。 */

/* 快照：依序收起描述、建立時間，都改寫在名稱底下；名稱與操作永遠在。
   操作欄放「還原」「刪除」兩顆文字鈕（英文 Restore／Delete 約 198px）加左右內距（16＋24）。
   全部 850px；1440 開著 AI 助手收到只剩名稱、操作 460px；手機放不下改成卡片：
   名稱（含徽章）、建立時間、描述各一行，還原與刪除在卡片底部 */
export const SNAPSHOT_FIT_COLUMNS = Object.freeze([
  { id: "name", width: 220 },
  { id: "description", width: 220, fold: 1 },
  { id: "snaptime", width: 170, fold: 2 },
  { id: "actions", width: 240 },
]);

/* 備份：依序收起大小、描述，都改寫在建立時間底下；建立時間（這一筆是哪個還原點）與操作永遠在。
   全部 770px；1440 開著 AI 助手收到只剩建立時間、操作 420px；手機改成卡片：
   建立時間、大小、描述各一行，還原與刪除在卡片底部 */
export const BACKUP_FIT_COLUMNS = Object.freeze([
  { id: "created_at", width: 180 },
  { id: "description", width: 240, fold: 2 },
  { id: "size", width: 110, fold: 1 },
  { id: "actions", width: 240 },
]);

/* 操作紀錄：依序收起動作（徽章改畫在詳細內容上方）、操作者（改寫在時間底下）；時間與詳細永遠在。
   同全站稽核日誌的收法。詳細欄 340px：多出來的寬度依欄寬比例分，這一欄拿最多。
   全部 850px；1440 開著 AI 助手收到只剩時間、詳細 510px；手機改成卡片：
   第一行時間＋動作徽章，底下操作者、詳細全文；操作者的 Email 點卡片展開 */
export const AUDIT_FIT_COLUMNS = Object.freeze([
  { id: "created_at", width: 170 },
  { id: "operator", width: 180, fold: 2 },
  { id: "action", width: 160, fold: 1 },
  { id: "details", width: 340 },
]);
export const AUDIT_CARD_DETAILS = Object.freeze(["operator"]);

/* 防火牆規則：依序收起備註、順序（#）、協定、來源／目的；方向、Port、動作、操作永遠在。
   收起的協定接在 Port 前面（「TCP 80, 443」），來源／目的與備註各一行寫在 Port 底下；順序收起後不寫（列的先後就是順序）。
   來源／目的欄 165px：192.168.100.0/24 這類位址一行放得下。操作欄放啟用開關＋刪除鈕加左右內距（16＋24）。
   全部 893px（1366 筆電的卡片內約 897px 不用收）；1440 開著 AI 助手（約 520px）收到只剩四欄 446px；
   手機改成卡片：方向在卡片上不另外一格（cardFold），由 Port 那一格畫成第一行「方向徽章＋協定 Port」，
   右邊是動作徽章，底下來源／目的；啟用開關與刪除鈕在卡片底部；順序與備註點卡片展開 */
const RULE_BASE_FIT_COLUMNS = [
  { id: "pos", width: 48, fold: 2 },
  { id: "direction", width: 96, cardFold: true },
  { id: "protocol", width: 84, fold: 3 },
  { id: "port", width: 130 },
  { id: "source", width: 165, fold: 4 },
  { id: "action", width: 96 },
  { id: "note", width: 150, fold: 1 },
];
/* 全部規則都是連線管理的鎖定規則時沒有操作欄 */
export const RULE_FIT_COLUMNS = Object.freeze(RULE_BASE_FIT_COLUMNS);
export const RULE_FIT_COLUMNS_WITH_ACTIONS = Object.freeze([
  ...RULE_BASE_FIT_COLUMNS,
  { id: "actions", width: 124 },
]);
