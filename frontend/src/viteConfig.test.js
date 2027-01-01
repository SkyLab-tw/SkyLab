import { afterEach, describe, expect, test, vi } from "vitest";

vi.mock("vite", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    loadEnv: () => ({ SKYLAB_REPO_URL: "https://github.com/example/from-dotenv" }),
  };
});

import viteConfig from "../vite.config.js";

const originalEnableSignup = process.env.ENABLE_SIGNUP;
const originalRepoUrl = process.env.SKYLAB_REPO_URL;

afterEach(() => {
  if (originalEnableSignup === undefined) {
    delete process.env.ENABLE_SIGNUP;
  } else {
    process.env.ENABLE_SIGNUP = originalEnableSignup;
  }
  if (originalRepoUrl === undefined) {
    delete process.env.SKYLAB_REPO_URL;
  } else {
    process.env.SKYLAB_REPO_URL = originalRepoUrl;
  }
});

describe("vite.config define", () => {
  test("註冊開關由後端決定，建置設定不注入 import.meta.env.ENABLE_SIGNUP", () => {
    process.env.ENABLE_SIGNUP = "false";
    const config = viteConfig({ mode: "test", command: "build" });
    expect(Object.keys(config.define ?? {})).not.toContain(
      "import.meta.env.ENABLE_SIGNUP",
    );
    expect(JSON.stringify(config.define ?? {})).not.toContain("ENABLE_SIGNUP");
  });

  test("其餘 define 仍保留", () => {
    const config = viteConfig({ mode: "test", command: "build" });
    expect(config.define).toHaveProperty("__SKYLAB_ABOUT__");
    expect(JSON.parse(config.define.__SKYLAB_ABOUT__).name).toBe("SkyLab");
  });

  test("SKYLAB_REPO_URL 傳進 __SKYLAB_ABOUT__ 的 repository", () => {
    process.env.SKYLAB_REPO_URL = "https://github.com/example/fork";
    const config = viteConfig({ mode: "test", command: "build" });
    expect(JSON.parse(config.define.__SKYLAB_ABOUT__).repository).toBe(
      "https://github.com/example/fork",
    );
  });

  test("只寫在根目錄 .env 的 SKYLAB_REPO_URL 也會傳進 __SKYLAB_ABOUT__", () => {
    delete process.env.SKYLAB_REPO_URL;
    const config = viteConfig({ mode: "test", command: "build" });
    expect(JSON.parse(config.define.__SKYLAB_ABOUT__).repository).toBe(
      "https://github.com/example/from-dotenv",
    );
  });
});
