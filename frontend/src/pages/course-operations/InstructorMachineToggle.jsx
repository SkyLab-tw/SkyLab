import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useToast } from "../../hooks/useToast";
import { TeachingClassesService } from "../../services/teachingClasses";
import shared from "./CourseOperations.module.scss";

/* 「老師也要一套機器」：開班的老師也拿一套和學生相同的機器，建立班級時後端預設就加上。
   機器一律歸班級擁有者（管理員代操作別人的班級時也是），所以文案寫「老師」不寫「我」。
   名單還能改的兩個地方共用：建立班級第二步、班級工作頁的學生名單。
   勾選狀態就是後端那一列成員（enabled 由班級資料決定），改了立刻存，存回來的班級交給頁面套用；
   外距與外框由各頁自己的 className 決定 */
export default function InstructorMachineToggle({ classId, enabled, disabled = false, onChanged, className = "" }) {
  const { t } = useTranslation("teaching");
  const toast = useToast();
  const [saving, setSaving] = useState(false);

  async function change(event) {
    const next = event.target.checked;
    setSaving(true);
    try {
      onChanged(await TeachingClassesService.setInstructorMachine(classId, next));
    } catch (error) {
      toast.error(error?.message ?? t("InstructorMachineToggle.saveFailed"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <label className={`${shared.instructorToggle} ${className}`} data-guide="class-instructor-machine">
      <input type="checkbox" checked={enabled} disabled={disabled || saving} onChange={change} />
      <div>
        <strong>{t("InstructorMachineToggle.label")}</strong>
        <small>{t("InstructorMachineToggle.hint")}</small>
      </div>
    </label>
  );
}
