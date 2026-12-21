#!/bin/sh
# Run in the checksum-verified and patched apk-tools source tree.
set -eu
# Stamp the binary with the release it was actually built from, not the VERSION file of the
# archive, so `apk --version` cannot report a release older than the source it carries. The
# -r100 suffix marks the downstream rebuild, as Alpine's own packaging does for a patched build.
export VERSION="${2:?Specify the apk-tools version to build}-r100"
export CC=clang-23 CC_LD=lld AR=/usr/lib/llvm23/bin/llvm-ar
export RANLIB=/usr/lib/llvm23/bin/llvm-ranlib NM=/usr/lib/llvm23/bin/llvm-nm
export CFLAGS="${CFLAGS:-} -O3 -flto=full"
export LDFLAGS="${LDFLAGS:-} -O3 -flto=full -fuse-ld=lld"
configure() {
    meson setup --auto-features=disabled --buildtype=release --prefix=/usr --bindir=/sbin \
        -Dhelp=enabled -Dlua_version=5.5 -Darch="$(apk --print-arch)" -Dzstd=enabled -Doptimization=3 \
        -Db_lto=true -Db_lto_mode=default "$@"
}
if [ "${1:-}" != static ]; then
    configure shared -Dtests=enabled
    ninja -C shared -j4
    meson test -C shared --print-errorlogs
fi
# Alpine's ppc64le libssl.a calls the ELFv2 FPR restore stub that GNU ld
# synthesizes. LLD needs an explicit definition for the static link.
if [ "$(apk --print-arch)" = ppc64le ]; then
    "$CC" -c -x assembler -o restore-fpr.o - <<'ASM'
    .abiversion 2
    .text
    .globl _restfpr_31
    .hidden _restfpr_31
    .type _restfpr_31,@function
_restfpr_31:
    ld 0,16(1)
    lfd 31,-8(1)
    mtlr 0
    blr
    .size _restfpr_31,.-_restfpr_31
    .section .note.GNU-stack,"",@progbits
ASM
    LDFLAGS="$LDFLAGS -Wl,$PWD/restore-fpr.o"
fi
LDFLAGS="$LDFLAGS -static"
configure standalone -Ddefault_library=static -Dprefer_static=true
ninja -C standalone -j4 src/apk
strip standalone/src/apk
if readelf -d standalone/src/apk | grep -q NEEDED; then
    echo "apk.static has dynamic dependencies" >&2
    exit 1
fi
standalone/src/apk --version
