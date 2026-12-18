# Orange Pi RV2 on stable mainline

Carries the Orange Pi RV2 (SpacemiT K1) onto the current stable kernel, for the
`orangepi-rv2-mainline` target. Patches are applied with plain `git apply`, in
file-name order, onto the extracted kernel tarball, so they are keyed to the
series the resolver picks and have to be refreshed when it moves.

The board already has a target here, `orangepi-rv2`, which builds Orange Pi's
vendor recipe (`source: orange`, Linux 6.6 with the Kylin `ky/` driver tree and
a downloaded vendor `.config`). This set is the way onto mainline, so both
targets build side by side and the vendor one keeps working while the rest of
the port lands. The patch directory is chosen by target name, which is why the
two targets can share a source; `patches/orangepi-rv2/` stays with the vendor
target and holds its four bcmdhd and Realtek fixes.

## The set

| Patch | Upstream status |
| --- | --- |
| `0001-…-sync-K1-and-Orange-Pi-RV2-with-u…` | backport of nine commits merged for v7.4 |
| `0002-…-add-the-K1-SDIO-host-and-the-I2S…` | new, for linux-riscv |
| `0003-…-enable-the-rest-of-the-Orange-Pi…` | new, for linux-riscv |
| `0004-riscv-configs-add-rv2_defconfig` | vendor-only, not for submission |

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

Patch 0004 replaces the downloaded vendor `.config` with a defconfig in the
tree, so the configuration is reviewable and diffs against the base defconfig.
`PREEMPT_RT`, module signing and compression stay with the build recipe, which
already sets them for every flavour.

## What is not here

- **GPU.** `CONFIG_DRM_POWERVR` is set, but there is no GPU node. Upstream's
  `powervr` driver covers the K1's BXE-2-32 core in the 36.29.52.182 BVNC, but it
  refuses unknown cores without `powervr.exp_hw_support=1`, that BVNC is not in
  its device table, the APMU genpd driver the power domain needs is in the
  series the PM maintainer took on 25 Nov 2026 (so 7.4, not 7.3), and
  `powervr/rogue_36.29.52.182_v1.fw` is not in linux-firmware. The node is left
  out until all four hold. The vendor `img-rogue` driver stays with the vendor
  target: it is a different generation with a private kernel/user ABI and must
  not be mixed with the Mesa `pvr` driver.
- **Display.** `drm/ky` is a 21k-line port in progress, tracked separately.
- **Camera and video codecs.** Same.
- **EtherCAT.** Out of tree, in `modules/ethercat`, because the IgH master and
  its device drivers have a private ABI and IgH is itself an out-of-tree project.

## Refreshing the set

The tree the set was written against is `v7.3.9`. To move it:

```bash
git -C work/orangepi-rv2-mainline/kernel log --oneline -5   # after a build
```

Patch 0001 disappears on its own once the resolver moves to 7.4. Patches 0002
and 0003 should go upstream and then disappear too; the point of splitting them
the way they are is that each one is a self-contained submission.
