#!/usr/bin/env bash
# Runs inside the x86_64 build container. Rust and libclang are needed by
# the vendored Bcachefs module even with GCC compiling the kernel.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
    build-essential gcc-powerpc64le-linux-gnu bc bison flex python3 curl ca-certificates \
    libssl-dev openssl libelf-dev zlib1g-dev zstd xz-utils git kmod cpio rsync patch file \
    clang libclang-dev llvm rustc cargo rust-src pkg-config jq

if [[ -z ${1:-} ]]; then set --; fi
python3 /builder/scripts/build.py ppc64le /out/resolved.json /out "$@"
chmod -R a+rX /out
