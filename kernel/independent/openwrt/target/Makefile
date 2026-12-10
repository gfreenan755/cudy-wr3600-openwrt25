include $(TOPDIR)/rules.mk

ARCH:=arm
BOARD:=bcm6764
BOARDNAME:=Broadcom BCM6764 (Cudy WR3600 V1)
SUBTARGETS:=generic
FEATURES:=fpu ramdisk
KERNEL_PATCHVER:=6.6
KERNELNAME:=Image dtbs

include $(INCLUDE_DIR)/target.mk

DEFAULT_PACKAGES += kmod-cudy-ethernet

define Target/Description
  Cudy WR3600 V1/R77 independent RAM-boot test target.
endef

$(eval $(call BuildTarget))
