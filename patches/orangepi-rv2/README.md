# Orange Pi RV2 on stable mainline

Carries the Orange Pi RV2 (SpacemiT K1) onto the current stable kernel. This is
the whole of the `orangepi-rv2` flavor: the target has no other patch directory
and no vendor source. Patches are applied with plain `git apply`, in file-name
order, onto the extracted kernel tarball, so they are keyed to the series the
resolver picks and have to be refreshed when it moves.

The flavor used to be the second of two. The other one built Orange Pi's vendor
recipe (`source: orange`, Linux 6.6 with the Kylin `ky/` driver tree and a
downloaded vendor `.config`) and carried four bcmdhd and Realtek build fixes in
this directory. Those fixes belonged to a tree this flavor does not build, so
they went with it; `docs/orangepi-rv2-linux-7.3-port.md` records what every
vendor block was replaced with, which is what a revival of that recipe would
start from.

## The set

Twenty-six patches on `v7.3.9`, written on branch `rv2-7.3`. Each one compiles
and the set is ordered so that each is a self-contained change: a board
description, then a driver, then the node that enables it.

| Patch | What it does | Upstream status |
| --- | --- | --- |
| `0001` | sync K1 and RV2 with upstream | backport of nine commits merged for v7.4 |
| `0002` | K1 SDIO host and I2S controllers | new, for linux-riscv |
| `0003` | enable the rest of the RV2 | new, for linux-riscv |
| `0004` | watchdog bindings | new, for linux-watchdog |
| `0005` | K1 watchdog driver | new, for linux-watchdog |
| `0006` | `rv2_defconfig` | vendor-only, not for submission |
| `0007` | K1 JPEG encoder | new, for linux-media |
| `0008` | nodes for the 2D engine and video codec | new, for linux-riscv |
| `0009` | the codec stack decisions, documented | new, for linux-doc |
| `0010` | boot mode selection | new, for linux-riscv |
| `0011` | SoC identification | new, for linux-riscv |
| `0012`–`0017` | camera: platform manager, CSI-2 receiver, VI and ISP front end, ISP back end, post processor, sensor helper | new, for linux-media |
| `0018` | camera bindings | new, for linux-media |
| `0019` | camera nodes | new, for linux-riscv |
| `0020` | gate the media drivers on the SoC | part of the two media ports |
| `0021` | display bindings | new, for linux-arm-ml |
| `0022`–`0024` | display pipeline, MIPI DSI host, HDMI transmitter | new, for linux-arm-ml |
| `0025` | display nodes | new, for linux-riscv |
| `0026` | build the display driver | vendor-only, not for submission |

Patch 0001 is not a port, it is a backport: OPP tables, CPU supplies for
`cpufreq-dt`, the Zic64b extension on the CPU nodes, node ordering, the console
baud rate, and the ONIE TLV EEPROM layout that feeds both Ethernet MAC
addresses. It exists so the board description starts where upstream is rather
than where 7.3 is. Only the files this build consumes are synced; the same
changes for the other K1 boards are left to upstream.

Patch 0002 adds what `k1.dtsi` is missing but the driver tree already supports:
the third SD host, which is the SDIO slot, and the two I2S controllers. The PDMA
request numbers for I2S were already in `k1-pdma.h`, and `sdhci-of-k1.c`,
`mmp_pdma.c` and `sound/soc/spacemit/k1_i2s.c` are all upstream, so nothing here
needs a driver.

Patch 0003 describes the hardware on this board that the vendor tree drove
through its own `ky/` drivers, now on the in-tree drivers: the AP6256 on SDIO
with `mmc-pwrseq-simple` and `brcmfmac`, its Bluetooth function on `uart2` with
`hci_uart`'s bcm protocol, the ES8323 codec behind `simple-audio-card`, the two
header I2C buses and PWM14.

Patches 0004 and 0005 are the one board-enabled vendor block with no upstream
counterpart. The block is a 16 bit counter at 256 Hz with an unlock pair in front
of every register and one MPMU bit that releases the reset output; the vendor
carried it as `drivers/watchdog/x1_wdt.c`, 857 lines, of which the three things
that made it big (a restart handler, an in-kernel feed timer, and a reboot-command
buffer for the bootloader) belong to other drivers and are not carried.

