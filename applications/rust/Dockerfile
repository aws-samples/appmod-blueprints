# Dockerfile for creating a statically-linked Rust application using docker's
# multi-stage build feature. This also leverages the docker build cache to avoid
# re-downloading dependencies if they have not changed. 
# Rust 1.85 or newer is required: the patched versions of the crates this
# image depends on (time >= 0.3.47, rustls >= 0.23.46, ring >= 0.17.12 and the
# aws-sdk-* line) pull transitive crates declaring `edition = "2024"`, which
# Cargo only accepts from 1.85 onwards. On rust:1.79 the build fails at
# resolution with "feature `edition2024` is required".
FROM rust:1.99-slim AS build
WORKDIR /usr/app

ENV RUSTFLAGS='-C linker=x86_64-linux-gnu-gcc'
# aws-lc-sys (rustls 0.23 -> aws-lc-rs) must be compiled against musl, not glibc
# headers: with clang it links glibc's __isoc23_* symbols and the build fails.
ENV CC_x86_64_unknown_linux_musl=musl-gcc
ENV AR_x86_64_unknown_linux_musl=llvm-ar
ENV CARGO_TARGET_X86_64_UNKNOWN_LINUX_MUSL_RUSTFLAGS="-Clink-self-contained=yes -Clinker=rust-lld"

RUN apt-get update && apt-get install -y --no-install-recommends \
    musl-tools musl-dev build-essential gcc-x86-64-linux-gnu clang llvm ca-certificates && \
    rm -rf /var/lib/apt/lists/* && \
    rustup target add x86_64-unknown-linux-musl

# Copy manifests and build dependencies first
COPY Cargo.toml Cargo.lock ./
RUN mkdir -p src/api && echo "fn main() {}" > src/api/main.rs && \
    cargo build --locked --release --bin api --target x86_64-unknown-linux-musl

# Copy actual source and build
COPY src/api/ ./src/api/
COPY static/ ./static/
# The copied main.rs can be older than the stub built above, and cargo then keeps
# the stub binary: touch it so the real application is always compiled.
RUN touch src/api/main.rs && \
    cargo build --locked --release --bin api --target x86_64-unknown-linux-musl && \
    cp target/x86_64-unknown-linux-musl/release/api ./api

# Copy the statically-linked binary into a scratch container.
FROM scratch

COPY --from=build /usr/app/api .
COPY --from=build /usr/app/src/api/res/products.csv .
COPY --from=build /usr/app/src/api/res/variants.csv .
# rocket::fs::relative!("static") in src/api/setup.rs bakes in the absolute
# CARGO_MANIFEST_DIR path from the build stage (/usr/app), so product images
# need to live at that same absolute path at runtime.
COPY --from=build /usr/app/static /usr/app/static

# import the CA certs from our builder in production
COPY --from=build /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/

USER 1000

ENV ROCKET_ADDRESS=0.0.0.0
ENV ROCKET_PORT=8080

CMD ["./api"]