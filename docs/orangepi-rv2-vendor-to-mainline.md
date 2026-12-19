# Orange Pi RV2 — porting the `orange-pi-6.6-ky` vendor kernel onto mainline Linux

Analysis of `orangepi-xunlong/linux-orangepi`, branch `orange-pi-6.6-ky`, and the implementation
plan for the patchset that replaces it. The plan was written against the then-current stable Linux
(**7.3.9**, 2026-12-14); the set now rides the newest **7.4** release, which is 7.4-rc7 as of
19 Dec 2026, and section 9 records what that move changed.

---

## 1. What the vendor branch actually is

| Fact | Value |
| --- | --- |
| Branch tip | `ae9e974d3e19` "Support Orange Pi RV2" (baiywt, 2025-02-12) |
| Its parent | `1007f4bc2688` "Linux 6.6.63" — a **root commit**, a squashed snapshot of upstream v6.6.63 |
| History | 2 commits total. No rebase history, no per-patch granularity |
| Delta | **3898 files changed, +3,834,843 / −2,506** — one single commit |
| SoC | SpacemiT **K1**, branded **Ky X1**; hence `ky` / `x1` naming everywhere (Kylin SDK) |
| Extra customisation | `orangepi-build` adds `external/config/kernel/linux-ky-current.config` (a full 9491-line `.config`) and `external/config/patch/ky-current/*.patch` |

Consequences of the two-commit layout:

* There is no commit-level history to cherry-pick. Everything must be classified by *content*.
* The delta mixes three different things in one commit: real vendor drivers, backports of
  upstream 6.7…6.13 RISC-V work, and board device tree.
* The vendor tree **deletes** the stock RISC-V defconfigs (`defconfig`, `32-bit.config`,
  `64-bit.config`, `rv32_defconfig`, `nommu_*`) and moves `Documentation/riscv` →
  `Documentation/arch/riscv` (that move is upstream 6.7+ anyway).

## 2. Inventory of the custom code

Added code, by block (lines / files), largest first:

| Block | Lines | Files | What it is |
| --- | ---: | ---: | --- |
| `drivers/net/wireless/realtek` | 2,708,167 | 2018 | Out-of-tree Realtek Wi-Fi (8852BS/8852BE, `rtl8852bs` staging trees) |
| `drivers/net/wireless/bcmdhd` | 438,770 | 267 | Broadcom **bcmdhd** driver for the onboard AP6256 (`android,bcmdhd_wlan`) |
| `drivers/gpu/drm/img-rogue` | 290,124 | 510 | Imagination PowerVR **RGX/BXM-4-64** DDK kernel driver (`img,rgx`) |
| `drivers/media/platform/ky` | 62,963 | 138 | Camera stack (ISP, VI, CCIC, CSI-PHY, CPP) + **VPU** (`mvx`) |
| `drivers/net/wireless/aic8800` | 61,488 | 112 | AIC8800 USB Wi-Fi |
| `drivers/input/touchscreen` | 52,751 | 74 | chipone-tddi, focaltech, chsc5xxx (board panels, not RV2) |
| `drivers/net/ethercat` | 49,386 | 105 | EtherCAT master (`igh,x1-ec-master`), RT/industrial add-on |
| `drivers/gpu/drm/ky` | 21,049 | 63 | Display: DPU, MIPI-DSI, HDMI ("saturn"), lt8911exb/lt9711 bridges |
| `drivers/net/ethernet/realtek` | 27,916 | 21 | r8125 2.5GbE (for Orange Pi **R2S**, not RV2) |
| `drivers/soc/ky` | 11,517 | 44 | JPU, V2D, ky-rf (wlan/bt pwrseq + rfkill), pm/hibernate, pm_domain, socinfo, reboot, ddr-bw |
| `arch/riscv/boot/dts/ky` | 10,049 | 40 | `x1.dtsi` (2703), `x1_pinctrl.dtsi`, `x1_orangepi-rv2.dts` (1193), LCD/overlay set |
| `drivers/usb` | 7,787 | 38 | `phy-x1-ci-usb2/otg`, `ehci-x1-ci`, `dwc3-ky`, `ky_onboard_hub`, extcon |
| `sound/soc/codecs` + `sound/soc/ky` | 9,097 | 22 | es8323/es8326/es7210 codecs + Kylin ASoC machine/`ky-snd-i2s`/SSPA |
| `drivers/clk/ky` | 4,277 | 16 | K1 CCU clock driver (`ky,x1-clock`) |
| `drivers/net/ethernet/ky` | 4,095 | 5 | K1 dual GbE `x1_emac` |
| `arch/riscv/kernel`+`include`+`lib` | ~4,000 | 83 | **Backports** of upstream 6.7…6.13 RISC-V work + a few real hacks |
| `arch/riscv/configs` | 2,643 | 9 | `x1_defconfig`, `x1_rt_defconfig`; deletes the 7 stock RISC-V defconfigs |
| `drivers/dma`, `spi`, `i2c`, `mmc`, `pinctrl`, `gpio`, `thermal`, `nvmem`, `watchdog`, `can`, `crypto`, `mailbox`, `misc`, `power`, `iio`, `input/misc`, `media/rc` | ~20,000 | ~90 | Parallel K1 drivers + small vendor extras |

**Modified** upstream files: 288. Only 16 are outside `arch/riscv`, `drivers/`, `sound/`,
`Documentation`, `scripts`, `tools`:
`kernel/smp.c`, `kernel/power/hibernate.c`, `block/blk-settings.c`, `lib/scatterlist.c`,
`lib/raid6/algos.c`, `net/ipv4/af_inet.c`, `net/ipv4/tcp.c`, `net/wireless/reg.c`,
`fs/btrfs/sysfs.c`, `include/linux/{cpuhotplug,dw_apb_timer,mmc/host,pm_opp,pm_wakeirq,swiotlb}.h`,
`include/target/target_core_base.h`.

Nearly all of them are `#ifdef CONFIG_SOC_KY_X1` guarded:

