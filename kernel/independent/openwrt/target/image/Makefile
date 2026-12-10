include $(TOPDIR)/rules.mk
include $(INCLUDE_DIR)/image.mk

define Build/cudy-fit
	$(TOPDIR)/scripts/mkits.sh -A arm -C lzma -H sha256 \
		-a 0x00108000 -e 0x00108000 -v $(LINUX_VERSION) \
		-D 'Cudy WR3600 V1 OpenWrt RAM test' -c conf_cudy_r77 \
		-k $@ -d $(DTS_DIR)/broadcom/bcm96764-cudy.dtb -o $@.its
	PATH=$(LINUX_DIR)/scripts/dtc:$(PATH) mkimage -f $@.its $@.new
	mv $@.new $@
endef

define Device/cudy_wr3600-v1
  DEVICE_VENDOR := Cudy
  DEVICE_MODEL := WR3600
  DEVICE_VARIANT := V1 RAM test
  DEVICE_DTS := broadcom/bcm96764-cudy
  SUPPORTED_DEVICES := cudy,wr3600-v1
  KERNEL_NAME := Image
  KERNEL := kernel-bin | lzma | cudy-fit
  KERNEL_INITRAMFS := kernel-bin | lzma | cudy-fit
  KERNEL_SUFFIX := .itb
  KERNEL_INITRAMFS_SUFFIX := .itb
  IMAGES :=
  DEVICE_PACKAGES := kmod-cudy-ethernet
endef
TARGET_DEVICES += cudy_wr3600-v1

$(eval $(call BuildImage))
