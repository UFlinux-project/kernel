#!/usr/bin/env bash
set -euo pipefail

target=${1:?Specify a kernel target}
case "$target" in
  riscv64|orangepi-rv2|ppc64le)
    sudo apt-get update
    emulator=riscv64
    if [[ "$target" == ppc64le ]]; then
      emulator=ppc64le
      sudo apt-get install -y qemu-system-ppc
    fi
    if apt-cache show qemu-user-static 2>/dev/null | grep '^Package: qemu-user-static$' >/dev/null; then
      sudo apt-get install -y qemu-user-static binfmt-support
    else
      sudo apt-get install -y qemu-user-binfmt
    fi
    if [[ ! -r "/proc/sys/fs/binfmt_misc/qemu-$emulator" ]]; then
      sudo systemctl restart systemd-binfmt
    fi
    grep -Eq '^flags:.*F' "/proc/sys/fs/binfmt_misc/qemu-$emulator"
    ;;
  aarch64|virt-aarch64)
    sudo apt-get update
    sudo apt-get install -y qemu-system-arm
    ;;
  x86_64|nvidia|nvdriver|virt-x86_64)
    sudo apt-get update
    sudo apt-get install -y qemu-system-x86
    ;;
esac
