# Orange Pi RV2 on mainline

Carries the Orange Pi RV2 (SpacemiT K1) onto a kernel that has not been released yet. This is
the whole of the `orangepi-rv2` flavor: the target has no other patch directory and no vendor
source. Patches are applied with plain `git apply`, in file-name order, onto the extracted kernel
tarball, so they are keyed to the series the resolver picks and have to be refreshed when it moves.

The flavor used to be the second of two. The other one built Orange Pi's vendor recipe
(`source: orange`, Linux 6.6 with the Kylin `ky/` driver tree and a downloaded vendor `.config`)
and carried four bcmdhd and Realtek build fixes in this directory. Those fixes belonged to a tree
this flavor does not build, so they went with it;
`docs/orangepi-rv2-vendor-to-mainline.md` records what every vendor block was replaced with, which
is what a revival of that recipe would start from.

## The set

The set contains 42 patches for `v7.4-rc7`.

| Patch | What it does | Upstream status |
| --- | --- | --- |
| `0001` | K1 SDIO host and I2S controllers | new, for linux-riscv |
| `0002` | enable the rest of the RV2 | new, for linux-riscv |
| `0003` | watchdog bindings | new, for linux-watchdog |
| `0004` | K1 watchdog driver | new, for linux-watchdog |
| `0005` | `rv2_defconfig` | vendor-only, not for submission |
| `0006` | K1 JPEG encoder | new, for linux-media |
| `0007` | nodes for the 2D engine and video codec | new, for linux-riscv |
| `0008` | the codec stack decisions, documented | new, for linux-doc |
| `0009` | boot mode selection | new, for linux-riscv |
| `0010` | SoC identification | new, for linux-riscv |
| `0011`–`0016` | camera: platform manager, CSI-2 receiver, VI and ISP front end, ISP back end, post processor, sensor helper | new, for linux-media |
| `0017` | camera bindings | new, for linux-media |
| `0018` | camera nodes | new, for linux-riscv |
| `0019` | gate the media drivers on the SoC | part of the two media ports |
| `0020` | display bindings | new, for linux-arm-ml |
| `0021`–`0023` | display pipeline, MIPI DSI host, HDMI transmitter | new, for linux-arm-ml |
| `0024` | display nodes | new, for linux-riscv |
| `0025` | build the display driver | vendor-only, not for submission |
| `0026` | use 16-bit accesses for SDHCI Host Control 2 during SDIO probe | local fix |
| `0027` | guard HDMI hot-plug IRQs across DRM component bind and unbind | local fix |
| `0028` | keep the current SDHCI pin configuration when a voltage state is absent | local fix |
| `0029` | program all supported DMA address bits for Saturn display command lists | local fix |
| `0030` | keep the RV2 JPEG engine disabled while its driver stalls at probe | local workaround |
| `0031` | fix the RV2 Wi-Fi power-enable polarity and describe its supply | local fix |
| `0032` | enable the P1 clock output that supplies the RV2 Wi-Fi module | local fix |
| `0033` | use the in-band SDIO interrupt for RV2 Wi-Fi | local fix |
| `0034` | enable zstd-compressed firmware loading in `rv2_defconfig` | local fix |
| `0035` | build the kernel modules required by UFLinux's iwd backend | local fix |
| `0036`–`0039` | register the CCU power-domain devices and add the SpacemiT APMU genpd driver | backports |
| `0040` | describe the K1 PowerVR GPU and enable it on the RV2 | adapted from the GPU device-tree series |
| `0041` | recognize the BXE-2-32 as experimental hardware | backport |
| `0042` | build the SpacemiT power-domain driver in `rv2_defconfig` | local config |

The set was twenty-six patches on `v7.3.9` until 19 Dec 2026. The one that went was the sync of
the K1 and RV2 board files with what upstream took during the 7.4 merge window: OPP tables, the CPU
supplies `cpufreq-dt` needs, the ONIE TLV EEPROM layout that feeds both Ethernet MAC addresses, the
console baud rate, node ordering. That patch was a backport rather than a port, and it cherry-picked
empty onto 7.4, which is exactly what it was written to do. The same document's section 9 records
the rest of that move, including the two 7.4 API changes the display and camera ports had to follow
and the defconfig lines that regenerated away.

Patch 0001 adds what `k1.dtsi` is missing but the driver tree already supports: the third SD host,
which is the SDIO slot, and the two I2S controllers. The PDMA request numbers for I2S were already
in `k1-pdma.h`, and `sdhci-of-k1.c`, `mmp_pdma.c` and `sound/soc/spacemit/k1_i2s.c` are all
upstream, so nothing here needs a driver.

