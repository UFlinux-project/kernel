# UFlinux kernel builder

GitHub Actions builds installable Alpine APKs for eight generic or virtual-machine targets and three board targets. A nightly run resolves upstream sources and skips a release whose inputs have already been published. A manual run can build the whole matrix or export a profiling kernel for a single eligible flavor.

| Target | Alpine architecture | Kernel source |
|---|---|---|
| `x86_64`, `aarch64`, `ppc64le`, `riscv64` | Matching Alpine architecture | Latest stable kernel.org release, with Alpine's stable generic configs |
| `nvidia` | `x86_64` | Same as `x86_64`, plus the latest NVIDIA open GPU kernel modules as a third package |
| `nvdriver` | `x86_64` | Same as `x86_64`, plus the latest stable NVDRIVER and its matching NVIDIA desktop libraries and firmware |
| `virt-x86_64`, `virt-aarch64` | `x86_64`, `aarch64` | Same kernel.org source, with Alpine's stable VirtIO guest configs |
| `orangepi-rv2` | `riscv64` | Newest release of the series its patch set tracks, 7.4 today, release candidate included, with the RV2 patch set and `rv2_defconfig` |
| `dragon-q6a` | `aarch64` | The kernel referenced by Radxa's latest stable Q6A `linux-qcom` release |
| `rpi` | `aarch64` | The kernel referenced by the latest stable Pi firmware release, with one 4 KiB `kernel8.img` for Pi 3, 4, and 5 |

The x86_64 targets run on x86_64 workers. ARM64 targets use ARM64 workers. PPC64LE and RISC-V cross-compile on x86_64 and use QEMU user emulation for Alpine APK packaging and install validation. RISC-V uses Clang. The PPC64LE builder uses Ubuntu 26.04's `powerpc64le-linux-gnu-gcc` in a separate compile container. It ships a little-endian ELF and boots under QEMU pSeries without PGO or BOLT.

### POWER drivers and serial consoles

The ppc64le build merges [a hardware configuration fragment](configs/ppc64le-drivers.config) into Alpine's POWER base before running `olddefconfig`. It includes portable PCIe, USB and peripheral drivers from the x86_64 and aarch64 configurations. The fragment covers Ethernet, Wi-Fi, Bluetooth, SAS and RAID, USB serial and storage, cameras, audio, input devices and hardware monitoring. Install the firmware packages for your devices.

The kernel uses **4 KiB pages** for discrete Intel Xe cards and GCC for AMD Display Core. The page size affects the entire kernel. Keep a working boot entry and matching modules when upgrading from a 64 KiB kernel. The POWER configuration retains the OPAL and pSeries consoles and excludes i915, x86 laptop drivers and ARM board support.

AMD KFD remains enabled. The ppc64le kernel disables shared virtual memory (`HSA_AMD_SVM`) because registering GPU device memory triggered a hash MMU warning on the POWER8 S814 with a Navi 10 Radeon.

When updating the baseline, compare the two `lts.*.config` files at the `aports` revision in `work/resolved.json` with the final POWER `kernel.config`. Check the dependencies of missing devices before adding them to the fragment. The builder reports options dropped by Kconfig and fails if a required feature or staged module disappears. The pSeries boot test loads representative drivers and checks both `/dev/rfkill` and `fq_codel`.

On UFlinux, **Start UFlinux** runs the graphical greeter on VT1 and keeps the selected HVC available for serial login. **UFlinux serial console** is the text-only recovery entry.

## Build locally

Install Python 3, Bash, curl, jq, and Docker. Install the corresponding QEMU system emulator to run the boot tests, and register RISC-V or PPC64LE binfmt emulation on x86_64 to package foreign-architecture APKs. Podman is also supported via `CONTAINER_RUNTIME=podman`.

```sh
python3 scripts/resolve.py --target virt-x86_64
scripts/container.sh virt-x86_64 work/resolved.json work/virt-x86_64
scripts/boot-test.sh virt-x86_64 work/virt-x86_64
```

Use a fresh output directory when repeating a build. Run `python3 scripts/resolve.py` to resolve the entire matrix. For source and patch validation without compilation, run `python3 scripts/build.py virt-x86_64 work/resolved.json work/patch-check --prepare-only`. A GitHub token in `GH_TOKEN` can raise the source resolver's API rate limit. A local build that ships signed modules exports `UFLINUX_MODULE_SIGNING_KEY` (base64-encoded combined key-and-certificate PEM) or `UFLINUX_MODULE_SIGNING_KEY_FILE`; without one, a flavor that requests signing warns and builds unsigned.

