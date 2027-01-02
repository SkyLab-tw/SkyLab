# 建置階段：裝 Rust toolchain 並把 skylab_native 編成 wheel 裝進 venv。
# runtime 階段只複製建置好的 /app，不保留 Rust toolchain、cargo 快取或 maturin。
FROM python:3.15-slim AS builder

ENV PYTHONUNBUFFERED=1

# slim 沒有 curl，但 compose 的 backend healthcheck 要靠它打 health-check。
# 其餘相依套件在 lock 裡都有 manylinux wheel，不需要編譯工具鏈；唯一例外是 dkimpy 只有
# 原始碼，但它是純 Python，裝的時候不用編譯。編 Rust 擴充套件才需要 build-essential
# （linker）與 pkg-config，這些只留在建置階段。
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl build-essential pkg-config \
    && rm -rf /var/lib/apt/lists/*

# Install uv
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#installing-uv
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

# Compile bytecode
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#compiling-bytecode
ENV UV_COMPILE_BYTECODE=1

# uv Cache
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#caching
ENV UV_LINK_MODE=copy
ENV UV_CACHE_DIR=/cache/uv

# Rust toolchain（pin 版本）與 maturin（pin 版本，版本要與
# backend/native/skylab_native/pyproject.toml 的 build-system requires 一致）。
# maturin 1.17.3 需要 Rust >= 1.89。
ENV CARGO_HOME=/root/.cargo
ENV PATH="/root/.cargo/bin:$PATH"
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs \
    | sh -s -- -y --default-toolchain 1.89.0 --profile minimal \
    && cargo --version \
    && rustc --version
RUN python -m pip install --no-cache-dir "maturin==1.17.3"

WORKDIR /app/

# Place executables in the environment at the front of the path
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#using-the-environment
ENV PATH="/app/.venv/bin:$PATH"

# Install dependencies
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#intermediate-layers
RUN --mount=type=cache,target=/cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-install-workspace --package app

COPY ./backend/scripts /app/backend/scripts

COPY ./backend/pyproject.toml ./backend/alembic.ini /app/backend/
COPY ./backend/config /app/backend/config

COPY ./backend/app /app/backend/app

# Gateway 安裝腳本：/gateway/install-script 下載與一鍵安裝都從 /app/gateway 讀
COPY ./gateway /app/gateway

# Sync the project
# Ref: https://docs.astral.sh/uv/guides/integration/docker/#intermediate-layers
RUN --mount=type=cache,target=/cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --package app

# skylab_native：先 build wheel 再裝進 venv，runtime 階段不需要 Rust 原始碼。
COPY ./backend/native /app/backend/native
RUN --mount=type=cache,target=/root/.cargo,sharing=locked \
    --mount=type=cache,target=/app/backend/native/skylab_native/target,sharing=locked \
    maturin build --locked --release \
        --manifest-path /app/backend/native/skylab_native/Cargo.toml \
        --interpreter /app/.venv/bin/python \
        --out /app/native-wheels \
    && uv pip install --python /app/.venv/bin/python /app/native-wheels/*.whl \
    && python -c "import skylab_native; assert skylab_native.__version__() == '0.1.0'" \
    && rm -rf /app/native-wheels

# prestart.sh 由 compose 以 `bash scripts/prestart.sh` 啟動，但保留執行位以免
# 直接執行時失敗；logs/ 是 LOG_DIR 的預設相對路徑，要先建好給 app 寫。
# 兩個 data/ 是 compose 掛上傳檔 volume 的位置：新的具名 volume 會沿用映像裡
# 掛載點的擁有者，所以一定要在這裡以 app 身分建好；沒有的話掛載點是 root 的，
# 上傳全部寫不進去。目錄要留空，程式會自己建子目錄。
# （建置階段以 root 執行，權限改在 runtime 階段的 COPY --chown 帶入。）
RUN chmod +x /app/backend/scripts/*.sh \
    && mkdir -p /app/backend/logs /app/data /app/backend/data

# Runtime 階段：只帶建置好的 /app，不含 Rust toolchain。
FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# 以非 root 執行：容器被打穿時不會直接落地成 root。
RUN groupadd -r -g 1000 app \
    && useradd -r -u 1000 -g app -m -d /home/app -s /usr/sbin/nologin app

USER app

WORKDIR /app/

ENV PATH="/app/.venv/bin:$PATH"

COPY --from=builder --chown=app:app /app /app

# 掛載點目錄以 app 身分建好：新的具名 volume 沿用映像裡掛載點的擁有者，
# 沒以執行使用者建好就是 root 的、寫不進去（COPY --chown 已帶入擁有者，
# 這裡再以 app 身分 mkdir -p，讓最終階段的掛載點確實由執行使用者建立）。
RUN mkdir -p /app/backend/logs /app/data /app/backend/data

WORKDIR /app/backend/

# 單一 worker：教室 VNC session、presence、VNC ticket cookie 都是行程內狀態，
# 多 worker 會讓老師接管／直播觀看只在其中一個行程生效。排程器雖已有
# leader 鎖，但在這些狀態不到 Redis 之前不要開多 worker；要橫向擴充請用
# 多個容器並把上述狀態外部化。
CMD ["fastapi", "run", "--workers", "1", "app/main.py"]
