include $(TOPDIR)/rules.mk
include $(INCLUDE_DIR)/image.mk

# The kernel supports plain XZ without an ARM BCJ decoder.
ifeq ($(CONFIG_SQUASHFS_XZ),y)
  SQUASHFSCOMP := xz $(LZMA_XZ_OPTIONS)
endif

define Build/cudy-installed-fit
	$(TOPDIR)/scripts/mkits.sh -A arm -C lzma -H sha256 \
		-a 0x00108000 -e 0x00108000 -v $(LINUX_VERSION) \
		-D 'Cudy WR3600 V1/R77 installed OpenWrt' -c conf_lx_96764SV1 \
		-k $@ -d $(DTS_DIR)/broadcom/bcm96764-cudy.dtb -o $@.its
	PATH=$(LINUX_DIR)/scripts/dtc:$(PATH) mkimage -f $@.its $@.new
	mv $@.new $@
endef

define Device/cudy_wr3600-v1
  DEVICE_VENDOR := Cudy
  DEVICE_MODEL := WR3600
  DEVICE_VARIANT := V1/R77
  DEVICE_DTS := broadcom/bcm96764-cudy
  SUPPORTED_DEVICES := cudy,wr3600-v1
  KERNEL_NAME := Image
  KERNEL := kernel-bin | lzma | cudy-installed-fit
  KERNEL_INSTALL := 1
  KERNEL_SUFFIX := -kernel.itb
  IMAGES := rootfs.squashfs
  IMAGE/rootfs.squashfs := append-rootfs
  DEVICE_PACKAGES := kmod-cudy-ethernet
endef
TARGET_DEVICES += cudy_wr3600-v1

$(eval $(call BuildImage))