The prepare-only command stages Bcachefs with Cargo and requires jq and a zstd-capable tar.

Place target patches under `patches/<target>/` using numbered `.patch` filenames. Required local and vendor patches apply in order before BBRv3, BORE, and le9uo. BBRv3 is required and is built in as the default TCP congestion control. MGLRU is enabled at boot where the final Kconfig supports it. BORE and le9uo are used when the kernel series has a patch that applies cleanly. A candidate that only fails because the kernel moved past the revision the patch was written against is merged into the newer source instead of being matched by context, keeping both sides where a stable update and the patch add a line in the same place; those patches are recorded as `merged`. Inspect `build-<target>.json` in the release for patch hashes, feature status, and omitted optimizations.

The generic kernels keep Alpine's CPU baselines. Clang builds use distributed ThinLTO where supported. The builder tries `-O3` when the kernel compiles with it. On generic `aarch64`, GUD uses Kbuild’s optimization level because its module link failed Clang’s fortified-read check at `-O3`. The BOLT integration uses the exact linked binary and runs before the boot image is generated.

### UFlinux profiles

Scheduled releases generate PGO profiles and apply BOLT wherever the release workflow has a compatible rewriter. Scheduled runs skip inputs that already have a published release. To run the same pipeline manually, dispatch the workflow on the default branch with `profile_target=none` and `generate_release_profiles=true`. A manual run that skips profile generation publishes anyway when `force_publish=true`: it ships the default-optimization kernels built without PGO or BOLT, under the same tag as an otherwise identical profile-less build. Force publish needs a full release build, so it cannot be combined with `profile_target`. The workflow independently profiles `x86_64`, `nvidia`, `nvdriver`, `virt-x86_64`, `aarch64`, and `virt-aarch64` using mixed block I/O and loopback TCP in QEMU. Clang instrumentation covers selected built-in block, memory, filesystem, and networking code. The optimized kernel consumes the resulting instrumentation profile without including the counter exporter.

To collect a profile locally for a generic or virtual target, use matching Alpine build dependencies in both builds:

```sh
target=virt-x86_64
output=work/collection
python3 scripts/resolve.py --target "$target"
UFLINUX_PROFILE_GUEST=1 scripts/container.sh "$target" work/resolved.json "$output" --profile-build
scripts/collect-release-profiles.sh work/resolved.json "$output/profiles" "$target" pgo "$output"
UFLINUX_KERNEL_PHASE=merge-pgo scripts/container.sh "$target" work/resolved.json "$output"
mkdir -p "work/$target/profiles"
cp "$output/profiles/"* "work/$target/profiles/"
scripts/container.sh "$target" work/resolved.json "work/$target"
```

The profile pair is `kernel.profdata` and `pgo.json`. Use the pair together. Its metadata binds it to the target, source, patches, configuration, compiler and optimization flags. Single-target workflow dispatches using `profile_target` produce an instrumented APK and `vmlinux` as workflow artifacts without publishing a release.

For BOLT, use the exact linked ELF from the PGO-optimized build. CI separates the collection compile, PGO training, release compile, BOLT rewrite, and APK packaging and boot tests. The x86 jobs share a single patched rewriter. The rewrite job verifies the input ELF and rewriter, preserves x86 KASLR relocations, and regenerates the boot image before packaging. The release manifests report PGO and BOLT separately.

To build the x86 rewriter locally, resolve with `--generate-profiles`, install the x86_64 LLVM versions listed in `work/resolved.json`, and run `scripts/build-kernel-bolt.sh <tools> work/resolved.json`. Bundle that binary using `UFLINUX_BOLT_BINARY` with `scripts/prepare-bolt.sh <target> <output> --bundle`. For a local training run, place the PGO profile pair in a fresh output directory under `profiles/`, then run `container.sh` with `--bolt-baseline` and `UFLINUX_PROFILE_GUEST=1`. Run `collect-release-profiles.sh <resolved> <output>/profiles <target> bolt <output> <output>/bolt/llvm-bolt`, then run `container.sh` with `--apply-collected-bolt` against that same output. Boot-test the rewritten package with `scripts/boot-test.sh`.

