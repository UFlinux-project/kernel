#!/bin/sh
set -eu

name=$1
version=$2
revision=$3
architecture=$4
profile_guest=${5:-}
apk add --no-progress openssl kmod mkinitfs e2fsprogs iproute2 findutils
keydir=$(mktemp -d)
trap 'rm -rf "$keydir"' EXIT
key="$keydir/uflinux-build-$name.ec.pem"
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:secp384r1 -out "$key"
openssl pkey -in "$key" -pubout -out "$key.pub"
cp "$key.pub" /etc/apk/keys/
package="linux-uflinux-$name"
modules_package="$package-modules"
driver_package="$package-nvidia-open"
release="$version-r$revision"
abi=$(find /out/stage/lib/modules -mindepth 1 -maxdepth 1 -type d -printf '%f\n')
if [ "$name" = nvdriver ]; then
    rm -f /out/linux-uflinux-nvdriver-driver-*.apk /out/uflinux-nvdriver-*.apk
    # The profiling workload exercises CPU, storage and networking. Defer
    # userspace packaging so a training run cannot omit the release driver.
    if [ -z "$profile_guest" ]; then
        python3 "$(dirname "$0")/nvdriver.py" package /out "$abi" "$revision" "$release" "$key"
    fi
fi
# The module tree is its own package, so a guest only pays for the drivers it needs.
mkdir -p /out/modules-root/lib
mv /out/stage/lib/modules /out/modules-root/lib/modules
# Out-of-tree drivers are versioned with the driver, not the kernel, and only NVIDIA users need
# them, so they ship as a third package. They stay under the same module tree, where depmod runs.
drivers=/out/modules-root/lib/modules/"$abi"/kernel/drivers/video
mkdir -p /out/driver-root/lib/modules/"$abi"/kernel/drivers/video
if [ "$name" = nvdriver ]; then
    for module in "$drivers"/nvidia_rs*.ko.zst; do
        [ ! -f "$module" ] || mv "$module" /out/driver-root/lib/modules/"$abi"/kernel/drivers/video/
    done
    nvidia=
elif [ -d "$drivers" ] && find "$drivers" -maxdepth 1 -name 'nvidia*.ko*' | grep -q .; then
    mv "$drivers"/nvidia* /out/driver-root/lib/modules/"$abi"/kernel/drivers/video/
    nvidia=1
else
    nvidia=
fi
# gpu-unlock is carved out of the driver's own firmware and is pointless without the driver, so it
# shares the driver package: the module, the firmware it requests, the mkinitfs feature that ships
# that firmware, and the licenses for both parts. The build installs all of it or none of it.
if [ -n "$nvidia" ] && find "$drivers" -maxdepth 1 -name 'gpu_unlock.ko*' | grep -q .; then
    mv "$drivers"/gpu_unlock* /out/driver-root/lib/modules/"$abi"/kernel/drivers/video/
    mkdir -p /out/driver-root/lib/firmware /out/driver-root/etc/mkinitfs/features.d \
        /out/driver-root/usr/share/licenses
    mv /out/stage/lib/firmware/gpu-unlock /out/driver-root/lib/firmware/
    mv /out/stage/etc/mkinitfs/features.d/gpu-unlock.modules \
        /out/stage/etc/mkinitfs/features.d/gpu-unlock.files \
        /out/driver-root/etc/mkinitfs/features.d/
    mv /out/stage/usr/share/licenses/gpu-unlock /out/stage/usr/share/licenses/gpu-unlock-firmware \
        /out/driver-root/usr/share/licenses/
    unlock=1
else
    unlock=
fi
# Resolve build-user ownership before the package is signed.
for tree in /out/stage /out/modules-root /out/driver-root; do
    [ ! -d "$tree" ] || chown -Rh root:root "$tree"
done
/out/apk-zstd mkpkg --xattrs=no --files /out/stage --compression zstd:9 --sign-key "$key" \
    --info "name:$package" --info "version:$release" --info "arch:$architecture" \
    --info "description:UFlinux kernel for $name" --info "license:GPL-2.0-only" \
    --info "url:https://github.com/UFlinux-project/kernel" \
    --info "depends:mkinitfs kmod $modules_package=$release" \
    --output "/out/$package-$release.apk"
