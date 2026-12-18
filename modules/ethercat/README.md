# EtherCAT master and native device drivers

Out-of-tree kernel module package containing the **IgH EtherCAT Master 1.6.1**
(`ec_master.ko`), the **generic Ethernet device driver** (`ec_generic.ko`) and
the **SpacemiT X1 EMAC native device driver** (`ec_x1.ko`).

The sources were copied verbatim out of the Kylin/Orange Pi vendor kernel
(`orange-pi-6.6-ky`, `drivers/net/ethercat/`) and ported forward to Linux 7.3.
Compare the first commit with the ones that follow it to see exactly what was
changed and why.

## Why out of tree

Upstream IgH does not ship a kernel module for a released mainline kernel: the
master is built with autoconf against a specific kernel version, and every
release chases API changes in the kernels it supports. The Kylin tree carries
it as an `obj-y` fragment of `drivers/net/`, which means the whole master has
to be re-carried on every kernel bump - exactly what this repository decided
not to do for the rest of the vendor's `drivers/` delta.

Keeping it in `kernel/modules/` instead means:

* the kernel tree stays pristine mainline 7.3.9, so `git status` in the kernel
  checkout is always clean and the kernel can be re-based without a merge;
* the EtherCAT stack is versioned and built independently of the kernel
  release it is loaded into;
* the vendor's device driver for the X1 EMAC, which will never be upstream,
  lives next to the master it was written for rather than in `drivers/net/`.

## Layout

| Path | Contents |
|---|---|
| `Kbuild` | the whole build description: which objects, which include paths, which options |
| `Makefile` | wrapper that forwards to a kernel build directory |
| `Kconfig` | `ETHERCAT` menu, kept for an in-tree build (see below) |
| `include/` | `ecrt.h` (the realtime user API), `globals.h`, `config.h` |
| `master/` | the master core, `ec_master.ko` |
| `device/` | `ec_generic.ko`, `ec_x1.ko`, and `ecdev.h`, the device-driver API |

## Building

Against a configured kernel build directory (the one shipped in the image's
`linux-headers` package, or your own build tree):

    make -C /lib/modules/$(uname -r)/build M=$PWD modules

For a cross build, name the tree and the toolchain explicitly, as the build
scripts do here:

    make -C /tmp/opencode/wt-ec O=/tmp/opencode/obj-ec M=$PWD \
         ARCH=riscv LLVM=1 LLVM_IAS=1 modules

which produces `master/ec_master.ko`, `device/ec_generic.ko` and
`device/ec_x1.ko` next to their sources. Pass `KERNEL_SRC=<dir>` instead of
`-C <dir>` if you prefer. Objects are left beside the sources; `.gitignore`
covers them.

The three module options are not in the kernel configuration of an external
build, so `Kbuild` defaults them to `m` and normalises `y` to `m`. To skip one,
pass it explicitly: `CONFIG_EC_GENERIC=n`.

To build it back into a kernel instead, put the directory at
`drivers/net/ethercat/`, `source drivers/net/ethercat/Kconfig` from
`drivers/net/Kconfig`, and enable `CONFIG_ETHERCAT`, `CONFIG_EC_MASTER`,
`CONFIG_EC_GENERIC` and `CONFIG_EC_X1_EMAC`. `Kbuild` is valid as the kbuild
file of that directory too, so nothing else has to change. The option names are
the vendor's, unchanged.

## Loading

`ec_master.ko` first; the device drivers take their symbols from it, so
`modprobe` on either of the two pulls in the master by itself:

    modprobe ec_x1          # or ec_generic

`ec_master.ko` takes no module parameters any more: the vendor replaced
upstream's `main_device=00:11:22:33:44:55[,mac...]` parameters with a
device-tree probe, so the master binds to the platform device compatible
`igh,x1-ec-master` and reads the MAC addresses of its main and backup ports
from `ec-main-eth` / `ec-backup-eth` phandles in that node, together with the
optional `run-on-cpu` and `debug-level` properties that replace the module
parameters of the same name. `ec_x1.ko` binds to
the compatible `ky,x1-ec-emac` and offers that interface to the master with
`ecdev_offer()`. `ec_generic.ko` takes the first Ethernet interface it finds
and is what to load on a board with a driver the master does not own; it is the
module upstream calls `ec_generic`, and it is the one to use with e.g. an
`stmmac` or `r8169` port.