| Core hack | Purpose | Verdict for 7.3 |
| --- | --- | --- |
| `IO_TLB_SEGSIZE 256` (`swiotlb.h`) | SWIOTLB throughput for PCIe/NVMe | Re-measure; likely still wanted. Better: upstream `swiotlb=` tuning |
| `sgl_alloc_order()` masks `GFP_DMA32` | avoid DMA32 for high-order SG | Keep as one small patch if the same failure reproduces |
| `blk-settings.c` drops a `WARN_ON_ONCE` | virt_boundary + max_segment interplay | Re-check; probably obsolete |
| `mmc/host.h` + `mmc/core/{core,mmc,sd}.c` + `sdhci.c` | new host ops (`auto_clk_gate`, `pre_select_hs400`, …), `MMC_CAP2_DISABLE_PROBE_SCAN`, `MMC_CAP2_CRC_SW_RETRY`, suspend/resume hooks | **Drop** — vendor ops existed for `sdhci-of-x1`; upstream `sdhci-of-k1` covers SD/eMMC |
| `pm_opp.h` / `opp/core.c` `dev_pm_opp_set_config_indexed()` | per-cluster OPP clocks for Kylin DVFS | **Drop** — upstream `cpufreq-dt` + `k1-opp.dtsi` (+ the 7.4 DVFS series) |
| `cpufreq-dt.c` / `cpufreq.c` hooks (`ky_cpufreq_ready`, boost-sysfs tweak) | vendor cpufreq | **Drop** |
| `hibernate.c` `platform_*` hooks ignore `platform_mode` | Kylin hibernation on X1 | Drop unless hibernation is a requirement |
| `kernel/smp.c` + `cpu-hotplug.c` (`ai_core_mask_get`, `sbi_flush_local_dcache_all()`) | bind kthreads to the 4 "AI" cores; errata-ish IPI/hotplug fix | Keep only if the hotplug path is still broken; upstream SBI CPU idle is now fine |
| `arch/riscv/Kconfig.socs` `SOC_KY`, `BIND_THREAD_TO_AICORES`, `KY_ERRATA_LOAD_ATOMIC` | vendor SoC symbol + two errata/scheduling knobs | `KY_ERRATA_LOAD_ATOMIC` must be re-checked against K1 errata upstream |
| `tcp.c` `max_wshare` 4M→3M, `raid6/algos.c`, `btrfs/sysfs.c`, `reg.c`, `target_core` | drive-by vendor tweaks | **Drop** — no board value, pure conflict source |

The `arch/riscv` modifications are overwhelmingly **upstream backports** that 7.3 already
contains: the module relocator rewrite (`module.c`, +577/−108), `sys_hwprobe.c` /
`unaligned_access_speed.c` / `kernel_mode_vector.c` / `cpufeature.c` rework, `Zb*`/`Zicond`
march options, shadow-call-stack linker flags, `-mstrict-align` gating, `img,rgx`-friendly
`KBUILD_IMAGE := Image`. Discard all of them.

## 3. The decisive structural problem: two parallel SoC descriptions

The vendor tree does not patch upstream K1 support — it **re-implements** the whole SoC under a
different binding namespace. Every compatible in `x1.dtsi` is absent from 7.3:

```
ky,x1  ky,x1-clock  ky,x1-reset  ky,x1-emac  ky,x1-sdhci  ky,x1-gpio  ky,x1-i2c  ky,x1-spi
ky,x1-qspi  ky,x1-pdma  ky,pxa-uart  ky,x1-pwm  ky,x1-tsensor  ky,usb2-phy  ky,x1-combphy
x1,dwc-pcie  ky,x1-mailbox  ky,x1-rproc  ky,x1-efuse  ky,rf-pwrseq  ky,wlan-pwrseq  ky,bt-pwrseq
ky,hdmi  ky,dpu-online2  ky,dsi2-host  ky,i2s0  ky,v2d  ky,x1isp  ky,x1vi  ky,x1cpp  img,rgx …
```

Upstream 7.3 already drives the same silicon with `spacemit,*`:

| Function | Upstream 7.3 driver | Vendor equivalent |
| --- | --- | --- |
| Clocks / resets | `drivers/clk/spacemit/ccu-k1.c`, `drivers/reset/spacemit/reset-spacemit-k1.c` | `ccu-ky-x1.c`, `reset-ky-x1.c` |
| Pinctrl / GPIO | `pinctrl/spacemit/pinctrl-k1.c`, `gpio/gpio-spacemit-k1.c` | `pinctrl-ky.c`, `gpio-x1.c` |
| I²C / SPI / QSPI | `i2c-k1.c`, `spi-spacemit-k1.c`, `spi-fsl-qspi.c` | `i2c-x1.c`, `spi-x1*.c` |
| SD / eMMC | `mmc/host/sdhci-of-k1.c` | `sdhci-of-x1.c` + core-MMC hacks |
| Dual GbE | `net/ethernet/spacemit/k1_emac.c` | `x1_emac.c` |
| PDMA | `dma/mmp_pdma.c` (`spacemit,k1-pdma`) | `mmp_pdma_x1.c` |
| USB2 PHY / combo PHY / PCIe PHY | `phy/spacemit/phy-k1-usb2.c`, `phy-k1-pcie.c` | `phy-x1-ci-usb2.c`, `x1-combphy` |
| UART / PWM | `spacemit,k1-uart` (8250), `marvell,pxa910-pwm` | `ky,pxa-uart`, `ky,x1-pwm` |
| Thermal sensor | `thermal/spacemit/k1_tsensor.c` | `x1-thermal.c` |
| I²S | `sound/soc/spacemit/k1_i2s.c` | `ky-snd-i2s.c` |
| P1 PMIC (regulators, RTC, reboot) | `mfd/simple-mfd-i2c.c`, `regulator/spacemit-p1.c`, `rtc/rtc-spacemit-p1.c`, `power/reset/spacemit-p1-reboot.c` | `ky-mfd.c`, `rtc-spt-pmic.c`, `ky_reboot.c` |
| PCIe / DWC3 | `pci/controller/dwc` + `spacemit,k1-pcie`, `snps,dwc3` | `x1,dwc-pcie`, `dwc3-ky.c` |
| CPUfreq | `cpufreq-dt` + `k1-opp.dtsi` (+ 7.4 K1 DVFS series) | `ky-cpufreq.c` + OPP hacks |
| Board DT | `arch/riscv/boot/dts/spacemit/k1-orangepi-rv2.dts` (386 lines: sdhci0, emmc, eth0/1, pdma, i2c8+P1, pcie1/2+PHYs, qspi+SPI-NOR partitions, uart0, dwc3+hubs) | `ky/x1_orangepi-rv2.dts` (1193 lines) |

