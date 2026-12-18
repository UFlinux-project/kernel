# SPDX-License-Identifier: GPL-2.0
#
# Wrapper for building this package out of tree.
#
# The build rules themselves are in Kbuild.  This Makefile only forwards to
# a kernel build directory, so it is equivalent to calling kbuild directly:
#
#	make -C /lib/modules/$(uname -r)/build M=$(pwd) modules
#
# Examples:
#	make					# against the running kernel
#	make KERNEL_SRC=/lib/modules/6.6.0-build/build
#	make LLVM=1				# clang, same as the UFlinux kernels
#	make CONFIG_EC_X1_EMAC=n		# skip the K1 EMAC device driver
#	make INSTALL_MOD_PATH=/tmp/stage modules_install

KERNEL_SRC ?= /lib/modules/$(shell uname -r)/build

ifeq ($(wildcard $(KERNEL_SRC)/Makefile),)
$(error KERNEL_SRC="$(KERNEL_SRC)" is not a kernel build directory; \
        install the matching kernel development package or pass KERNEL_SRC=...)
endif

.PHONY: all modules clean install
all: modules

modules:
	$(MAKE) -C $(KERNEL_SRC) M=$(CURDIR) modules

clean:
	$(MAKE) -C $(KERNEL_SRC) M=$(CURDIR) clean

# Only meaningful after the modules were built for the running kernel, which
# is what kbuild installs into by default.
install: modules
	$(MAKE) -C $(KERNEL_SRC) M=$(CURDIR) modules_install