The device node is created by the module itself (`/dev/EtherCAT0`, class
`EtherCAT`); check it with the IgH command-line tool:

    ethercat master          # reads /dev/EtherCAT0 via ioctl

## User space

The application-facing API is `include/ecrt.h`, the header upstream IgH installs
as `ecrt.h`: applications link against IgH's `libethercat` and call `ecrt_*`
(`ecrt_request_master()`, `ecrt_master_application_time()`,
`ecrt_domain_reg_pdo_entry_list()`, ...). The library opens `/dev/EtherCAT0` and
turns those calls into the ioctls defined in `master/ioctl.h` - type `0xa4`,
`EC_IOCTL_VERSION_MAGIC` 37, with the periodic cycle driven from the application
thread by `EC_IOCTL_APP_TIME`, `EC_IOCTL_SEND`/`EC_IOCTL_RECEIVE` and
`EC_IOCTL_DOMAIN_PROCESS`. The userspace is not part of this package; build it
from any IgH 1.6.x release, because `master/ioctl.h` is identical from 1.6.1 to
1.6.14 and the magic is 37 throughout. The master's own kernel thread is a plain
kthread (the RTDM/Xenomai front end is configured off in `include/config.h`), so
periodic performance depends on the application thread's scheduling, as it does
with any IgH 1.6 setup.

`include/config.h` enables `EC_EOE`, so the master registers one netdev per Escat
slave with an EoE mailbox, named `eoe0s<position>` (or `eoe0a<alias>` once
configured), for IP-over-EtherCAT; `EC_RT_SYSLOG` routes the master's runtime
messages to the kernel log.

There is **no `/proc` interface**: unlike some vendor EtherCAT stacks, this one
exposes itself only through `/dev/EtherCAT0` and the ioctls in `ecrt.h`. Use
the `ethercat` CLI (`ethercat master`, `ethercat slaves`, `ethercat pdos`)
rather than looking for files under `/proc`.

## What 7.3 required

Compiling the vendor copy as-is against 7.3.9 with `LLVM=1` fails with eight
errors and two warnings, all of them in the table below. Nothing else in the
package needed a change to build: the master core, the state machines, the
ioctl layer and the EoE path are unchanged from IgH 1.6.1 and compile as they
are.

| Change in the kernel | Where it bit | Fix |
|---|---|---|
| `strncpy()` is no longer declared by `<linux/string.h>`; the kernel removed it in favour of the bounded helpers | `master/ioctl.c`, `master/master.c`, `master/slave_config.c`, `master/fsm_foe.c`, `device/ec_generic.c` | `strscpy_pad()` where the destination is a fixed-size field copied to user space; a bounded `memcpy()` plus an explicit terminator in `fsm_foe.c`, where the source is a FoE error string that is not terminated on the wire and the old code could leave the local buffer unterminated |
| `kernel_bind()` takes `struct sockaddr_unsized *` | `device/ec_generic.c` | cast corrected |
| Legacy integer GPIO API removed: `<linux/of_gpio.h>`, `of_get_named_gpio()`, `gpio_request()`, `gpio_direction_output()`, `gpio_set_value()` | `device/ec_x1_emac.c`, `emac_mii_reset()` | `devm_gpiod_get_index_optional()` + `gpiod_*_raw()`; raw accessors because the driver derives the polarity from its own `emac,reset-active-low` property, and the `devm_` request also fixes a leak of both lines on unbind |
| `platform_driver::remove` returns `void` | `master/module.c`, `device/ec_x1_emac.c` | both remove callbacks made `void` |
| `enum` constant `0` passed where a pointer is wanted | `master/fsm_slave_config.c` | pass `NULL`, as the three neighbouring calls already do; clang warns (`-Wnon-literal-null-conversion`), upstream IgH still has this |
| `-Wmissing-prototypes` | `device/ec_x1_emac.c` | prototype for `emac_ec_poll()` in the driver's header |

The rest of the diff is the removal of `LINUX_VERSION_CODE` branches whose old
side cannot compile against any kernel this package is built for, so that the
sources say what they actually do rather than what they might do on a kernel
from 2014. The new side was already taken, so these did not block the build:
`rt_mutex_lock_interruptible()` (one argument since 3.17),
`sched_set_attr()`/`sched_set_normal()` (5.9), `alloc_netdev()`'s
`NET_NAME_UNKNOWN` (3.17), `eth_hw_addr_set()` (5.15), `sock_create_kern()`'s
netns argument (4.2), the `CONFIG_SUSE_KERNEL`/`SUSE_VERSION` tests, the four
branches picking the page fault handler and `class_create()`'s release argument
in `master/cdev.c`, `master/module.c`, `master/rt_locks.h`, `master/master.c`,
`master/ioctl.c`, `master/ethernet.c` and `device/ec_generic.c`.

