// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { AuthSessionStatus } from "./services/authSession";

const auth = vi.hoisted(() => ({ value: null }));

vi.mock("./contexts/AuthContext", () => ({ useAuth: () => auth.value }));
vi.mock("./pages/setup/useSetupStatus", () => ({
  useSetupStatus: () => ({ status: { completed: true }, loading: false, setupRequired: false }),
}));
vi.mock("./pages/login/LoginPage", () => ({ default: () => <p data-testid="login">login</p> }));
vi.mock("./pages/login/LoginPreflightPage", () => ({
  default: () => <p data-testid="login-preflight">preflight</p>,
}));
vi.mock("./layout/DashboardLayout", () => ({ default: () => null }));
vi.mock("./pages/dev/DevStylePage", () => ({
  default: () => <p data-testid="dev-style">dev style</p>,
}));

import App from "./App";

function CurrentPath() {
  return <output data-testid="path">{useLocation().pathname}</output>;
}

function FullPath() {
  const location = useLocation();
  return <output data-testid="full-path">{`${location.pathname}${location.search}`}</output>;
}

function LocationState() {
  return <output data-testid="state">{JSON.stringify(useLocation().state)}</output>;
}

function GoTo({ to }) {
  const navigate = useNavigate();
  return (
    <button type="button" data-testid="go" onClick={() => navigate(to)}>
      go
    </button>
  );
}

function setAuthenticated(id = 1) {
  auth.value = {
    ...auth.value,
    user: { id, role: "student", email: "student@example.edu" },
    authStatus: AuthSessionStatus.AUTHENTICATED,
    signedOut: false,
    expiredUserId: null,
  };
}

/* 模擬 AuthContext 在登出／過期時把 user 清掉，並設上 signedOut 或 expiredUserId */
function setAnonymous({ signedOut = false, expiredUserId = null } = {}) {
  auth.value = {
    ...auth.value,
    user: null,
    authStatus: AuthSessionStatus.ANONYMOUS,
    signedOut,
    expiredUserId,
  };
}

function renderApp() {
  return (
    <MemoryRouter initialEntries={["/class-management/42"]}>
      <App />
      <FullPath />
      <LocationState />
    </MemoryRouter>
  );
}

let host;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  auth.value = {
    user: null,
    loading: false,
    authStatus: AuthSessionStatus.ANONYMOUS,
    authError: null,
    retrySession: () => {},
    loginPreflightPending: false,
    signedOut: false,
    expiredUserId: null,
  };
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

/* 介紹頁已搬到獨立官網（site/）：平台本身未登入時 / 跟其他路徑一樣直接進登入頁 */
test.each(["/", "/my-resources"])("未登入開 %s 會導向登入頁", async (path) => {
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={[path]}>
        <App />
        <CurrentPath />
      </MemoryRouter>,
    );
  });

  expect(host.querySelector('[data-testid="path"]').textContent).toBe("/login");
  expect(host.querySelector('[data-testid="login"]')).not.toBeNull();
});

/* 開發用樣式對照頁提早回傳時，App 也要跟著導航重繪：按「回到首頁」改了網址，
   畫面就不能還停在樣式對照頁。window.location 也設成 /dev/style，
   讓「只讀 window.location」的舊寫法初始畫面正確、只有導航後不重繪才會掛掉 */
test("/dev/style 導航離開後畫面跟著換頁", async () => {
  window.history.pushState(null, "", "/dev/style");
  try {
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/dev/style"]}>
          <App />
          <GoTo to="/dashboard" />
        </MemoryRouter>,
      );
    });

    expect(host.querySelector('[data-testid="dev-style"]')).not.toBeNull();

    await act(async () => {
      host.querySelector('[data-testid="go"]').click();
    });

    expect(host.querySelector('[data-testid="dev-style"]')).toBeNull();
    expect(host.querySelector('[data-testid="login"]')).not.toBeNull();
  } finally {
    window.history.pushState(null, "", "/");
  }
});

/* 未登入開深層連結（例如推播通知的 /jobs?job=…）時，導去登入頁要帶上原本的路徑 */
test("未登入開深層連結導向登入頁時帶上原本路徑", async () => {
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={["/jobs?job=abc"]}>
        <App />
        <FullPath />
        <LocationState />
      </MemoryRouter>,
    );
  });

  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/login");
  expect(JSON.parse(host.querySelector('[data-testid="state"]').textContent)).toEqual({
    from: "/jobs?job=abc",
  });
});

test("登入後回到登入前記下的站內路徑", async () => {
  setAuthenticated();
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={[{ pathname: "/login", state: { from: "/jobs?job=abc" } }]}>
        <App />
        <FullPath />
      </MemoryRouter>,
    );
  });

  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/jobs?job=abc");
});

test("登入後沒有記下路徑時回到首頁", async () => {
  setAuthenticated();
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={["/login"]}>
        <App />
        <FullPath />
      </MemoryRouter>,
    );
  });

  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/dashboard");
});

/* 已登入仍要能用重設密碼信的連結：帶 token 時留在登入頁，LoginPage 依 token
   顯示重設密碼畫面，不要把人導去首頁；查詢字串也要原樣保留，token 才傳得到 */