/out/apk-zstd mkpkg --xattrs=no --files /out/modules-root --compression zstd:9 --sign-key "$key" \
    --info "name:$modules_package" --info "version:$release" --info "arch:$architecture" \
    --info "description:Loadable kernel modules for the UFlinux $name kernel" \
    --info "license:GPL-2.0-only" \
    --info "url:https://github.com/UFlinux-project/kernel" --info "depends:kmod" \
    --output "/out/$modules_package-$release.apk"
if [ -n "$nvidia" ]; then
    driver_version=$(python3 -c 'import json,sys; print(json.load(open("/out/build.json"))["nvidia"]["version"])')
    test -n "$driver_version"
    description="NVIDIA open GPU kernel modules for the UFlinux $name kernel"
    [ -z "$unlock" ] || description="$description plus the gpu-unlock module and its firmware"
    /out/apk-zstd mkpkg --xattrs=no --files /out/driver-root --compression zstd:9 --sign-key "$key" \
        --info "name:$driver_package" --info "version:$driver_version-r$revision" --info "arch:$architecture" \
        --info "description:$description" \
        --info "license:MIT AND GPL-2.0-only" \
        --info "url:https://github.com/NVIDIA/open-gpu-kernel-modules" \
        --info "depends:kmod $modules_package=$release" \
        --output "/out/$driver_package-$driver_version-r$revision.apk"
fi
mv /out/modules-root/lib/modules /out/stage/lib/modules
# Packaging consumes the driver files, but later phases re-use this tree: the BOLT job re-tars
# stage into the rewritten artifact after running this same phase to collect its profiles, and
# the build job then packages the driver APK out of that artifact. Put the files back so a
# second packaging run sees the same tree as the first.
if [ -n "$nvidia" ]; then
    staged_drivers=/out/stage/lib/modules/"$abi"/kernel/drivers/video
    mv /out/driver-root/lib/modules/"$abi"/kernel/drivers/video/nvidia* "$staged_drivers"/
    if [ -n "$unlock" ]; then
        mv /out/driver-root/lib/modules/"$abi"/kernel/drivers/video/gpu_unlock* "$staged_drivers"/
        mv /out/driver-root/lib/firmware/gpu-unlock /out/stage/lib/firmware/
        mv /out/driver-root/etc/mkinitfs/features.d/gpu-unlock.modules \
            /out/driver-root/etc/mkinitfs/features.d/gpu-unlock.files \
            /out/stage/etc/mkinitfs/features.d/
        mv /out/driver-root/usr/share/licenses/gpu-unlock \
            /out/driver-root/usr/share/licenses/gpu-unlock-firmware \
            /out/stage/usr/share/licenses/
    fi
fi
if [ "$name" = nvdriver ]; then
    for module in /out/driver-root/lib/modules/"$abi"/kernel/drivers/video/nvidia_rs*.ko.zst; do
        [ ! -f "$module" ] || mv "$module" "/out/stage/lib/modules/$abi/kernel/drivers/video/"
    done
fi
rm -rf /out/modules-root /out/driver-root
cp "$key.pub" /out/

# shellcheck source=scripts/guest-root.sh
. "$(dirname "$0")/guest-root.sh"
install_guest_root "$architecture"
# Run test-root tools in their own root, including apk's kernel triggers.
expected=2
[ -n "$nvidia" ] && expected=3
i=0
apks=
for apk in /out/*.apk; do
    case "${apk##*/}" in
        linux-uflinux-nvdriver-driver-*|uflinux-nvdriver-*) continue ;;
    esac
    i=$((i + 1))
    cp "$apk" "/guest/$(basename "$apk")"
    apks="$apks /$(basename "$apk")"