The two `#include` paths that are wrong in the vendor copy
(`master/debug.h` asks for `../devices/ecdev.h`, `master/rtdm_details.h` for
`../config.h`; both are correct in upstream IgH's layout, where the device
drivers live in `devices/` and `config.h` is generated at the top level, and
were carried over unchanged by the relocation) are handled by the include paths
in `Kbuild`. Both files are only reachable from the RTDM and debug interfaces,
which are configured off, so this is latent rather than broken.

## One thing that was the vendor's fault, not the kernel's

`ec_generic.ko` and `ec_x1.ko` did not link even after the port:

    ERROR: modpost: device/ec_generic.ko: symbol 'ecdev_offer' undefined!

Upstream IgH exports `ecdev_offer()`, `ecrt_request_master()`,
`ecrt_release_master()` and `ecrt_version_magic()` at the end of
`master/module.c`, which is what lets the device drivers - separate modules
there as well - register themselves with the master. The vendor's device-tree
patch rewrote that part of the file and dropped the four `EXPORT_SYMBOL()`
lines. The loss is invisible while everything is built into the kernel (`=y`,
which is what `Kconfig`'s `menuconfig ETHERCAT` / `default y` points at),
because the references then resolve at vmlinux link time; it becomes fatal the
moment a device driver is a loadable module. Restoring the four lines from
upstream is what makes `ec_x1.ko` and `ec_generic.ko` link at all.

## Not built

`master/debug.c`, `master/doxygen.c`, `master/rtdm.c`, `master/rtdm-ioctl.c` and
`master/rtdm_xenomai_v3.c` are kept in the directory but are not in the object
list. The vendor's `Kbuild` left them out too: they are the debug interface and
the Xenomai/RTDM front end, which `include/config.h` configures off
(`EC_DEBUG_IF` and `EC_RTDM` are undefined) and which would need a Xenomai
installation to build at all.

## State

Built against Linux 7.3.9, `ARCH=riscv LLVM=1 LLVM_IAS=1`, clean tree, no
warnings:

| Module | Size | Depends |
|---|---|---|
| `master/ec_master.ko` | 660 K | - |
| `device/ec_generic.ko` | 15 K | `ec_master` |
| `device/ec_x1.ko` | 38 K | `ec_master` |

The port is a build port: the master's behaviour on the bus is the vendor's,
unchanged, and nothing here has been run against EtherCAT hardware on 7.3 yet.
The first thing to watch on a board with a slave attached is the reset sequence
in `emac_mii_reset()`, which had to move off the removed legacy GPIO API.

Two things are worth doing before this is trusted on a bus. Pristine upstream
IgH 1.6.1 fails the same build with the same errors this package fixed, while
1.6.14 compiles clean, and `master/module.c` and `devices/ecdev.h` are identical
between the two — so rebasing onto 1.6.14 is mechanical and would leave this
package carrying only the device-tree probe, `ec_x1_emac.c`, one include path and
the build files. Upstream fixed four error-path bugs since 1.6.1 (segmented SDO
downloads continuing in the wrong state machine state, VoE error handling, EoE
cleanup, datagram re-ordering) that a real bus will hit.

## How the flavor builds it

`orangepi-rv2-mainline` lists this directory under `external_modules`, so the
build script copies it into the kernel copy it has already made, builds it with
`M=` against the object tree, and installs it with the kernel's own
`modules_install` rules into `kernel/drivers/net/ethercat`. The modules are
therefore stripped, signed with the flavor's key, compressed and packaged like an
in-tree driver, and the tree is cleaned afterwards so the published source archive
holds no build artifacts.

By hand, against a configured object tree:

```bash
make -C <kernel> O=<obj> ARCH=riscv LLVM=1 LLVM_IAS=1 \
     M=<kernel>/modules/ethercat modules
```

There is no `/proc` interface: the control path is `/dev/EtherCAT0` and the ioctls
of `master/ioctl.h`, unchanged in type and magic from IgH 1.6.1 through 1.6.14, so
userspace is IgH's `libethercat` and `ethercat` CLI from any 1.6.x release.
