import { useTranslation } from "react-i18next";
import styles from "../FirewallPage.module.scss";
import MIcon from "../../../../components/MIcon";
import NodeHandles from "./NodeHandles";
import MachineKindBadge from "../../../../components/MachineKindBadge/MachineKindBadge";

const STATUS_COLOR = { running: "var(--color-success)", stopped: "var(--color-danger)" };

/* 歸屬徽章的說明：老師看學生機器、學生看自己的課堂機、管理員看別人的個人機。
   快速練習機一律唯讀（掛鎖），說明直接講原因 */
function originHint(t, data, readOnly) {
  if (data.machine_kind === "quick_practice") {
    return data.owner_name
      ? t("VMNode.originQuickPracticeOwner", { owner: data.owner_name })
      : t("VMNode.originQuickPractice");
  }
  if (data.teaching_class_name && data.owner_name) {
    return t("VMNode.originStudent", { owner: data.owner_name, cls: data.teaching_class_name });
  }
  if (data.teaching_class_name) {
    return t("VMNode.originClassReadOnly", { cls: data.teaching_class_name });
  }
  if (data.owner_name) return t("VMNode.originOwner", { owner: data.owner_name });
  /* 自己的機器沒有擁有者名：唯讀就講沒有管理權，否則交回徽章自己的說明，不要出現空白的「擁有者：」 */
  return readOnly ? t("VMNode.originNoPermission") : undefined;
}

/* 班級機的主機名是 {班級代碼}-{環境節點序號}-{成員序號}，補加學生的工作與重試的工作
   會在節點序號與成員序號之間多一段 {j|r} 加 8 位十六進位字元的隨機碼：
   cls-973465c8-2-j1a2b3c4d-1、cls-973465c8-2-r1a2b3c4d-1。這段隨機碼不是節點或成員序號，
   要先略過它，剩下的最後兩段才是節點序號加成員序號，同一位學生的多台機器尾段一定不同。
   拿不到尾段（主機名沒有分段）時回 null，呼叫端退回只寫學生名 */
function hostnameTail(name) {
  const parts = String(name ?? "")
    .split("-")
    .filter((part) => part && !/^[jr][0-9a-f]{8}$/.test(part));
  return parts.length > 1 ? parts.slice(-2).join("-") : null;
}

export default function VMNode({ data, selected }) {
  const { t } = useTranslation("network");
  const statusColor = STATUS_COLOR[data.status] ?? "var(--color-status-neutral)";
  const exposed = data.exposed_count ?? 0;
  const readOnly = data.can_manage === false;
  /* 同一班的主機名都是 cls-xxxx-1-1，截斷後分不出誰是誰：老師視角主標改學生名。
     但多節點環境裡同一位學生有多台機器，只寫學生名會看到好幾張一模一樣的卡片，
     分不出哪台是哪台，所以接上主機名尾段當節點辨識，主機名仍放滑過提示。
     辨識段放最前面：卡片只有約 107px 寬，名稱放前面時尾段會被省略號截掉；
     放前面時截斷只切到姓名，防火牆狀態不明時右側多了「不明」文字也看得到節點序號 */
  const studentView = Boolean(data.teaching_class_name && data.owner_name);
  const tail = studentView ? hostnameTail(data.name) : null;
  const title = studentView
    ? tail
      ? `${tail} · ${data.owner_name}`
      : data.owner_name
    : data.name;
  /* 名稱與 IP 都可能被截斷：滑過一律看得到完整內容（老師視角是「學生名 · 主機名」） */
  const titleHint = studentView ? `${data.owner_name} · ${data.name}` : title;
  const meta = data.ip_address ?? `vmid:${data.vmid}`;
  /* 讀不到防火牆選項或規則時，firewall_enabled 是預設值、不可信：要顯示狀態不明，
     不能照它畫成防火牆關閉 */
  const firewallUnknown = data.firewall_read_failed === true;
  /* 群組框內：框標題已寫明班級／類型，徽章只在唯讀（要掛鎖頭）時保留 */
  const showBadge = !data.inGroup || readOnly;

  return (
    <div className={`${styles.vmNode} ${selected ? styles.nodeSelected : ""} ${readOnly ? styles.nodeReadOnly : ""}`}>
      {/* data.connectable=false：整張圖只能看（資源詳情裡沒有管理權的機器），連接點不出現 */}
      <NodeHandles dragStartSide="right" connectable={data.connectable !== false} />
      {/* 機器來源徽章與我的資源同一套：學生機器帶學生名，唯讀的課堂機掛鎖 */}
      {showBadge && <MachineKindBadge
        kind={data.machine_kind}
        classRelation={data.class_relation}
        ownerName={data.owner_name}
        teachingClassName={data.teaching_class_name}
        readOnly={readOnly}
        solid
        className={styles.originBadge}
        title={originHint(t, data, readOnly)}
      />}

      <div className={styles.vmStatus} style={{ background: statusColor }} />
      <div className={styles.vmInfo}>
        <span className={styles.vmName} title={titleHint}>{title}</span>
        <span className={styles.vmMeta} title={meta}>{meta}</span>
      </div>
      {firewallUnknown ? (
        <span className={styles.firewallUnknown} title={t("VMNode.firewallUnknownHint")}>
          <MIcon name="help" size={15} />
          {t("VMNode.firewallUnknown")}
        </span>
      ) : (
        <MIcon name={data.firewall_enabled ? "security" : "shield"} size={15} />
      )}
      {/* 有對外開放的機器一眼可辨，不必逐條點線確認暴露面 */}
      {exposed > 0 && (
        <span
          className={styles.exposedBadge}
          title={t("VMNode.exposedHint", { count: exposed })}
        >
          <MIcon name="public" size={11} />
          {exposed}
        </span>
      )}
    </div>
  );
}