done
test "$i" = "$expected"
cp /out/apk-zstd /guest/tmp/apk-zstd
chroot /guest /tmp/apk-zstd add $apks
rm /guest/*.apk /guest/tmp/apk-zstd
for path in "boot/vmlinuz-uflinux-$name" "boot/initramfs-uflinux-$name"; do
    test -s "/guest/$path"
done
map="boot/System.map-uflinux-$name"
test -s "/guest/$map"
cmp "/out/stage/$map" "/guest/$map"
abi=$(find /out/stage/lib/modules -mindepth 1 -maxdepth 1 -type d -printf '%f\n')
test -s "/guest/lib/modules/$abi/modules.dep"
python3 "$(dirname "$0")/verify-bcachefs.py" --root /guest \
    --resolved /out/resolved.json --metadata /out/build.json
module=$(find "/guest/lib/modules/$abi" -type f -name '*.ko*' -print -quit)
test -n "$module"
test "$(modinfo -F vermagic "$module" | cut -d ' ' -f1)" = "$abi"
# A module with no dependencies can be loaded on its own, which is what proves the kernel
# accepted its signature at runtime rather than just carrying the right modinfo fields.
# Prefer a software-only crypto or library module: those never need hardware to load.
depfile="/guest/lib/modules/$abi/modules.dep"
sigmodule=$(awk -F: '$2 == "" && $1 ~ /^kernel\/(crypto|lib)\// {print $1; exit}' "$depfile")
test -n "$sigmodule" || sigmodule=$(awk -F: '$2 == "" && $1 ~ /\.ko/ {print $1; exit}' "$depfile")
sigmodule=${sigmodule##*/}
sigmodule=${sigmodule%%.ko*}
sigmodule=$(printf '%s' "$sigmodule" | tr '-' '_')
signer=
if [ -s "/out/stage/boot/module-cert-uflinux-$name.x509" ]; then
    # The signer field is the subject commonName of the embedded certificate.
    signer=$(openssl x509 -in "/out/stage/boot/module-cert-uflinux-$name.x509" -noout -subject -nameopt multiline,utf8 \
        | sed -n 's/^[[:space:]]*commonName[[:space:]]*=[[:space:]]*//p')
    test -n "$signer"
    test "$(modinfo -F signer "$module")" = "$signer"
fi
if [ -n "$nvidia" ]; then
    # The driver modules share the kernel's module tree, so they have to match this kernel's
    # vermagic and carry the flavor's signature even though they come from another source.
    for module in $(python3 -c 'import json,sys; print(" ".join(json.load(open("/out/build.json"))["nvidia"]["modules"]))'); do
        driver="/guest/lib/modules/$abi/kernel/drivers/video/$module.ko.zst"
        test -s "$driver"
        test "$(modinfo -F vermagic "$driver" | cut -d ' ' -f1)" = "$abi"
        [ -z "$signer" ] || test "$(modinfo -F signer "$driver")" = "$signer"
    done
    # depmod has to know about them, otherwise modprobe would never find the driver.
    grep -q '^kernel/drivers/video/nvidia.ko.zst:' "/guest/lib/modules/$abi/modules.dep"
