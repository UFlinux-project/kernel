#!/usr/bin/env bash
set -euo pipefail

target=${1:?Specify a target}
output=${2:?Specify the output directory}
test -f "$output/boot-test.ext4" || exit 0
test -s "$output/boot-test-bcachefs.raw"

kernel="$output/stage/boot/vmlinuz-uflinux-$target"

# shellcheck source=scripts/kernel-image.sh
. "$(dirname "$0")/kernel-image.sh"

graphics=()
case "$target" in
    aarch64|virt-aarch64)
        emulator=qemu-system-aarch64
        machine=virt
        cpu=cortex-a57
        serial=ttyAMA0
        decompress_kernel "$kernel" >"$output/boot-test.Image"
        kernel="$output/boot-test.Image"
        ;;
    ppc64le)
        emulator=qemu-system-ppc64
        machine=pseries
        cpu=POWER9
        serial=hvc0
        graphics=(-vga none)
        ;;
    *)
        emulator=qemu-system-x86_64
        machine=q35
        cpu=qemu64
        serial=ttyS0
        ;;
esac

accelerator=tcg
if [[ "$target" != ppc64le && -r /dev/kvm && -w /dev/kvm ]]; then
    accelerator=kvm
    cpu=host
fi

boot_timeout=240
[[ "$target" != ppc64le ]] || boot_timeout=600
timeout "$boot_timeout" "$emulator" -machine "$machine,accel=$accelerator" -cpu "$cpu" -m 1024 \
    -nographic "${graphics[@]}" -no-reboot -monitor none -kernel "$kernel" -initrd "$output/initramfs" \
    -drive "if=virtio,format=raw,snapshot=on,file=$output/boot-test.ext4" \
    -drive "if=virtio,format=raw,snapshot=on,file=$output/boot-test-bcachefs.raw" \
    -nic user,model=virtio-net-pci \
    -append "console=$serial root=/dev/vda rootfstype=ext4 rw init=/sbin/uflinux-test panic=1" \
    2>&1 | tee "$output/boot-test.log"
grep -q '^UFLINUX_BOOT_OK' "$output/boot-test.log"
