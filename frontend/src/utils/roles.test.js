import { describe, expect, test } from "vitest";
import { canTeachUser, canViewStudentCourses, isAdminUser } from "./roles";

describe("isAdminUser", () => {
  test("超級使用者或 admin 角色才算管理員，一律回布林值", () => {
    expect(isAdminUser({ is_superuser: true, role: "student" })).toBe(true);
    expect(isAdminUser({ is_superuser: false, role: "admin" })).toBe(true);
    expect(isAdminUser({ role: "teacher" })).toBe(false);
    expect(isAdminUser({ role: "student" })).toBe(false);
    expect(isAdminUser(null)).toBe(false);
    expect(isAdminUser(undefined)).toBe(false);
  });
});

describe("canTeachUser", () => {
  test("管理員與老師可以教課，學生與未登入不行", () => {
    expect(canTeachUser({ is_superuser: true })).toBe(true);
    expect(canTeachUser({ role: "admin" })).toBe(true);
    expect(canTeachUser({ role: "teacher" })).toBe(true);
    expect(canTeachUser({ role: "student" })).toBe(false);
    expect(canTeachUser(null)).toBe(false);
  });
});

describe("canViewStudentCourses", () => {
  test("管理員與學生看得到課程入口，老師要有修課才看得到", () => {
    expect(canViewStudentCourses({ role: "admin" })).toBe(true);
    expect(canViewStudentCourses({ role: "teacher", is_superuser: true })).toBe(true);
    expect(canViewStudentCourses({ role: "student" })).toBe(true);
    expect(canViewStudentCourses({ role: "teacher" })).toBe(false);
    expect(canViewStudentCourses({ role: "teacher" }, { takesCourses: false })).toBe(false);
    expect(canViewStudentCourses(null)).toBe(false);
  });

  test("老師也在別人班上修課時，課程入口對他開放", () => {
    expect(canViewStudentCourses({ role: "teacher" }, { takesCourses: true })).toBe(true);
    expect(canViewStudentCourses(null, { takesCourses: true })).toBe(false);
  });
});