fi
if [ -n "$unlock" ]; then
    # gpu-unlock is built against this kernel too, so it has the same vermagic and signature.
    unlock_module="/guest/lib/modules/$abi/kernel/drivers/video/gpu_unlock.ko.zst"
    test -s "$unlock_module"
    test "$(modinfo -F vermagic "$unlock_module" | cut -d ' ' -f1)" = "$abi"
    [ -z "$signer" ] || test "$(modinfo -F signer "$unlock_module")" = "$signer"
    grep -q '^kernel/drivers/video/gpu_unlock.ko.zst:' "/guest/lib/modules/$abi/modules.dep"
    # The module requests its firmware under the driver release the build extracted it from, so the
    # installed layout has to carry every generated file under that exact directory.
    unlock_nv=$(python3 -c 'import json,sys; print(json.load(open("/out/build.json"))["gpu_unlock"]["nvidia"])')
    firmware="/guest/lib/firmware/gpu-unlock/$unlock_nv"
    count=$(python3 -c 'import json,sys; print(len(json.load(open("/out/build.json"))["gpu_unlock"]["firmware"]))')
    test "$count" -gt 0
    test "$(find "$firmware" -type f | wc -l)" = "$count"
    test -s "/guest/usr/share/licenses/gpu-unlock/GPL-2.0.txt"
    test -s "/guest/usr/share/licenses/gpu-unlock-firmware/NVIDIA-LICENSE"
    # The module does declare its firmware, but mkinitfs only copies firmware for modules a feature
    # pulled in, so the shipped drop-in is what gets the whole directory into an image. Building an
    # image with the feature enabled is what proves it.
    chroot /guest mkinitfs -q -C none -F "base ext4 virtio gpu-unlock" -o /tmp/gpu-unlock.cpio "$abi"
    chroot /guest cpio -t -F /tmp/gpu-unlock.cpio >/out/gpu-unlock-initramfs 2>/dev/null
    chroot /guest rm /tmp/gpu-unlock.cpio
    # mkinitfs rewrites the paths it copies through lddtree, so the entries can show up under either
    # /lib or the merged-usr /usr/lib.
    grep -qxE "(usr/)?lib/modules/$abi/kernel/drivers/video/gpu_unlock\.ko\.zst" /out/gpu-unlock-initramfs
    test "$(grep -cE "(usr/)?lib/firmware/gpu-unlock/$unlock_nv/" /out/gpu-unlock-initramfs)" = "$count"
    rm -f /out/gpu-unlock-initramfs
fi
if [ "$name" = nvdriver ] && [ -z "$profile_guest" ]; then
    python3 "$(dirname "$0")/nvdriver.py" verify /out "$abi" "$revision" /guest "$signer"