**Therefore this is not a rebase.** A patchset that "brings all custom patches" onto 7.3 by
applying the vendor diff would install a second, competing copy of every K1 driver and a second
SoC description. The correct shape is:

> **Base = upstream 7.3.9 (which already boots the RV2), plus an additive patchset that only
> carries what upstream does not have.**

## 4. Target patchset layout

`scripts/build.py` applies `sorted(patches/<target>/*.patch)` with a flat glob and
plain `git apply`, so the set is a flat, numbered sequence, not a tree:

```
patches/orangepi-rv2/
├── README.md            # what each patch is and its upstream status
├── 0001-…-sync-K1-and-Orange-Pi-RV2-with-u…   backport of the v7.4 K1 dts work
├── 0002-…-add-the-K1-SDIO-host-and-the-I2S…   new, for linux-riscv
├── 0003-…-enable-the-rest-of-the-Orange-Pi…   new, for linux-riscv
└── 0004 … 0026                              watchdog, media, SoC, display, config
```

Display, GPU, multimedia and SoC patches join the same sequence as `00NN-…`. The
four fixes the vendor target used to carry here (bcmdhd include paths, Realtek
platform files) went with it, because they patched a tree this target does not
build; the directory is chosen by target name, which is the only reason the two
could ever coexist.

Rules that keep the set maintainable:

* One patch per upstreamable change; every patch gets a `Upstream status:` line
  (`merged in v7.x`, `submitted`, `vendor-only`).
* No `#ifdef CONFIG_SOC_KY_*` in core files: use the new Kconfig symbols of the ported drivers.
* Never delete stock defconfigs. Ship the board config as `rv2_defconfig`, saved
  with `savedefconfig` from the generic RISC-V defconfig, and let the build recipe
  own `PREEMPT_RT`, signing and compression.
* Re-check the whole set at every stable bump (`git apply --check` in CI, since
  `git apply` has no three-way fallback here) and at each merge window.

## 5. Feature parity plan

Day-1 free (upstream 7.3.9, no patches needed): 8-core SMP boot, console, LEDs, clocks/reset,
pinctrl/GPIO, I²C, P1 PMIC + regulators + RTC, microSD (`sdhci0`), eMMC, dual GbE (`k1_emac` +
Motorcomm PHY), SPI-NOR + partitions, USB3/DWC3 with hub, both PCIe M.2 slots + PHYs, PDMA,
thermal sensor, I²S controller, QSPI.

