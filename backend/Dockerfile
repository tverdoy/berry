# Многоэтапный Rust-образ berry: минимальные production-targets `api`, `egress-proxy` и `worker`
# без Python/Go-рантаймов и без `berry-fake-servers`, плюс отдельный target `dev-tools`
# для локальных заглушек и 100% статический musl-бинарник `berry-sandbox-agent`.

# Этап 1: сборка 100% статического musl-бинарника `berry-sandbox-agent` для любых песочниц (Alpine/Debian/distroless).
FROM rust:1-alpine AS sandbox-agent-builder
RUN apk add --no-cache musl-dev
WORKDIR /src

COPY Cargo.toml Cargo.lock ./
COPY crates ./crates
COPY sql_migrations ./sql_migrations

RUN ARCH="$(uname -m)" \
    && case "$ARCH" in \
         x86_64)  MUSL_TARGET=x86_64-unknown-linux-musl;  TARGET_ARCH=amd64 ;; \
         aarch64) MUSL_TARGET=aarch64-unknown-linux-musl; TARGET_ARCH=arm64 ;; \
         *)       MUSL_TARGET="${ARCH}-unknown-linux-musl"; TARGET_ARCH="$ARCH" ;; \
       esac \
    && RUSTFLAGS="-C target-feature=+crt-static" cargo build --release --locked --target "$MUSL_TARGET" --bin berry-sandbox-agent \
    && mkdir -p /out/sandbox-agent \
    && cp "target/${MUSL_TARGET}/release/berry-sandbox-agent" "/out/sandbox-agent/berry-sandbox-agent-linux-${TARGET_ARCH}" \
    && chmod 0555 "/out/sandbox-agent/berry-sandbox-agent-linux-${TARGET_ARCH}"

# Этап 2: сборка production-бинарника `berry` БЕЗ `berry-fake-servers` (`--no-default-features`).
FROM rust:1-slim-bookworm AS builder
RUN apt-get update \
    && apt-get install -y --no-install-recommends pkg-config libssl-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src

COPY Cargo.toml Cargo.lock ./
COPY crates ./crates
COPY sql_migrations ./sql_migrations

RUN cargo build --release --locked -p berry-bin --no-default-features --bin berry \
    && mkdir -p /out \
    && cp target/release/berry /out/berry \
    && chmod 0555 /out/berry

# Этап 2b (только dev/E2E): сборка `berry` со встроенными мок-серверами (`fake-servers` включён).
FROM builder AS dev-tools-builder
RUN cargo build --release --locked -p berry-bin --bin berry \
    && mkdir -p /out-dev \
    && cp target/release/berry /out-dev/berry \
    && chmod 0555 /out-dev/berry

# Базовый минимальный runtime-образ (без компилятора, Python, docker-cli, git и тестовых заглушек).
FROM debian:bookworm-slim AS runtime-base
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 berry
WORKDIR /app
COPY --from=builder /out/berry /usr/local/bin/berry

# Target `api`: минимальный образ HTTP/SSE-сервера (также запускает `berry migrate`).
FROM runtime-base AS api
USER berry
EXPOSE 8000
CMD ["berry", "api"]

# Target `egress-proxy`: изолированный HTTP/CONNECT-прокси песочниц без БД и секретов.
FROM runtime-base AS egress-proxy
USER berry
EXPOSE 3128
CMD ["berry", "egress-proxy"]

# Target `worker`: воркер с tini (сбор зомби и SIGTERM), git, docker-cli и статическим musl `berry-sandbox-agent`.
FROM runtime-base AS worker
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=docker:27-cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=sandbox-agent-builder /out/sandbox-agent /opt/berry/sandbox-agent
RUN chown -R berry:berry /app /opt/berry/sandbox-agent
ENV BERRY_SANDBOX_AGENT_BIN_DIR=/opt/berry/sandbox-agent
USER berry
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["berry", "worker"]

# Target `dev-tools`: образ с `fake-provider`, `fake-git-host`, `fake-mcp` (ТОЛЬКО для локальной разработки и E2E).
FROM debian:bookworm-slim AS dev-tools
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 berry
WORKDIR /app
COPY --from=dev-tools-builder /out-dev/berry /usr/local/bin/berry
USER berry
CMD ["berry", "fake-provider"]