Patch 0002 describes the hardware on this board that the vendor tree drove through its own `ky/`
drivers, now on the in-tree drivers: the AP6256 on SDIO with `mmc-pwrseq-simple` and `brcmfmac`,
its Bluetooth function on `uart2` with `hci_uart`'s bcm protocol, the ES8323 codec behind
`simple-audio-card`, the two header I2C buses and PWM14.

The AP6256 also needs board-specific NVRAM at
`/lib/firmware/brcm/brcmfmac43456-sdio.xunlong,orangepi-rv2.txt`. The
[RV2 Wi-Fi bring-up notes](https://github.com/dgshue/OpenWrt-RISC/blob/master/docs/wifi-ap6256.md)
describe the NVRAM extracted from the Orange Pi image. Alpine's `linux-firmware-brcm` supplies
the firmware binary and CLM blob.

Patches 0003 and 0004 are the one board-enabled vendor block with no upstream counterpart. The
block is a 16 bit counter at 256 Hz with an unlock pair in front of every register and one MPMU bit
that releases the reset output; the vendor carried it as `drivers/watchdog/x1_wdt.c`, 857 lines, of
which the three things that made it big (a restart handler, an in-kernel feed timer, and a
reboot-command buffer for the bootloader) belong to other drivers and are not carried.

Patch 0005 replaces the downloaded vendor `.config` with a defconfig in the tree, so the
configuration is reviewable and diffs against the base defconfig. `PREEMPT_RT`, module signing and
compression stay with the build recipe, which already sets them for every flavour. On top of parity
with the vendor config it carries what a graphical session asks for, chosen by diffing against the
generic config the same desktop packages run on elsewhere: the filesystems automounting and
loop-mounting need, `hidraw` and the HID drivers for touchscreens and tablets, the dma-buf heaps and
a 128 MiB CMA area for display buffers, the ALSA sequencer and OSS emulation, USB webcams, the
Bluetooth profiles for headsets and keyboards and tethering, nftables, WireGuard, BPF JIT,
fanotify, and the USB serial and printer drivers. Everything there is a module except what has to
be built in. The reasoning, and the two audits behind it, are in section 10 of the porting document.

The media patches (0006–0019) replace the vendor's `drivers/soc/ky/{jpu,v2d}` and
`drivers/media/platform/ky`. The JPEG encoder is a normal V4L2 M2M driver, so GStreamer's
`v4l2jpegenc` and `ffmpeg -c:v mjpeg` work with no SpacemiT library and the vendor `libjpu`
`JDI_IOCTL_*` ABI is not carried. The camera stack is a port of every capture block, one module per
block, and every node stays disabled: the vendor ISP and post-processor halves are driven by a
closed provider library, so enabling them today yields media entities no application can drive. The
2D engine and the VeriSilicon codec get nodes and no driver; the reasoning is in patch 0008.

The display patches (0020–0025) replace `drivers/gpu/drm/ky`. The pipeline, planes, command-list
generator and per-plane MMU are a real port on the standard helpers with `drm_gem_shmem_helper`
GEM; the vendor's writeback engine, sysfs interface, bootloader hand-off and GEM allocator are not
carried. Only the HDMI path is enabled, which is what the vendor board file does; the DSI path has
no panel described.

## Experimental PowerVR on the RV2

Patches `0036`–`0042` enable the GPU's power island and describe the BXE-2-32 (BVNC
`36.29.52.182`). The `powervr` module needs `exp_hw_support=1` and
`powervr/rogue_36.29.52.182_v1.fw` from the
[Imagination firmware branch](https://gitlab.freedesktop.org/imagination/linux-firmware/-/blob/powervr/powervr/rogue_36.29.52.182_v1.fw).

The UFLinux image installs the `uflinux-rv2-powervr` APK. Its Mesa 26.3.2 recipe
applies `mesa-powervr-transfer-heap.patch` before building the Vulkan driver with
`-Dvulkan-drivers=imagination`. The transfer preparation array otherwise overflows the default
musl worker stack in a Zink workload. For cross builds, build the compiler tools on the host
first, pass `-Dmesa-clc=system -Dprecomp-compiler=system`, and generate
`src/imagination/pco/usclib/pco_usclib.h` before the Vulkan target. The image uses the
Alpine 3.25 Mesa EGL and Zink libraries with the board ICD in `/usr/share/uflinux/powervr/`.

Pila needs the DRM card with HDMI scanout as `render-gpu` when using this firmware framebuffer.
Mesa's render-only path renders on the separate PowerVR device and shares scanout buffers with
the display driver. `MESA_LOADER_DRIVER_OVERRIDE=zink` on the display card bypasses that path.
The UFLinux launcher selects the experimental ICD when the RV2 render node is available and
passes `GSK_RENDERER=gl` to the GTK 4 session by default.

Patch `0043` supplies the firmware framebuffer DTB used by the RV2 boot menu. Its
`simple-framebuffer` node holds both
`clocks = <&syscon_apmu CLK_HDMI>;` and
`power-domains = <&syscon_apmu K1_PMDOMAIN_HDMI>;`. The APMU driver can otherwise switch
off the HDMI power domain while simpledrm continues updating the framebuffer in memory.

## Outstanding ports

- **2D engine and video codec.** Described by a node, no driver. `v2d` is a misc-device task ABI
  rather than a decoder, and the codec's front end is the private `mvx` API with `linlon-*.fwb`
  firmware; the upstream home for the latter is the stateless uAPI driver, which is a rewrite, not
  a port.
- **EtherCAT.** Out of tree, in `modules/ethercat`, because the IgH master and its device drivers
  have a private ABI and IgH is itself an out-of-tree project. The flavor builds the package and
  ships its three modules with the kernel.
- **eFuse, IR, CAN, ADC, RNG.** Not enabled on this board, so nothing to carry. SoC identification
  is in tree but its node stays disabled until there is an nvmem provider for the fuses.

## Refreshing the set

The base is whatever the resolver picks for the series the target names, so ask it rather than
trusting this file:

```bash
python3 scripts/resolve.py --target orangepi-rv2   # prints version, ref and source URL
```

The tree the set was written against is `v7.4-rc7`, and the set is the record of the work: `git am`
on these 25 files rebuilds the branch, commit messages and authorship included. Refresh it on a
branch off that tag, one commit per patch, and keep a fix to a 7.4 API change inside the commit that
introduces the file it touches rather than stacking it on top, so the history stays bisectable.
Export with plain `git format-patch -o patches/orangepi-rv2 v7.4-rc7..<branch>`: the numbered
subjects and the `From` lines are what make a refresh diffable against what is committed here, so
flags that drop them (`--zero-commit`, `--no-numbered`) turn a review into a guess.

To check a refreshed set without a full build, apply the patches in a scratch checkout of the base
and compare the trees:

```bash
git worktree add --detach /tmp/check v7.4-rc7
for p in patches/orangepi-rv2/*.patch; do git -C /tmp/check apply "$p"; done
git -C /tmp/check add -A && git -C /tmp/check commit -m applied
test "$(git -C /tmp/check rev-parse HEAD^{tree})" = "$(git rev-parse <branch>^{tree})"
```

The set is green when that comparison is equal, `rv2_defconfig` round-trips through
`savedefconfig`, and `Image dtbs modules` builds with both gcc and `LLVM=1` with `W=1` silent on
the new directories. Neither local build is the release build: `scripts/build.py` switches a clang
build to distributed ThinLTO, which a defconfig-driven build does not enable, so the LTO path is
what the release workflow checks and nothing else. Regenerate the defconfig rather than hand-merging
it: a line that `savedefconfig` drops is usually one upstream now defaults or selects, and the built
`.config` is where you check that it is still on. Note that `savedefconfig` writes `./defconfig` in
the build directory, not `arch/riscv/configs/rv2_defconfig`, so the regenerated file has to be
copied over.

One more check is worth running after a refresh, because a defconfig edit and a device-tree edit
both fail silently until a board is attached: decompile the built device tree and confirm every
enabled node's compatible resolves to a driver the build produced.

```bash
scripts/dtc/dtc -I dtb -O dts arch/riscv/boot/dts/spacemit/k1-orangepi-rv2.dtb
```

For each `compatible` in a node whose `status` is not `disabled`, grep the string out of the tree
and check that the matching source file has a `.o`. A node with no built driver is a device that
will sit unbound, which is how a missing display or audio card shows up on a board you cannot see.

The fifteen bindings the set adds (`0003`, `0006`, `0009`, `0010`, `0017` and `0020`) have never been
through a review, so check them against the tooling that review uses. This needs the `dtschema` and
`yamllint` Python packages (`python3 -m venv && pip install dtschema` is enough) and is the only
check here that is not part of a build:

```bash
SCHEMAS=$(find Documentation/devicetree/bindings -name 'spacemit*.yaml' | paste -sd:)
make ARCH=riscv LLVM=1 dt_binding_check DT_SCHEMA_FILES="$SCHEMAS"
make ARCH=riscv LLVM=1 dtbs
dt-validate -u Documentation/devicetree/bindings \
  -p Documentation/devicetree/bindings/processed-schema.json arch/riscv/boot/dts/spacemit/*.dtb
```

The first command checks the schemas and their examples, the second validates the six K1 board trees
against them. Both are clean on `v7.4-rc7`; the errors they found the first time they were run were
all in the schemas, not the device trees, which is the failure mode of a binding nobody has ever
validated.

Patches `0001`, `0002`, `0003`, `0004` and `0006` should go upstream and then disappear; the point
of splitting them the way they are is that each one is a self-contained submission. Much of `0007`
and `0018` describes hardware whose drivers are still waiting for the power-domain series, and so
shrinks when that series lands.