| Feature | Route | Effort |
| --- | --- | --- |
| Wi-Fi AP6256 (SDIO) | Prefer upstream **brcmfmac** + `mmc-pwrseq-simple` + firmware/NVRAM; keep bcmdhd only if the vendor NVRAM/OOB flow must be preserved | 2–4 d |
| Bluetooth AP6256 | hci_uart/btusb + firmware, or `bt_pwrseq` reset GPIO via `mmc-pwrseq`/GPIO | 1–2 d |
| CPU frequency scaling | upstream `cpufreq-dt` + `k1-opp.dtsi`; take the K1 DVFS series that landed in maintainer trees for 7.4 (backport if needed) | 1 d |
| EEPROM MAC address | `at24` on i2c0 + `nvmem` cells on eth0/eth1 (upstream binding, accepted for 7.4) | 0.5 d |
| Audio (es8323 headphone + HDMI audio) | New ASoC machine driver on upstream `k1_i2s` + existing `es8323`/`simple-audio-card`; HDMI audio from the display driver | 3–5 d |
| Display: HDMI, MIPI-DSI, panel | Port `drm/ky` (21k lines) as `drivers/gpu/drm/spacemit`, re-based on upstream bridge/panel helpers; drop `nulldisp` | 10–15 d |
| GPU: **PowerVR BXE-2-32**, BVNC `36.29.52.182` (not BXM-4-64 — that is K3/TH1520) | **Route A (recommended): upstream `drivers/gpu/drm/imagination`**, already in 7.3. Needs the `spacemit,k1-gpu` binding + DT node, the APMU genpd power-domain series, and either the pending BVNC patch or `powervr.exp_hw_support=1`. Firmware `powervr/rogue_36.29.52.182_v1.fw` is not in linux-firmware yet (Imagination's `powervr` branch has it; a clean-room GPLv3 firmware also exists). Userspace = Mesa `pvr` Vulkan (needs `PVR_I_WANT_A_BROKEN_VULKAN_DRIVER=1` on this BVNC; OpenGL/GLES only via Zink) | 2–3 d |
| Legacy vendor RGX DDK (`img-rogue`, 290k lines) | **Fallback only**: package as an external module for users who need GLES/OpenCL today. Do not merge into the patchset; it is a private KM/UM ABI locked to its own userspace bundle | 3 d if kept |
| Video decode/encode (VPU `mvx`), JPU, V2D | Port as `drivers/media/platform/spacemit` | 10–15 d |
| Camera (ISP/VI/CPP/CCIC, 63k lines) | **In scope.** Port the whole `drivers/media/platform/ky/camera` tree, keeping the vendor ioctl ABI initially; split the port into (a) compile-on-7.3, (b) videobuf2/IOMMU API conversion, (c) media-controller cleanup as a later step | 20–25 d |
| EtherCAT master (`igh,x1-ec-master`) | **In scope, but out of tree**: ship as its own module package against the kernel headers, not part of the in-tree patchset | 2 d packaging |
| eFuse / nvmem | Port `ky-efuse.c` as `drivers/nvmem/spacemit-k1-efuse.c` with new bindings | 2 d |
| Watchdog, IR, CAN | Port `x1_wdt.c`, `ir-ky.c`, `ipms_canfd.c` individually | 3 d |
| Power domains / hibernation | Upstream genpd + a small `spacemit,k1-pd` driver if needed; drop Kylin hibernation | 3 d |
| EtherCAT, aic8800, Realtek Wi-Fi, touchscreens, r8125 | Not part of RV2 parity → **drop**; ship as separate out-of-tree modules if ever needed | — |

## 6. Implementation phases

**Phase 0 — harness (0.5 d).** Fetch `v7.3.9`; build `ARCH=riscv` with
`defconfig + fragment`; produce `Image` + `spacemit/k1-orangepi-rv2.dtb`. Boot on the board
through the existing vendor U-Boot 2022.10ky (SPI-NOR) using a test boot entry. This is the
regression baseline for every later phase.

**Phase 1 — upstream-only parity check (1–2 d).** Verify the day-1 list above on hardware and
record what breaks (SD UHS mode, DWC3 quirks, PCIe PHY ordering). Anything that fails becomes a
candidate patch in `0xx-core`/`7xx-dtb` — and a candidate upstream submission.

**Phase 2 — connectivity (3–6 d).** Wi-Fi/BT, EEPROM MAC, CPUfreq, thermal cooling map.
Exit criterion: board is usable as a headless node with the same network/wireless behaviour as
the vendor kernel.

**Phase 3 — board DTS completion (2–4 d).** Grow `k1-orangepi-rv2.dts` from 386 lines towards
the vendor's 1193: all UARTs/I²C/SPI/PWM/CAN/IR aliases, LED and button nodes, regulator tree,
PCIe slot power, USB role/OTG, reserved-memory for CMA/display. Keep it a diff against upstream,
not a replacement.

**Phase 4 — display (10–15 d).** Port `drm/ky` into `drivers/gpu/drm/spacemit/` with proper
bindings; HDMI first (RV2's usable output), then DSI/panel behind a config option. HDMI audio
card comes with it.

**Phase 5 — GPU (2–3 d, plus upstream dependencies).** The RV2's GPU is a PowerVR **BXE-2-32**
(BVNC `36.29.52.182`) — the BXM-4-64 that everyone quotes is K3's and TH1520's. The modern stack
is already in 7.3: `drivers/gpu/drm/imagination` (`powervr`, `DRM_POWERVR`), which gained RISC-V
support in 6.18 and marked BXM-4-64 MC1 fully supported in 7.3. To use it on the RV2:

1. **DT + binding** — `spacemit,k1-gpu`, `img,img-bxe-2-32`, `img,img-rogue`. Both the binding
   update and the `k1.dtsi` node are on the lists (v2, Nov 2026); carry them in `7xx-dtb` until
   merged.
2. **Power domain** — the GPU island is switched through the APMU; the K1/K3 genpd series was
   received by the PM maintainers in Nov 2026, so it is a 7.4-generation dependency. Without it the
   node will not probe.
3. **BVNC acceptance** — 7.3 rejects `36.29.52.182` with `Unsupported/Unknown GPU`; pass
   `powervr.exp_hw_support=1` or carry the one-line BVNC table patch.
4. **Firmware** — `powervr/rogue_36.29.52.182_v1.fw` is not in linux-firmware yet; ship it from
   Imagination's `powervr` firmware branch (or the clean-room GPLv3 Rogue B-series firmware, which
   already boots on K1 under the unmodified driver).
5. **Userspace** — Mesa's `pvr` Vulkan driver. It is Vulkan-1.2 conformant on BXM-4-64/BXS-4-64,
   but BXE-2-32 is only "device info + firmware available", so it needs
   `PVR_I_WANT_A_BROKEN_VULKAN_DRIVER=1`, it is Vulkan-only, and OpenGL/GLES come through Zink
   (GLES 2.0 from Mesa 26.1, GLES 3.1 targeted for 26.3). Known gap on 7.3: the GPU never
   runtime-suspends; a fix is on the list.

The vendor `img-rogue` DDK therefore becomes an **optional** external module for anyone who needs
GLES/OpenCL today, not part of the patchset. Do not mix the two: PowerVR Services is a private
KM/UM interface and the vendor module must stay paired with the vendor userspace bundle.

**Phase 6 — multimedia (10–15 d).** VPU (`mvx`), JPU and V2D into
`drivers/media/platform/spacemit`, with the vendor's videobuf2 usage modernised to the 7.3
`videobuf2-v2` / DMA-scheduler APIs.

**Phase 6b — camera ISP stack (20–25 d).** `drivers/media/platform/ky/camera` (ISP, VI, CPP,
CCIC, CSI-PHY, sensors) is the largest single vendor-only block and has no upstream counterpart.
Do it in three commits so each stage is reviewable and bisectable: (1) move the tree under
`drivers/media/platform/spacemit/camera` and make it compile against 7.3 with the vendor ABI
untouched; (2) convert videobuf2, IOMMU and of-graph handling to current APIs and drop the
`compat_ioctl32` shim; (3) replace the private subdev glue with media-controller / of-graph
relationships so the two MIPI CSI connectors become real graphs. Keep the vendor ioctls as a
compat layer — the OrangePi Harmony/HarmonyOS userspace depends on them.

**Phase 6c — EtherCAT (2 d).** Build the `drivers/net/ethercat` master as an out-of-tree module
package against the kernel headers. It is unrelated to the RV2's hardware and should not pay the
cost of living in the kernel patchset.

**Phase 7 — upstream + maintenance (continuous).** Submit `0xx-core`, `6xx-soc`, `7xx-dtb`
patches to `linux-riscv`/subsystem trees; track the SpacemiT monthly upstream report and delete
each patch once it is merged. In the UFlinux builder the port first landed as a **second
target**, `orangepi-rv2-mainline`, with `source: stable` and no new resolver: the patch directory
is chosen by target name, so the mainline flavor and the vendor flavor could share one source
resolver while carrying different patch sets and different DTB paths. The plan was to delete the
vendor target once the mainline flavor had been booted and run for a release; that has now been
done on the strength of the build alone, so `orangepi-rv2` is the mainline flavor, and the
`orange` resolver and the vendor target's four build fixes went with it. If a board turns out to
need the vendor recipe again, it comes back as `orangepi-rv2-vendor` and the resolver returns from
history.

Total: **~15 dev-days** for a headless-parity kernel on 7.3 (Phases 0–3), **~35 dev-days**
including display and GPU packaging, **~65–75 dev-days** for the chosen full-parity scope
(VPU/JPU/V2D + camera ISP stack + EtherCAT packaging).

## 7. Risks and open decisions

1. **GPU stack choice is a userspace decision, not a kernel one.** The open path (upstream
   `powervr` + Mesa `pvr`) is Vulkan-only today and its BVNC/power-domain/firmware pieces are
   7.4-generation work, so on 7.3 it is a "bring-up", not a deliverable desktop. If the RV2 image
   must have OpenGL ES or OpenCL on day one, the vendor RGX DDK is the only option and it drags its
   own locked userspace bundle with it. Pick one per image flavour; never install both.
2. **Camera stack** is in scope and is the single largest long-term cost (63k lines, private
   ioctl ABI, no media-controller graph, no upstream counterpart). Keep it isolated behind its own
   Kconfig menu in `drivers/media/platform/spacemit` so it can never break the rest of the tree,
   and budget for re-validating it at every merge window, not just every stable bump. Upstreaming
   the CSI-PHY and its bindings is the natural first contribution out of this work.
3. **Boot chain.** FSBL + U-Boot 2022.10ky stay as-is, so the DTB filename and the boot script
   must be updated in lockstep; `booti` must be given the new DTB rather than the FIT's own.
4. **OpenSBI version.** K1 support in newer kernels assumes recent OpenSBI (SBI PMU / IPI / HSM
   fixes). Pin a known-good OpenSBI in the image.
5. **SD card UHS.** The vendor host driver carried `ky,sdh-quirks`; upstream `sdhci-of-k1`
   currently runs the slot in high-speed mode. Test before/after; upstream fixes for the pad
   clock are known and small.
6. **RT.** `x1_rt_defconfig` implies PREEMPT_RT usage; RT is mainline in 7.3, so this becomes a
   config option, not a patchset.
7. **Do not resurrect** the drive-by core edits (TCP wmem, raid6, btrfs sysfs, target_core,
   wireless reg) — they are the most likely source of silent regressions and carry no board value.

## 8. Status — 18 Dec 2026

The plan above was written before the trees were compared. Two findings changed the shape of the
work, both in our favour.

**Upstream took the K1 board work during the 7.4 merge window.** Current `master` already carries
the cluster OPP tables, the CPU supplies `cpufreq-dt` needs, the ONIE TLV EEPROM layout that feeds
both Ethernet MAC addresses, the console baud rate, and node ordering for this exact board. So the
items the table above priced as new work (CPU frequency scaling, EEPROM MAC addresses) are a
straight backport, and the board file we start from is 454 lines of upstream, not the 386 lines
7.3.9 ships. Patch `0001` is that backport and disappears by itself at the next major stable bump.

**The vendor tree is not a fork to rebase, it is a second SoC description.** The whole delta
between the vendor branch and its own 6.6.63 base is one commit touching 3898 files, and it carries
`arch/riscv/boot/dts/ky/x1*.dtsi` and `drivers/{gpu,media,soc,sound,net}/ky/` alongside an
already-complete `spacemit/` tree. Almost every block therefore has two descriptions and two
drivers in the vendor tree, and only the `spacemit,*` one is upstream. That is why this is a
migration of individual blocks onto the in-tree drivers, block by block, and why the effort is
counted in port-days rather than rebase-days.

Patch numbers below are the current ones. The phase table records the state on `v7.3.9` as of
18 Dec; section 9 covers the move to `v7.4-rc7`, which dropped the sync patch and renumbered the
rest down by one.

| Phase | State |
| --- | --- |
| 0 harness | done: `v7.3.9` + `rv2_defconfig` builds `Image` and `spacemit/k1-orangepi-rv2.dtb` with gcc and with `LLVM=1` |
| 1 upstream parity | not started; needs the board, so nothing here is verified beyond compiling |
| 2 connectivity | in tree: Wi-Fi, BT, EEPROM MAC, cpufreq, thermal. Untested on hardware |
| 3 board DTS | done as patches `0001`–`0002`; the vendor's 1193 lines are not all relevant and the rest is deliberate |
| 4 display | done as `drivers/gpu/drm/spacemit`: pipeline, planes, command list, per-plane MMU, DSI host, HDMI. HDMI path enabled, DSI has no panel |
| 5 GPU | blocked, see below |
| 6 multimedia | JPU ported in tree as `spacemit,k1-jpeg`; V2D and the VeriSilicon codec get nodes but stay out of tree |
| 6b camera | stage 1 done: eight commits, CSI-2 PHY/CCIC/VI/ISP/CPP/sensor, nodes disabled |
| 6c EtherCAT | done as `modules/ethercat`: `ec_master`, `ec_generic`, `ec_x1` build against 7.3.9 with no warnings |
| — watchdog | done: `drivers/watchdog/spacemit_k1_wdt.c`, the one board-enabled vendor block with no upstream counterpart |
| — SoC | done: `spacemit-k1-reboot-mode` (enabled) and `spacemit-k1-socinfo` (needs an eFuse provider, so disabled) |
| 7 upstream | patches `0001` and `0002` are ready to send once the tree has been booted |

**Why the GPU node is still absent.** Four independent things must hold and none of them does yet:
the `spacemit,k1-gpu` binding and node are still on the lists; the APMU genpd driver the power
domain needs is 7.4-generation; `powervr` refuses BVNC `36.29.52.182` without `exp_hw_support`; and
`powervr/rogue_36.29.52.182_v1.fw` is not in linux-firmware. Adding a node that cannot probe buys
nothing, so `CONFIG_DRM_POWERVR` is set and the node waits. `drivers/pmdomain/spacemit` is still
absent from `master` as of today, which confirms the 7.4 estimate.

**The watchdog had no upstream counterpart and is now in tree.** `drivers/watchdog/x1_wdt.c`, 857
vendor lines, is enabled on this board and nothing in `drivers/watchdog` covers the block. The port
is 212 lines: a 16 bit counter at 256 Hz, an unlock pair in front of every register write, a timeout
range of one to 255 seconds, and one MPMU bit (`MPMU_APRR` bit 4) that releases the reset output —
without it a timeout is an event that resets nothing. Three vendor behaviours were left out on
purpose: its restart handler (this board reboots through the P1 PMIC), the in-kernel hrtimer feed
(the vendor board file disabled it anyway), and the reboot-command buffer for the bootloader (the
restart driver's job, no caller here). `include/soc/spacemit/k1-syscon.h` gained the APRR offset.

**The display pipeline is in tree and is the largest single port.** `drivers/gpu/drm/ky` is 15 471
lines over 26 files; the port is 8 299, of which 5 492 are vendor register headers carried over
unchanged. The pipeline, planes, command-list generator and per-plane MMU are a real port on the
standard helpers, with `drm_gem_shmem_helper` GEM, `drm_client_setup()` for the in-kernel clients,
component binding, and the two vendor hardcoded `ioremap()`s turned into named `reg`s. Dropped: the
writeback engine, `ky_gem.c` (the vendor's own allocator), the sysfs interface, the bootloader
hand-off, the DPTC driver, tracepoints, the LT8911EXB and LT9711 bridges, and the dynamic mclk and
bandwidth scaling. Only the HDMI path is enabled, which is what the vendor board file does.

Three things a reviewer will push on, in order of rework cost. The DSI host is not a `drm_bridge`
and the panel mode arrives through 17 vendor `spacemit,*` properties instead of `panel-timing` plus
`data-lanes`, which is the weakest part of the set. The HDMI transmitter hardcodes 10 bpp, carries a
hand-written EDID manufacturer-id quirk list, and retunes its TMDS clock with its own
`clk_set_rate()` dance instead of a real clock-driver relationship, which reads as board bring-up.
And the nodes describe no power domains or interconnect paths, because this tree has no binding for
them yet, and the MIPI-top and CIU windows are described by address rather than by function. Two
structural limits are worth recording before anyone spends time on them: the driver binds one
pipeline per display device, and getting to `Reviewed-by` needs a boot test, a bridge plus
`panel-dsi` conversion, and the vendor colour and scaler blobs replaced by `CTM` and `DEGAMMA_LUT`.
None of that is a rewrite.

**Multimedia split three ways.** The JPU is a small, self-contained JPEG encoder with no upstream
equivalent, so it is in tree as `spacemit,k1-jpeg`, a normal V4L2 M2M driver: GStreamer
`v4l2jpegenc` and `ffmpeg -c:v mjpeg` work with no SpacemiT library, and the vendor `libjpu`
`JDI_IOCTL_*` ABI is not carried. The 2D engine (`v2d`) is not a decoder at all — it is a
misc-device `write()` task ABI with dma-fences, and porting it means choosing between the DRM
copy/blend uAPI and a vendor module, so it is out of tree with its node described. The VeriSilicon
codec is 31 990 lines whose frontend is the private `mvx` API and whose firmware is `linlon-*.fwb`;
the upstream home is the stateless uAPI driver, which is a rewrite rather than a port, so it too is
described and disabled. The bit layouts of the JPEG encode path are reconstructed from the i.MX6
JPU and still need hardware.

**Camera is stage 1 only, deliberately.** The eight ported blocks compile and link against 7.3 and
every node is `status = "disabled"`. The vendor ISP and CPP halves are driven by a closed
`libisp`/`libcpp` provider in user space, so enabling the nodes today yields media entities no
application can drive. The board wires the pipeline to the CSI1 and CSI3 connectors with power-down
and reset on GPIOs 113/111 and 114/97; that is recorded in the board file as a comment so the first
person to bring a sensor up does not have to rediscover it.

**EtherCAT is a package, and its age is the risk, not the build.** The IgH master builds clean
against 7.3.9 after eight fixes, and the interface is `/dev/EtherCAT0` plus the ioctls of `master/
ioctl.h`, unchanged from IgH 1.6.1 through 1.6.14, so any 1.6.x `libethercat` works. Two findings
matter. The vendor copy dropped the four `EXPORT_SYMBOL()` lines at the end of `master/module.c`, so
`ecdev_offer()` was unexported: invisible while everything is `=y`, fatal for a loadable `ec_x1.ko`,
and restored. And pristine upstream 1.6.1 fails the same build with the same six errors while 1.6.14
compiles clean, with `master/module.c` and `devices/ecdev.h` identical between them — so the package
should be rebased onto 1.6.14 and left carrying only the DT probe, `ec_x1_emac.c`, one include path
and the build files. Upstream fixed four error-path bugs since 1.6.1 that a real bus will hit. The
lasting liability is `ec_x1_emac.c`: 1682 lines of vendor NIC driver no upstream fix will cover.

**Vendor blocks that need no parity work, with the reason.** `i2c3`, `i2c4`, `i2c6`, `i2c7`, `spi3`
and the goodix touchscreen are `status = "disabled"` in the vendor board file, so nothing to carry.
eFuse, IR, CAN, ADC and the RNG are not enabled on this board. `ky_lid.c` is dead code (no
`ky,x1-lid` node exists in any vendor DT; `gpio-keys` with `EV_SW`/`SW_LID` is the replacement),
`ky-rf/` is replaced by `mmc-pwrseq-simple` plus brcmfmac `host-wake` plus the `brcm,bcm43438-bt`
shutdown GPIO, `x1-dma-range.c` is an empty shell for `ky-dram-bus` nodes that do not exist
upstream, and `drivers/soc/ky/pm/` is a copy of the SBI SUSP code already in
`arch/riscv/kernel/suspend.c`.

**What is blocked behind the APMU power domains.** The AI core (`&rcpu`, `ky,x1-rproc` plus
`drivers/mailbox/ky`, 567 lines) needs `X1_PMU_AUD_PWR_DOMAIN`, and `ddr-bw/` needs DDRC counters.
Both wait for the same genpd series as the GPU. That series is also where the gaps that actually
affect suspend-to-RAM live: the vendor provider additionally does `pm_clk` consumer clock gating,
regulator gating through `vin-supply-names`, the `BUS` and `DUMMY` domains, sub-domains,
`GENPD_FLAG_ACTIVE_WAKEUP` for AUDIO, an APCR/AWUCRM syscore save-restore with hard-coded wake
sources, and the cpuidle QoS votes in `atomic_qos.c`. The posted v5 series covers the domains and
their power sequences and none of that, so S2R on a mainline kernel is not at parity yet; the seven
questions for SpacemiT are in `/tmp/opencode/report-soc.md`.

**What has not been done at all yet:** booting. Everything above is compile-and-inspect evidence.
The first boot of `Image` + `spacemit/k1-orangepi-rv2.dtb` through the vendor U-Boot is the next
real event, and it is the gate for sending `0001` and `0002` upstream. The rewritten GPIO reset
sequence in `ec_x1_emac.c` and the JPEG bit layouts are the two things to watch first with hardware
attached.

## 9. Moving the set onto 7.4 — 19 Dec 2026

The base moved to `v7.4-rc7` on branch `rv2-7.4`, and the set is 25 patches where it was 26. The
table above describes the work as it landed on 7.3.9; what follows is the delta of the move.

**One patch disappeared, as it was written it would.** `0001`, the sync of the K1 and RV2 board
files with what upstream took during the 7.4 merge window, cherry-picked empty onto the new base:
every one of those nine commits is in 7.4. The other 25 kept their content and moved down one
number, so the board description now starts at the upstream 454-line file rather than at a
backport of it.

**The flavor names a series, not a version.** `targets.json` says `"source": "rc-7.4"` and
`scripts/resolve.py` reads the newest entry of that series out of kernel.org's own release list:
the candidate while that is all there is, then 7.4, then 7.4.y. Nothing here is edited when the
release ships, and the patch set is never left behind a release it was written against. Two details
are not obvious from the code. kernel.org publishes no tarball for a candidate: the source URL its
release list gives is a cgit snapshot and kernel.org does not generate snapshots for this repository,
so that request answers 200 with an empty body. GitHub has an archive of the tag and was used at
first; it is the same path the two vendor flavors take, and it failed a release build on GitHub's
scraping limit, which it applies to a repository this size. The candidate's source is therefore the
git tree kernel.org itself names, fetched shallow, and the build checks the Makefile against the ref
so a wrong tag fails rather than builds the wrong kernel. And the version is written `7.4_rc7`, not
`7.4-rc7`, because an APK version has one hyphen only, for its revision, so the package installs as
`linux-uflinux-orangepi-rv2-7.4_rc7-r<revision>.apk`.

**Two 7.4 API changes the ports had to follow.** In DRM, `drm_crtc_funcs.reset` and
`drm_plane_funcs.reset` are gone: an object's initial state now comes from `atomic_create_state`,
so the pipeline's CRTC and plane code builds that state with
`__drm_atomic_helper_crtc_state_init()` and `__drm_atomic_helper_plane_state_init()` instead of
resetting one, and `drm_simple_encoder_init()` was removed, so the HDMI transmitter calls
`drm_encoder_init()` with its own `drm_encoder_funcs`. In V4L2, `v4l2_subdev_pad_ops.set_fmt` gained
a `const struct v4l2_subdev_client_info *` argument ahead of the state, which touches all eight
camera implementations and all seven call sites. Both fixes are folded into the commits that
introduce the files they fix, not stacked on top, so the history stays bisectable and the exported
patch set carries them. `drivers/gpu/drm/powervr` moved to `drivers/gpu/drm/imagination`, with the
symbol unchanged; its table of accepted cores is still three BVNCs and still refuses the K1's, so
the GPU stays node-less for the same three reasons as before.

**The defconfig regenerated rather than merged.** `rv2_defconfig` was rewritten with
`savedefconfig` on the new base instead of hand-merging lines. It is 332 lines and round-trips
clean. Two lines fell out and neither is a lost feature: `CONFIG_PHY_SPACEMIT_K1_USB2` grew
`default ARCH_SPACEMIT` upstream and `CONFIG_BLK_CGROUP` is now selected by something else the
configuration already enables, and both are still on in the built `.config`. `CONFIG_SPI_MXIC`
moved line because the base defconfig reordered its neighbours.

**How the move was checked.** `make ARCH=riscv LLVM=1 Image dtbs modules` builds clean with no
warnings, and `W=1` over `drivers/gpu/drm/spacemit` and `drivers/media/platform/spacemit` is silent.
The exported set applies to a pristine `v7.4-rc7` checkout in file-name order and reproduces the
branch tree exactly, compared by tree hash, which is the check `patches/orangepi-rv2/README.md`
documents. Neither the 7.3.9 nor the 7.4-rc7 build has been booted.

**The bindings, once validated, were wrong in six places.** `dt_binding_check` over the fifteen
schemas the set adds, and `dt-validate` over the six built K1 board trees against the processed
schema, are both clean now; they were not the first time they were run. Every one of the errors was
in a schema rather than a device tree, which is what a binding nobody has ever validated looks like:
`spacemit,k1-jpeg` named a meta-schema that does not exist; the ccic's `spacemit,csiphy` property
referenced a `phandle.yaml` file that has never existed, where the meta-schema wants
`types.yaml#/definitions/phandle`; three examples wrote `reg` in the two-cell form the K1 uses while
the example wrapper declares one cell, and two of them put `reg` on a single `endpoint@0`, which
`graph.yaml` does not allow; `spacemit,k1-dpu` set `minItems` above the length of its own `items`
list, which the items meta-schema rejects outright; and `spacemit,k1-cam-sensor` pinned
`clock-names` to `cam_mclk0`, a name only socket 0 uses, where the driver accepts `cam_mclk0`
through `cam_mclk2` and every board in the tree writes the number matching its `cell-index`. The
device trees were right in all six cases. The fixes are folded into the three commits that add the
schemas, so the set is still 25 patches. What this licenses is the documentation half of a camera
submission; the code half still waits on a board that has been booted, because a binding review will
ask what the driver does with the property.

## 10. What a graphical desktop needs — 19 Dec 2026

A flavor that is meant to run a desktop has to carry more than the board's own drivers, and a
vendor-derived config does not do that on its own: the vendor config was built for a phone-style
image with a Android userspace. Two audits decided what to add, both of them mechanical rather than
impressionistic.

**Every enabled node has a driver.** The built `k1-orangepi-rv2.dtb` was decompiled, and each
enabled node's first compatible string was looked up in the tree's `of_device_id` tables, then
checked against the objects the build actually produced. Ninety-two nodes carry a compatible; all
of them have a built driver, except the CLINT node, which is correct: the timer comes from
`RISCV_TIMER` through the SBI, and `timer-clint` would fight it. The two entries with no driver are
USB hub devices the USB core drives generically. This is the check that says the display pipeline,
the ES8323 card, the SDIO Wi-Fi, the two EMACs and the sensors will all bind.

**The config is not behind the config the same desktop runs on elsewhere.** The reference was the
generic configuration the distribution's own desktop packages are installed against, diffed symbol
by symbol, keeping only what a desktop touches rather than everything an x86_64 kernel carries.
What was missing fell into seven groups, and `rv2_defconfig` now carries all of them: removable
media and images (FUSE, SquashFS, UDF, exFAT, NTFS-3, CIFS, dm-crypt, dm-verity, the UTF-8 NLS
table, which automounting asks for by name); input (`hidraw`, the multitouch, Apple and Wacom HID
drivers); display buffers (the system and CMA dma-buf heaps, and a 128 MiB CMA area, since a 4K
scanout buffer is 33 MB on its own and 64 MB cannot hold double buffering next to a codec buffer);
the ALSA sequencer and OSS emulation; USB webcams, which needed the camera and USB media menus
opened; the Bluetooth profiles a desktop uses, RFCOMM for headsets, BNEP for tethering and HIDP for
a keyboard or mouse, since the flavor already had the UART transport the AP6256 needs but no L2CAP
client above it; and nftables, WireGuard, BPF JIT and fanotify. USB serial adapters and printers
came along, because on a board those are how you get in when nothing else works. Everything added
is a module except the symbols that have to be built in, so the resident footprint is where it was.

**What a desktop still does not get here.** Audio is the 3.5 mm jack: the display port has no
audio path. The vendor tree carries one — `sound/soc/ky/ky-snd-sspa.c`, an ASoC platform driver for
the HDMI audio block at `0xc0883900`, with a card driver of its own and a dummy codec — but its own
board description leaves it `disabled`, so it is a driver that has never been heard from, not a
feature the port dropped; carrying it would mean porting three vendor files and a second
`simple-audio-card` for a path no one has run. 3D is Mesa's software rasteriser, because the GPU has
no node. The camera nodes stay disabled. Suspend-to-RAM is not at parity. And none of this has been
observed on a board: the audits say the drivers will bind, not that they work.

## 11. The release — 19 Dec 2026

Release `kernels-b93adad18159c9924249e5c6` carries `linux-uflinux-orangepi-rv2-7.4_rc7-r72.apk` and
`linux-uflinux-orangepi-rv2-modules-7.4_rc7-r72.apk`, the first mainline kernel this board ships: the
previous release had the vendor recipe's `6.6.63`. All nine flavors built, `build` and both
`coexist` jobs passed, and the release is not a draft.

Two things about that build are worth knowing before trusting a local check in its place. It is a
clang build, so `scripts/build.py` switches it to distributed ThinLTO (`LTO_CLANG_THIN_DIST`, with
`LTO_CLANG_THIN` as the fallback) and Alpine's clang 23.1.6 at `-O3`; a local gcc build forces
`LTO_NONE` and so does not exercise the path the release ships. And the flavor's out-of-tree EtherCAT
package is installed through the kernel's own `modules_install` rules after the in-tree modules, which
is why its log ends with a `depmod` complaint about a `vmlinuz` that is written a moment later: the
dependency files it writes do list all 304 modules, including the three EtherCAT ones.

What was checked against the published artifact rather than the branch: the staged tree holds
`vmlinuz-uflinux-orangepi-rv2`, the matching config and System map, the signing certificate, the whole
riscv64 device-tree set including `spacemit/k1-orangepi-rv2.dtb`, 304 zstd-compressed modules and a
`modules.dep` covering every one of them; the config in the package is the one the desktop audit
decided, with the display driver, PowerVR, the input drivers, USB audio, the sequencer and OSS
emulation, the codec and simple-audio cards, CMA at 128 MiB, UDF, exFAT, CIFS and WireGuard all
present; and the release's own `build-orangepi-rv2.json` records version `7.4_rc7`, source
`v7.4-rc7`, and a sha256 for each of the 25 patches that matches the file in this repository.

What has not been checked is the board itself. Nothing has been booted on either 7.3.9 or 7.4-rc7, so
every claim here is that the driver will bind, not that the display lights up. An installation from
before this release also has to have its `FDT` line in `/boot/extlinux/extlinux.conf` pointed at
`dtbs/spacemit/k1-orangepi-rv2.dtb` before the upgrade, or the boot loader will ask for a device tree
the new package no longer carries.