fi
cp "/guest/boot/initramfs-uflinux-$name" /out/initramfs
chmod 644 /out/initramfs
/out/apk-zstd verify /out/*.apk

case "$name" in
  x86_64|nvidia|nvdriver|aarch64|ppc64le|virt-*) ;;
  *) exit 0;;
esac
if [ -n "$profile_guest" ]; then
    apk --root /guest add --no-progress fio iperf3
    install -m 755 "$(dirname "$0")/profile-guest.sh" /guest/sbin/uflinux-profile
fi
python3 - /out/build.json "$sigmodule" <<'PY'
import json, sys
from pathlib import Path
meta = json.loads(Path(sys.argv[1]).read_text())
sigmodule = sys.argv[2] if len(sys.argv) > 2 else ''
script = '''#!/bin/sh
set -eux
grep -qs " /proc proc " /proc/mounts || mount -t proc proc /proc
grep -qs " /sys sysfs " /proc/mounts || mount -t sysfs sysfs /sys
test "$(uname -r)" = "@ABI@"
@NVSMI@
test "$(cat /proc/sys/net/ipv4/tcp_congestion_control)" = "@BBR@"
ip link set lo up
# Hold the loopback connection open: ss only lists ESTABLISHED sockets, and with
# /dev/zero on both ends the pair can be gone before it runs. The fifo keeps the
# server blocked (and the connection alive) for the length of the check.
mkfifo /dev/bbr-fifo
( sleep 15; echo ) > /dev/bbr-fifo &
holder=$!
nc -l -p 19000 < /dev/bbr-fifo >/dev/null &
server=$!
# Under TCG the client can be scheduled before nc starts listening.
tries=0
until ss -ltn | grep -q ':19000 '; do
    tries=$((tries + 1))
    test "$tries" -lt 10
    sleep 1
done
nc 127.0.0.1 19000 </dev/zero >/dev/null &
client=$!
tries=0
until ss -tin | grep -qw @BBR@; do
    tries=$((tries + 1))
    test "$tries" -lt 5
    sleep 1
done
kill "$server" "$client" "$holder" 2>/dev/null || :
rm -f /dev/bbr-fifo
@MGLRU@
@LE9UO@
modprobe virtio_net || test -d /sys/class/net/eth0
if [ "$(uname -m)" = ppc64le ]; then
    # Exercise the installed modules and dependency database in the pSeries
    # guest. These drivers can register without physical adapters attached.
    for driver in igb r8152 btusb ftdi_sio uas uvcvideo mac80211 rfkill sch_fq_codel; do
        modprobe "$driver"
        grep -q "^$driver " /proc/modules
    done
    test -c /dev/rfkill
    echo fq_codel >/proc/sys/net/core/default_qdisc
    grep -qx fq_codel /proc/sys/net/core/default_qdisc
fi
@SIGMODULE@
@TAINT@
ip link set eth0 up
ip addr add 10.0.2.15/24 dev eth0
ping -c 1 -W 3 10.0.2.2
test -b /dev/vda
test -b /dev/vdb
modprobe bcachefs
grep -q '^bcachefs ' /proc/modules
# The initramfs can mount the root read-only. Keep scratch files on devtmpfs.
mkdir /dev/bcachefs-test
mount -t bcachefs /dev/vdb /dev/bcachefs-test
yes 'UFlinux Bcachefs smoke test' | head -c 2097152 >/dev/bcachefs-test/sample
sha256sum /dev/bcachefs-test/sample >/dev/bcachefs.sha256
umount /dev/bcachefs-test
mount -t bcachefs /dev/vdb /dev/bcachefs-test
sha256sum -c /dev/bcachefs.sha256
umount /dev/bcachefs-test
@TAINT@
echo UFLINUX_BOOT_OK
poweroff -f
'''
script = script.replace("@ABI@", meta["abi"]).replace("@BBR@", meta["bbrv3"])
script = script.replace("@NVSMI@", "/usr/bin/nvidia-smi --help >/dev/null"
                        if Path("/guest/usr/bin/nvidia-smi").exists() else ":")
# Loading a signed module and then checking the taint word is the only end-to-end proof
# that the embedded key verifies the signatures the build attached.
script = script.replace("@SIGMODULE@", f'modprobe {sigmodule}\ngrep -q "^{sigmodule} " /proc/modules'
                        if meta.get("module_signing_key") and sigmodule else ':')
# Bit 13 is TAINT_UNSIGNED_MODULE. Only an actually signed kernel can be held to it.
script = script.replace("@TAINT@", 'test "$(( $(cat /proc/sys/kernel/tainted) & 8192 ))" = 0'
                        if meta.get("module_signing_key") else ':')
script = script.replace("@MGLRU@", 'test "$(( $(cat /sys/kernel/mm/lru_gen/enabled) & 1 ))" = 1' if meta["mglru"] else ':')
script = script.replace("@LE9UO@", """test -r /proc/sys/vm/workingset_protection
mount -o remount,rw /
mount -t cgroup2 none /sys/fs/cgroup
echo "+cpu +memory" >/sys/fs/cgroup/cgroup.subtree_control
@DMEM@
mkdir -p /sys/fs/cgroup/reclaim
echo 67108864 >/sys/fs/cgroup/reclaim/memory.max
timeout 30 sh -ec '
    echo "$$" >/sys/fs/cgroup/reclaim/cgroup.procs
    dd if=/dev/zero of=/reclaim-test bs=1M count=96
    dd if=/reclaim-test of=/dev/null bs=1M
    rm /reclaim-test
'
grep -qx 'oom_kill 0' /sys/fs/cgroup/reclaim/memory.events
rmdir /sys/fs/cgroup/reclaim
""" if "source" in meta["patches"]["le9uo"] else ':')
script = script.replace("@DMEM@", "echo +dmem >/sys/fs/cgroup/cgroup.subtree_control; test -r /sys/fs/cgroup/dmem.capacity"
                        if meta.get("dmem") else ":")
path = Path("/guest/sbin/uflinux-test")
path.write_text(script)
path.chmod(0o755)
PY
# Driver libraries and firmware alone can exceed the old 640 MiB image.
# Leave room for ext4 metadata and the guest's memory reclaim workload.
guest_mib=$(du -sm /guest | cut -f1)
image_mib=$((guest_mib + guest_mib / 4 + 192))
if [ "$image_mib" -lt 640 ]; then image_mib=640; fi
truncate -s "${image_mib}M" /out/boot-test.ext4
mkfs.ext4 -q -F -d /guest /out/boot-test.ext4
