import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { afterEach, beforeEach, describe, expect, test } from "vitest";
import { buildAboutInfo } from "../../scripts/aboutInfo.mjs";

const fixtures = [];
let savedEnv;

beforeEach(() => {
  savedEnv = {
    SKYLAB_REPO_URL: process.env.SKYLAB_REPO_URL,
    SOURCE_COMMIT: process.env.SOURCE_COMMIT,
    VITE_SENTRY_RELEASE: process.env.VITE_SENTRY_RELEASE,
  };
  delete process.env.SKYLAB_REPO_URL;
  delete process.env.SOURCE_COMMIT;
  delete process.env.VITE_SENTRY_RELEASE;
});

afterEach(() => {
  for (const [key, value] of Object.entries(savedEnv)) {
    if (value === undefined) delete process.env[key];
    else process.env[key] = value;
  }
  for (const root of fixtures.splice(0)) {
    rmSync(root, { recursive: true, force: true });
  }
});

/* 用臨時目錄組一個假的前端根目錄：package.json 列出依賴，node_modules 裡放各套件的
   package.json，讓 buildAboutInfo 走跟真實建置一樣的讀檔路徑 */
function createFixture(dependencies) {
  const root = mkdtempSync(path.join(tmpdir(), "about-info-"));
  fixtures.push(root);
  writeFileSync(
    path.join(root, "package.json"),
    JSON.stringify({
      name: "fixture",
      version: "1.0.0",
      dependencies: Object.fromEntries(Object.keys(dependencies).map((name) => [name, "^1.0.0"])),
    }),
  );
  for (const [name, meta] of Object.entries(dependencies)) {
    const dir = path.join(root, "node_modules", ...name.split("/"));
    mkdirSync(dir, { recursive: true });
    writeFileSync(
      path.join(dir, "package.json"),
      JSON.stringify({ name, version: "1.0.0", license: "MIT", ...meta }),
    );
  }
  return root;
}

function byName(info, name) {
  return info.dependencies.find((dep) => dep.name === name);
}

describe("buildAboutInfo repository override", () => {
  test("explicit override wins over process.env", () => {
    process.env.SKYLAB_REPO_URL = "https://github.com/example/from-env";
    const root = createFixture({});

    expect(buildAboutInfo(root, "https://github.com/example/from-arg").repository).toBe(
      "https://github.com/example/from-arg",
    );
  });

  test("falls back to process.env, then to the upstream default", () => {
    const root = createFixture({});

    process.env.SKYLAB_REPO_URL = "https://github.com/example/from-env";
    expect(buildAboutInfo(root).repository).toBe("https://github.com/example/from-env");

    delete process.env.SKYLAB_REPO_URL;
    expect(buildAboutInfo(root).repository).toBe("https://github.com/SkyLab-tw/SkyLab");
    expect(buildAboutInfo(root, "").repository).toBe("https://github.com/SkyLab-tw/SkyLab");
    // compose 沒設定時傳進來的是空字串，空字串也要退回上游預設
    process.env.SKYLAB_REPO_URL = "";
    expect(buildAboutInfo(root).repository).toBe("https://github.com/SkyLab-tw/SkyLab");
  });
});

describe("buildAboutInfo repository normalization", () => {
  test("expands npm owner/repo shorthand into a GitHub URL", () => {
    const root = createFixture({
      "react-markdown": { repository: "remarkjs/react-markdown" },
      "rehype-sanitize": { repository: "rehypejs/rehype-sanitize" },
      "remark-gfm": { repository: "remarkjs/remark-gfm" },
    });

    const info = buildAboutInfo(root);

    expect(byName(info, "react-markdown").repository).toBe("https://github.com/remarkjs/react-markdown");
    expect(byName(info, "rehype-sanitize").repository).toBe("https://github.com/rehypejs/rehype-sanitize");
    expect(byName(info, "remark-gfm").repository).toBe("https://github.com/remarkjs/remark-gfm");
  });

  test("expands github: shorthand and strips a trailing .git", () => {
    const root = createFixture({
      "about-fixture-github-prefix": { repository: "github:example/project" },
      "about-fixture-github-git": { repository: "github:example/project.git" },
      "about-fixture-object-form": { repository: { url: "example/object-form" } },
    });

    const info = buildAboutInfo(root);

    expect(byName(info, "about-fixture-github-prefix").repository).toBe("https://github.com/example/project");
    expect(byName(info, "about-fixture-github-git").repository).toBe("https://github.com/example/project");
    expect(byName(info, "about-fixture-object-form").repository).toBe("https://github.com/example/object-form");
  });

  test("falls back to homepage when repository is neither http(s) nor shorthand", () => {
    const root = createFixture({
      "about-fixture-no-homepage": { repository: "not-a-url" },
      "about-fixture-with-homepage": {
        repository: "not-a-url",
        homepage: "https://example.com/about-fixture-with-homepage",
      },
      "about-fixture-scp-style": {
        repository: "git@github.com:example/scp-style.git",
        homepage: "https://example.com/about-fixture-scp-style",
      },
    });

    const info = buildAboutInfo(root);

    expect(byName(info, "about-fixture-no-homepage").repository).toBe("");
    expect(byName(info, "about-fixture-with-homepage").repository).toBe(
      "https://example.com/about-fixture-with-homepage",
    );
    expect(byName(info, "about-fixture-scp-style").repository).toBe(
      "https://example.com/about-fixture-scp-style",
    );
  });

  test("keeps existing git URL forms normalized", () => {
    const root = createFixture({
      "about-fixture-git-plus": { repository: "git+https://github.com/example/git-plus.git" },
      "about-fixture-git-protocol": { repository: "git://github.com/example/git-protocol.git" },
      "about-fixture-ssh": { repository: "ssh://git@github.com/example/ssh.git" },
      "about-fixture-fragment": { repository: "https://github.com/example/fragment#readme" },
    });

    const info = buildAboutInfo(root);

    expect(byName(info, "about-fixture-git-plus").repository).toBe("https://github.com/example/git-plus");
    expect(byName(info, "about-fixture-git-protocol").repository).toBe("https://github.com/example/git-protocol");
    expect(byName(info, "about-fixture-ssh").repository).toBe("https://github.com/example/ssh");
    expect(byName(info, "about-fixture-fragment").repository).toBe("https://github.com/example/fragment");
  });
});