Profiled ARM64 releases use PGO. Set `KERNEL_AARCH64_BOLT_RUNNER` to an Ubuntu 26.04 ARM64 runner with a compatible `llvm-bolt` on PATH to add BOLT. Its rewriter must support pre-aggregated traces and in-place kernel optimization. [LLVM AArch64 kernel BOLT proposal](https://github.com/llvm/llvm-project/pull/118022)

## Memory footprint policy

All flavors default to `madvise` for anonymous transparent huge pages from early boot,
including live sessions. The build checks `CONFIG_TRANSPARENT_HUGEPAGE_MADVISE=y`
after Kconfig normalization. To override this default, pass `transparent_hugepage=always`
or `transparent_hugepage=never` on the kernel command line.

The measured baseline for `virt-x86_64` was about 25.7 MiB resident at `Freeing unused kernel image`. The policy below is per-flavor data in `targets.json`, applied by `scripts/build.py` and re-checked after Kconfig normalization, so a flavor can opt back in without a code change.

- `KALLSYMS_ALL` and `LATENCYTOP` are off. `LATENCYTOP` selects both `KALLSYMS_ALL` and `SCHEDSTATS`, so all three are cleared in one pass. `KALLSYMS_ALL` alone is 1.4 MiB of `.rodata` on the guest flavor. `KALLSYMS` stays on, so `perf`, `ftrace`, and lockdep still resolve symbols.
- `LOG_BUF_SHIFT` is 16 and `DYNAMIC_DEBUG` is off, which removes 288 KiB of static log buffers and 100 KiB of `_ddebug` tables.
- `NR_CPUS` is set per flavor and controls per-CPU allocations. All flavors use tickless idle (`CONFIG_NO_HZ_IDLE=y`). The scheduler tick runs at 1000 Hz on active CPUs, with a 300 Hz rate on the SpacemiT K1 kernel (`orangepi-rv2`).
- All flavors default to full preemption (`CONFIG_PREEMPT=y`) and enable scheduler autogrouping (`CONFIG_SCHED_AUTOGROUP=y`). The `x86_64`, `nvidia`, and `virt-x86_64` flavors use the ORC stack unwinder (`CONFIG_UNWINDER_ORC=y`).
- All flavors compile in Kernel Samepage Merging (`CONFIG_KSM=y`) and Pressure Stall Information (`CONFIG_PSI=y`). KSM scanning starts off. PSI accounting starts on and reports CPU, memory, and I/O pressure under `/proc/pressure/`.
- All flavors enable block-I/O cgroups and throttling, BPF JIT support, and ZRAM writeback support. The Zswap shrinker is on by default. ZRAM writeback requires a backing device.
- `INIT_ON_ALLOC_DEFAULT_ON` and `IKCONFIG` are per-flavor. `SCHEDSTATS` is opt-in.
- `MODULE_UNLOAD` stays on everywhere: it is the only way a rarely used driver returns its memory at runtime.
- `TRIM_UNUSED_KSYMS` is deliberately never enabled. It shrinks the export table to what in-tree modules use, which breaks out-of-tree DKMS builds against the full table.
- No compression codec is removed. The audit found only about 37 KiB of resident decompressor code outside Zstd and LZ4, so every codec that a flavor's defconfig selects still ships.

The expected result across the matrix is roughly 2.0-2.3 MiB (8-9 %) less resident memory, plus a smaller on-disk boot image and module tree from Zstd.

## Module signing, compression, and packaging

Set the repository Actions secret `UFLINUX_MODULE_SIGNING_KEY` to the base64-encoded module-signing key in the combined format Kbuild expects: a PKCS#8 private key followed by its self-signed X.509 certificate in one PEM file, the same layout as the `certs/signing_key.pem` the kernel generates for itself. Kbuild reads the certificate out of that file to embed in the kernel and the private key out of it to sign modules, so a key-only PEM is rejected. Every flavor signs with an EC NIST P-384 key and sha384 (`MODULE_SIG_KEY_TYPE_ECDSA`, `MODULE_SIG_SHA384`), which cuts about 380 bytes of signature trailer out of every compressed module compared to RSA-4096/sha256 and makes load-time verification cheaper. sha384 is the only hash every supported source allows next to an EC key: from 6.50 on, `MODULE_SIG_KEY_TYPE_ECDSA` depends on `!(MODULE_SIG_SHA256 || MODULE_SIG_SHA3_256)` and Kconfig would silently build an RSA key instead. Generate one with `openssl req -new -x509 -newkey ec -pkeyopt ec_paramgen_curve:secp384r1 -noenc -sha384 -days 36500 -keyout key.pem -out cert.pem -subj "/CN=UFlinux kernel module signing key" && cat key.pem cert.pem | base64 -w0 && rm key.pem cert.pem`, then set it as the secret. The commonName becomes the `signer` field in every module, so keep it stable across regenerations. A flavor can go back to RSA with `"module_sig_key_type": "RSA"` and `"module_sig_hash": "sha256"` in `targets.json`; the key must then be an RSA one, so keys and modules are always regenerated together. Every flavor builds with `MODULE_SIG_ALL` and that key, so modules carry a real signer instead of tainting the kernel with `TAINT_UNSIGNED_MODULE`. `MODULE_SIG_FORCE` stays off because locally built DKMS modules are unsigned. `scripts/build.py` publishes the matching certificate once per release, as `uflinux-module-cert.x509`, and stages a per-flavor copy that each kernel package ships at `/boot/module-cert-uflinux-<flavor>.x509`, so two flavors installed side by side do not fight over one path; it deletes the private key from the object tree so it never reaches an artifact. A build without the secret warns and ships unsigned modules, which is fine for a fork pull request; the job that publishes a release refuses to run without it.

Modules install Zstd-compressed (`.ko.zst`) and the ARM64 EFI flavors compress the boot image with Zstd. Alpine's `kmod` and `mkinitfs` are built against `zstd-dev`, and the in-kernel Zstd decompressor is already resident, so neither the initramfs generator nor early userspace needs anything extra.

Each flavor now publishes two APKs: `linux-uflinux-<target>` (the boot files: kernel image, initramfs inputs, `System.map`, and build config) and `linux-uflinux-<target>-modules` (the whole `/lib/modules/<abi>` tree, including `modules.dep` and the built-in module lists). The kernel package depends on the exactly matching modules package, so `apk add ./linux-uflinux-<target>-<version>-r<revision>.apk` still installs both and the mkinitfs trigger still sees a complete module tree. A driverless guest can keep the kernel package and drop the modules package later if the package manager allows it.

### Bcachefs

Every modules APK ships `kernel/fs/bcachefs/bcachefs.ko.zst`. The resolver selects the newest stable Rust-based Bcachefs release and records its vendored archive, version, and SHA-256 for the entire matrix. Kbuild compiles it from those sources, with its bundled Rust support, and signs it with the kernel's module key. The upstream Kconfig selects its dependencies, including CRC64, LZ4 and LZ4HC, compression libraries, and POSIX ACLs. The build enables quotas and leaves standard latency accounting on.

On PPC64LE, the builder applies compatibility fixes for affected versions. The module reads the page-cache order when sizing the writeback buffer pool, uses the kernel's C warning path when Rust warning assembly is unavailable, and keeps unused 32-bit futex types opaque.

Publication requires the matching Bcachefs version, module ABI, signer, and dependency entries in every modules APK. Boot tests exercise load, write, and remount on x86_64, ARM64, and PPC64LE. Install Alpine's `bcachefs-tools` to manage Bcachefs data volumes.

All flavors ship Btrfs and the NFSv3 and NFSv4 clients as modules. Kernels ship the `ntfs` driver as a module, with `ntfs3` on Raspberry Pi while its vendor kernel lacks the newer driver. Orange Pi RV2 also ships TUN, EROFS, the NFS server, and the SMB server as modules and enables fscrypt and fs-verity.

KVM ships as modules on x86_64, RISC-V, and PPC64LE. ARM64 kernels build in KVM because their Kconfig exposes it as a boolean.

### The `nvidia` flavor

The `nvidia` flavor is the `x86_64` kernel with the in-tree `nouveau` driver disabled and the open GPU kernel modules from [NVIDIA/open-gpu-kernel-modules](https://github.com/NVIDIA/open-gpu-kernel-modules) built out of tree against it. `scripts/resolve.py` pins the newest release tag at resolve time and records it in `resolved.json`; the fingerprint includes it, so a new driver release invalidates the CI caches. `scripts/build.py` downloads that tarball, builds `nvidia`, `nvidia-modeset`, `nvidia-drm`, `nvidia-uvm`, and `nvidia-peermem` with the same Clang toolchain after the in-tree modules are staged, and installs them signed and Zstd-compressed at `kernel/drivers/video/` in the module tree. `build-<target>.json` records the driver version, tag, tarball URL, and SHA-256. NVIDIA supports kernels as new as the driver itself and no newer, so a kernel that outruns the driver fails the module build; that costs only the driver package. The flavor still publishes its kernel and modules APKs, and the reason is recorded in the release annotations and in `build-<target>.json`. The same applies when the resolver cannot read the newest release tag at all — a GitHub outage or an unexpected tag costs the driver package, never the rest of the matrix.

That flavor publishes a third APK, `linux-uflinux-nvidia-nvidia-open-<driver-version>-r<revision>.apk`, which holds only the driver modules and depends on the exactly matching `linux-uflinux-nvidia-modules` package. `apk add ./linux-uflinux-nvidia-<version>-r<revision>.apk` installs the kernel and modules packages; add the driver APK explicitly if you want the NVIDIA driver. `nvidia-drm` needs `options nvidia-drm modeset=1` for kernel modesetting, and the GPU's firmware is not in the kernel tree: install the matching `linux-firmware` package. `i915` stays enabled so systems with both an Intel iGPU and a NVIDIA GPU still light up a console.

#### CMP unlock with gpu-unlock

The same driver APK also ships [Zagitta/gpu-unlock](https://github.com/Zagitta/gpu-unlock), a module that unlocks the confidential-compute (CMP) restriction on data-center Tesla/A-series boards before the NVIDIA driver takes over. `scripts/resolve.py` pins the newest `main` commit and reads the NVIDIA driver release and firmware input URLs out of the project's own `Makefile`, so the module and the firmware it asks for always come from the same driver version. `scripts/build.py` fetches that tarball, downloads the two NVIDIA inputs into `work/<target>/gpu-unlock-cache/inputs` (about 370 MiB, reused across runs and skipped when already present), runs the upstream extraction to generate the firmware, and builds `gpu_unlock.ko` against the flavor's kernel with the same Clang toolchain and signing key. The module lands at `kernel/drivers/video/gpu_unlock.ko.zst` next to the driver, and the generated firmware is installed at `/lib/firmware/gpu-unlock/<driver-version>/`, with the upstream and NVIDIA notices under `/usr/share/licenses/gpu-unlock{,-firmware}/`. `build-<target>.json` records the pinned commit, the driver version the firmware came from, and the firmware file list. Because gpu-unlock rides in the driver APK, a driver build failure drops both, and the reason is recorded the same way.

The module does nothing until you name the cards to unlock, so installing it changes nothing on its own. Add `gpu_unlock.targets=all` (or a comma-separated list of `PCI` addresses) to the kernel command line or to `/etc/modprobe.d/`, and load it before `nvidia`. It declares every firmware file it requests with `MODULE_FIRMWARE`, but mkinitfs only collects firmware for modules that some enabled feature pulls in, so the APK ships an opt-in feature drop-in at `/etc/mkinitfs/features.d/gpu-unlock.{modules,files}`. To unlock from early userspace, add `gpu-unlock` to `features` in `/etc/mkinitfs/mkinitfs.conf` and rerun `mkinitfs`. The firmware is extracted from NVIDIA's own package rather than redistributed under a free licence, so review the pinned NVIDIA Driver License Agreement in `/usr/share/licenses/gpu-unlock-firmware/NVIDIA-LICENSE` before republishing the package.

### The Orange Pi RV2 flavor

The RV2 does not follow the release the generic flavors use. Its patch set is written against a
kernel that has not been released yet, so the target names a series instead of a source
(`"source": "rc-7.4"`) and the resolver takes the newest release of that series from kernel.org's
own list: the release candidate while that is all there is, then 7.4, then 7.4.y, with nothing here
to edit when the release ships. A candidate has no tarball, so its source is a shallow fetch of the
tag from kernel.org's git tree, and its package version is written `7.4_rc7`, since an APK version
has one hyphen only, for its revision. The set lives in `patches/orangepi-rv2/` and the
configuration in `rv2_defconfig` in the tree, so both are reviewable, diff against the base
defconfig, and shrink as the work goes upstream. It used to build twice: the second flavor was
Orange Pi's vendor recipe, Linux 6.6 with Kylin's `ky/` driver tree, a downloaded vendor `.config`
and four local build fixes, resolved from `orangepi-build` by an `orange` resolver. That recipe is
gone, and with it the resolver and those four patches;
`docs/orangepi-rv2-vendor-to-mainline.md` keeps the vendor-tree anatomy, what each vendor block was
replaced with, how to refresh the set onto a newer base, and how to bring the flavor back if a
board ever needs it. The one thing the switch costs is that the device tree moves from `ky/` to
`spacemit/`, which is a boot-entry change on a board installed under the old flavor.

What the flavor describes: the console, both EMAC ports with MAC addresses read from the onboard EEPROM, eMMC and the SD slot with UHS modes, QSPI flash and its partitions, both PCIe lanes, USB, the P1 PMIC with its regulators, RTC and restart handler, the thermal sensor, CPU frequency scaling, the sys LED, PWM14 and the two header I2C buses. Onboard Wi-Fi and Bluetooth are described for in-tree `brcmfmac` and `hci_uart`'s bcm protocol instead of the vendor's 439k-line `bcmdhd`, and audio is the ES8323 codec behind `simple-audio-card`. None of it has been booted on a board yet.

The configuration is meant to run a desktop, not only the board. `rv2_defconfig` carries the
vendor config's equivalents plus what a graphical session loads: the filesystems automounting and
loop-mounting ask for, `hidraw` and the HID drivers for touchscreens and tablets, the dma-buf heaps
and a 128 MiB CMA area behind the display buffers, the ALSA sequencer and OSS emulation, USB
webcams, the Bluetooth profiles for headsets, keyboards and tethering, nftables, WireGuard, BPF JIT
and fanotify. Section 10 of the porting document records the two audits that picked that list and
what a desktop still does not get on this board: HDMI audio, which the vendor tree describes but
leaves disabled and so has never been run by anyone, and 3D, since the GPU still has no node.

The GPU is the one thing deliberately left disabled. Upstream's `powervr` driver (in
`drivers/gpu/drm/imagination`, enabled as `CONFIG_DRM_POWERVR`) supports the K1's BXE-2-32 core in
principle, but the BVNC it reports, 36.29.52.182, is not in the driver's table of accepted cores,
which holds three entries, the firmware is not in linux-firmware, and the APMU genpd driver the
power domain needs only reaches stable in 7.4. The vendor `img-rogue` driver is a different
generation with a private kernel-to-userspace ABI, so it is not carried as an optional module
either; the two must never be mixed, because `img-rogue` pairs with the vendor GL blob and
`powervr` pairs with Mesa's `pvr`. The display pipeline is in tree as `drivers/gpu/drm/spacemit`, with the HDMI path enabled and the DSI path described but panel-less; the camera stack is in tree with every node disabled, because its ISP half needs a closed provider library in user space; and the JPEG encoder is an ordinary V4L2 mem-to-mem driver, so `v4l2jpegenc` and `ffmpeg -c:v mjpeg` work with no vendor library. The 2D engine and the VeriSilicon video codec are the two blocks left without a driver, since their upstream homes are a rewrite rather than a port. EtherCAT stays out of tree, in `modules/ethercat`: it is the IgH EtherCAT master, whose master and device drivers share a private ABI, and IgH is itself an out-of-tree project. The flavor builds that package after the kernel and installs its three modules into the kernel module tree, so they are signed, compressed and packaged like an in-tree driver.

## Publish and install

Set the protected `apk-signing` environment secret `APK_SIGNING_PRIVATE_KEY` to the PEM-encoded ECDSA P-384 (secp384r1) private key used for UFlinux APK signing. The default-branch publishing job uses it to replace the temporary build signatures and verify every APK. The published release includes the public key, Zstandard-compressed APKv3 packages, SHA-256 checksums, resolved inputs, build manifests, and configured kernel sources.

After completing the [verified installation and upgrade guide](https://github.com/UFlinux-project/uflinux/blob/main/docs/apkv3.md), install the matching kernel with `apk add ./linux-uflinux-<target>-<version>-r<revision>.apk`. Alpine's mkinitfs trigger generates `/boot/initramfs-uflinux-<target>`. Point the bootloader at that initramfs and `/boot/vmlinuz-uflinux-<target>`. Generic and VM variants have distinct paths. Each APK also installs its kernel’s symbol map at `/boot/System.map-uflinux-<target>`. Keep the current boot entry available while testing a new kernel. Install the GPU and board firmware required by your hardware from your Alpine or UFlinux firmware packages.

The `site.yml` workflow verifies and forwards signed APKv3 packages unchanged to the shared SFTP publisher. The unified feed records the kernel tag in `release.txt`.

NVDRIVER releases publish `linux-uflinux-nvdriver-driver`, `uflinux-nvdriver`, and `uflinux-nvdriver-firmware-pre-gsp` with the kernel and its normal module package. The resolver follows the latest stable NVDRIVER tag and uses its declared R580 desktop ABI to select the NVIDIA installer and firmware manifest. A failed driver build or package verification records an omission in `build-nvdriver.json` and leaves the kernel pair available. To build just this target locally, run `python3 scripts/resolve.py --target nvdriver` followed by `scripts/container.sh nvdriver`.

Before publishing the first NVDRIVER release to the unified feed, deploy the UFLinux repository validator that recognizes the NVDRIVER packages. Make `APK_REPOSITORY_PUBLISHER_SHA` available to the kernel and apps repositories with that UFLinux commit as its value, so both publishers and the origin validate the same package set.

Existing installations need the new P-384 key and Zstandard-enabled apk-tools. Follow the [verified installation and upgrade guide](https://github.com/UFlinux-project/uflinux/blob/main/docs/apkv3.md) before using this feed, or install a fresh image.

UFLinux publishes applications, system packages, GPU drivers and kernels together.
Keep the Alpine 3.25 main and community entries. On an existing 3.25 system,
replace all previous UFLinux entries in `/etc/apk/repositories` and
`/etc/apk/repositories.d/*.list` with this single line.

```text
v3 https://repo.uflinux.org/apk/v3.25/uflinux
```

Check the signing keys in `/etc/apk/keys` against the distribution source before
running `doas apk update` and `doas apk upgrade`. The signed index for each
architecture is `Packages.adb`. Old repository addresses have no redirects.

- **Orange Pi RV2.** Use the vendor U-Boot and its existing boot script. Update a test boot entry to load the raw `vmlinuz-uflinux-orangepi-rv2`, matching initramfs, and the device tree the package installs at `/boot/dtbs-uflinux-orangepi-rv2/spacemit/k1-orangepi-rv2.dtb`; a generated entry names the boot-partition copy of that directory, `/dtbs/spacemit/k1-orangepi-rv2.dtb`. Preserve the board’s existing console, root-device, and boot arguments. A board installed under the old vendor flavor has an `FDT` line naming `ky/x1_orangepi-rv2.dtb`, which this flavor no longer ships, so that line has to move with it. The package carries every K1 and K3 device tree the build produces, including `spacemit/k1-orangepi-r2s.dtb` and `spacemit/k1-bananapi-f3.dtb`.
- **Dragon Q6A.** Use Radxa's UEFI firmware and a GRUB or extlinux test entry pointing to the matching kernel and initramfs. For device-tree boot, use `dtbs-uflinux-dragon-q6a/qcom/qcs6490-radxa-dragon-q6a.dtb`.
- **Raspberry Pi 3, 4, and 5.** Put the packaged `kernel8.img`, Broadcom DTBs, and `overlays/` on the firmware partition. In `config.txt` use `arm_64bit=1` and `kernel=kernel8.img` so Pi 5 selects it even when `kernel_2712.img` is present. Copy the generated initramfs onto that partition if it is separate and select it with `initramfs initramfs-uflinux-rpi followkernel`.

For physical validation, boot each board with its own DTB and confirm the running ABI with `uname -r`. Verify root-disk and network access, the default TCP congestion control with `sysctl net.ipv4.tcp_congestion_control`, and MGLRU's main enable bit in `/sys/kernel/mm/lru_gen/enabled`. On Pi, confirm `getconf PAGESIZE` returns `4096` on each model. Real board boot coverage requires hardware. The automated VM checks cover VirtIO storage, networking, and serial console.
