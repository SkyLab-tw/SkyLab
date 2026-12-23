import * as fc from "fast-check";
import { describe, expect, it } from "vitest";
import { canTeachUser, canViewStudentCourses, isAdminUser } from "./roles";

/* 後端回的使用者物件，加上欄位缺漏、型別怪異（"true" 字串、數字）的情況 */
const userArb = fc.oneof(
  fc.record(
    {
      role: fc.oneof(fc.constantFrom("admin", "teacher", "student", "Admin", ""), fc.string({ maxLength: 8 }), fc.constant(null)),
      is_superuser: fc.oneof(fc.boolean(), fc.constant(null), fc.constant(undefined), fc.constant(0), fc.constant(1), fc.constant("true")),
    },
    { requiredKeys: [] },
  ),
  fc.constant(null),
  fc.constant(undefined),
);

const loggedIn = (user) => Boolean(user);

describe("role helper properties", () => {
  it("always answers with a boolean and never throws, whatever the user object looks like", async () => {
    await fc.assert(
      fc.property(fc.oneof(userArb, fc.anything({ withNullPrototype: false })), fc.boolean(), (user, takesCourses) => {
        expect(typeof isAdminUser(user)).toBe("boolean");
        expect(typeof canTeachUser(user)).toBe("boolean");
        expect(typeof canViewStudentCourses(user, { takesCourses })).toBe("boolean");
      }),
    );
  });

  it("treats every admin as someone who can teach", async () => {
    await fc.assert(
      fc.property(userArb, (user) => {
        if (isAdminUser(user)) expect(canTeachUser(user)).toBe(true);
      }),
    );
  });

  // Regression: eccaee9a 學生課程頁要對管理員開放；一般老師平常用班級管理，有修課時才有入口
  it("opens the course entry to admins and students always, to plain teachers only when they take a class", async () => {
    await fc.assert(
      fc.property(userArb, fc.boolean(), (user, takesCourses) => {
        const allowed = canViewStudentCourses(user, { takesCourses });
        /* 直接看原始欄位，不經 isAdminUser／canTeachUser：超級使用者或 admin 角色＝管理員 */
        const admin = loggedIn(user) && (Boolean(user.is_superuser) || user.role === "admin");
        if (!loggedIn(user)) expect(allowed).toBe(false);
        else if (admin) expect(allowed).toBe(true);
        else if (user.role === "teacher") expect(allowed).toBe(takesCourses);
        else expect(allowed).toBe(true);
      }),
    );
  });

  it("never takes the course entry away because the user also takes a class", async () => {
    await fc.assert(
      fc.property(userArb, (user) => {
        if (canViewStudentCourses(user, { takesCourses: false })) {
          expect(canViewStudentCourses(user, { takesCourses: true })).toBe(true);
        }
        expect(canViewStudentCourses(user)).toBe(canViewStudentCourses(user, { takesCourses: false }));
      }),
    );
  });
});