test("已登入者帶 ?token= 開 /login 時不會被導去 /dashboard", async () => {
  setAuthenticated();
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={["/login?token=abc"]}>
        <App />
        <FullPath />
      </MemoryRouter>,
    );
  });

  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/login?token=abc");
  expect(host.querySelector('[data-testid="login"]')).not.toBeNull();
});

/* LoginPage 掛載後會用 replaceState 把 #token= 從網址清掉（只留在元件狀態），
   router 的 location 還留著片段。App 重繪時依 router 的 location 判斷，
   不能因為 window.location.hash 已空就把人導去首頁 */
test("已登入者帶 #token= 開 /login 時，網址片段被清掉後重繪仍留在登入頁", async () => {
  setAuthenticated();
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={["/login#token=abc"]}>
        <App />
        <CurrentPath />
      </MemoryRouter>,
    );
  });

  expect(host.querySelector('[data-testid="path"]').textContent).toBe("/login");
  expect(host.querySelector('[data-testid="login"]')).not.toBeNull();

  window.history.replaceState(null, "", "/login");
  try {
    auth.value = { ...auth.value, loading: true };
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/login#token=abc"]}>
          <App />
          <CurrentPath />
        </MemoryRouter>,
      );
    });

    expect(host.querySelector('[data-testid="path"]').textContent).toBe("/login");
    expect(host.querySelector('[data-testid="login"]')).not.toBeNull();
  } finally {
    window.history.replaceState(null, "", "/");
  }
});

test("已登入者帶 #token= 開 /login 時，網址片段被清掉後服務檢查旗標也不換成服務檢查頁", async () => {
  setAuthenticated();
  await act(async () => {
    root.render(
      <MemoryRouter initialEntries={["/login#token=abc"]}>
        <App />
        <CurrentPath />
      </MemoryRouter>,
    );
  });

  expect(host.querySelector('[data-testid="login"]')).not.toBeNull();

  window.history.replaceState(null, "", "/login");
  try {
    auth.value = { ...auth.value, loginPreflightPending: true };
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={["/login#token=abc"]}>
          <App />
          <CurrentPath />
        </MemoryRouter>,
      );
    });

    expect(host.querySelector('[data-testid="path"]').textContent).toBe("/login");
    expect(host.querySelector('[data-testid="login"]')).not.toBeNull();
    expect(host.querySelector('[data-testid="login-preflight"]')).toBeNull();
  } finally {
    window.history.replaceState(null, "", "/");
  }
});

/* state 可能被改過：外部網址、協議相對網址與 /login 本身都不接受，一律回首頁 */
test.each(["https://evil.example/x", "//evil.example/x", "/login", "/login?token=abc"])(
  "登入後不接受非站內路徑 %s",
  async (from) => {
    setAuthenticated();
    await act(async () => {
      root.render(
        <MemoryRouter initialEntries={[{ pathname: "/login", state: { from } }]}>
          <App />
          <FullPath />
        </MemoryRouter>,
      );
    });

    expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/dashboard");
  },
);

/* 以下三個都從已登入停在 /class-management/42 開始，經登出或過期再登入，
   驗證換帳號時不沿用前一個人的頁面、同一人過期後仍回到原頁。 */

test("主動登出後換另一個帳號登入落在首頁，不回到登出前的頁面", async () => {
  setAuthenticated(1);
  await act(async () => {
    root.render(renderApp());
  });
  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/class-management/42");

  setAnonymous({ signedOut: true });
  await act(async () => {
    root.render(renderApp());
  });
  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/login");
  expect(JSON.parse(host.querySelector('[data-testid="state"]').textContent)).toBeNull();

  setAuthenticated(2);
  await act(async () => {
    root.render(renderApp());
  });
  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/dashboard");
});

test("登入過期後同一個帳號登入回到過期前的頁面", async () => {
  setAuthenticated(1);
  await act(async () => {
    root.render(renderApp());
  });
  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/class-management/42");

  setAnonymous({ expiredUserId: 1 });
  await act(async () => {
    root.render(renderApp());
  });
  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/login");
  expect(JSON.parse(host.querySelector('[data-testid="state"]').textContent)).toEqual({
    from: "/class-management/42",
    userId: 1,
  });

  setAuthenticated(1);
  await act(async () => {
    root.render(renderApp());
  });
  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/class-management/42");
});

test("登入過期後換另一個帳號登入落在首頁，不回到過期前使用者的頁面", async () => {
  setAuthenticated(1);
  await act(async () => {
    root.render(renderApp());
  });
  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/class-management/42");

  setAnonymous({ expiredUserId: 1 });
  await act(async () => {
    root.render(renderApp());
  });
  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/login");
  expect(JSON.parse(host.querySelector('[data-testid="state"]').textContent)).toEqual({
    from: "/class-management/42",
    userId: 1,
  });

  setAuthenticated(2);
  await act(async () => {
    root.render(renderApp());
  });
  expect(host.querySelector('[data-testid="full-path"]').textContent).toBe("/dashboard");
});