Patch 0006 replaces the downloaded vendor `.config` with a defconfig in the tree,
so the configuration is reviewable and diffs against the base defconfig.
`PREEMPT_RT`, module signing and compression stay with the build recipe, which
already sets them for every flavour.

The media patches (0007–0020) replace the vendor's `drivers/soc/ky/{jpu,v2d}` and
`drivers/media/platform/ky`. The JPEG encoder is a normal V4L2 M2M driver, so
GStreamer's `v4l2jpegenc` and `ffmpeg -c:v mjpeg` work with no SpacemiT library
and the vendor `libjpu` ioctl ABI is not carried. The camera stack is a port of
every capture block, one module per block, and every node stays disabled: the
vendor ISP and post-processor halves are driven by a closed provider library, so
enabling them today yields media entities no application can drive. The 2D engine
and the VeriSilicon codec get nodes and no driver; the reasoning is in patch 0009.

The display patches (0021–0026) replace `drivers/gpu/drm/ky`. The pipeline,
planes, command-list generator and per-plane MMU are a real port on the standard
helpers with `drm_gem_shmem_helper` GEM; the vendor's writeback engine, sysfs
interface, bootloader hand-off and GEM allocator are not carried. Only the HDMI
path is enabled, which is what the vendor board file does; the DSI path has no
panel described.

## What is not here

- **GPU.** `CONFIG_DRM_POWERVR` is set, but there is no GPU node. Upstream's
  `powervr` driver covers the K1's BXE-2-32 core in the 36.29.52.182 BVNC, but it
  refuses unknown cores without `powervr.exp_hw_support=1`, that BVNC is not in
  its device table, the APMU genpd driver the power domain needs is in the
  series the PM maintainer took on 25 Nov 2026 (so 7.4, not 7.3), and
  `powervr/rogue_36.29.52.182_v1.fw` is not in linux-firmware. The node is left
  out until all four hold. The vendor `img-rogue` driver is not carried either:
  it is a different generation with a private kernel/user ABI and must
  not be mixed with the Mesa `pvr` driver. The same genpd gap blocks the AI core
  (`ky,x1-rproc` and its mailbox driver).
- **2D engine and video codec.** Described by a node, no driver. `v2d` is a
  misc-device task ABI rather than a decoder, and the codec's front end is the
  private `mvx` API with `linlon-*.fwb` firmware; the upstream home for the
  latter is the stateless uAPI driver, which is a rewrite, not a port.
- **EtherCAT.** Out of tree, in `modules/ethercat`, because the IgH master and
  its device drivers have a private ABI and IgH is itself an out-of-tree project.
  The flavor builds the package and ships its three modules with the kernel.
- **eFuse, IR, CAN, ADC, RNG.** Not enabled on this board, so nothing to carry.
  SoC identification is in tree but its node stays disabled until there is an
  nvmem provider for the fuses.

## Refreshing the set

The tree the set was written against is `v7.3.9`, and the set is the record of
the work: `git am` on these 26 files rebuilds the branch, commit messages and
authorship included. To move it:

```bash
git -C work/orangepi-rv2/kernel log --oneline -5   # after a build
```

To check a refreshed set without a full build, apply the patches in a scratch
checkout of the base and compare the trees:

```bash
git worktree add --detach /tmp/check v7.3.9
for p in patches/orangepi-rv2/*.patch; do git -C /tmp/check apply "$p"; done
git -C /tmp/check add -A && git -C /tmp/check commit -m applied
test "$(git -C /tmp/check rev-parse HEAD^{tree})" = "$(git rev-parse <branch>^{tree})"
```

The set is green when that comparison is equal, `rv2_defconfig` round-trips
through `savedefconfig`, and `Image dtbs modules` builds with both gcc and
`LLVM=1` with `W=1` silent on the new directories.

Patch 0001 disappears on its own once the resolver moves to 7.4, and so does
much of 0008 and 0019, which describe hardware whose drivers are still waiting
for the power-domain series. Patches 0002, 0003, 0004, 0005 and 0007 should go
upstream and then disappear too; the point of splitting them the way they are is
that each one is a self-contained submission.
