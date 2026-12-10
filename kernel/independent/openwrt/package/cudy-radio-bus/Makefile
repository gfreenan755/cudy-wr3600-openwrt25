include $(TOPDIR)/rules.mk
include $(INCLUDE_DIR)/kernel.mk

PKG_NAME:=cudy-radio-bus
PKG_RELEASE:=1
PKG_LICENSE:=GPL-2.0-only
PKG_BUILD_DIR:=$(KERNEL_BUILD_DIR)/cudy-radio-bus

include $(INCLUDE_DIR)/package.mk

radio_src:=$(PKG_BUILD_DIR)/vpcie66

define KernelPackage/cudy-radio-bus
  SUBMENU:=Wireless Drivers
  TITLE:=Manual BCM6764 radio bus diagnostic
  DEPENDS:=@TARGET_bcm6764 @LINUX_6_12 +kmod-cudy-ethernet
  KCONFIG:=CONFIG_PCI=y CONFIG_PCI_DOMAINS=y CONFIG_PCI_DOMAINS_GENERIC=y CONFIG_PCI_MSI=y
  FILES:=$(radio_src)/vpcie66.ko $(radio_src)/h30_irqgate.ko $(radio_src)/h30_ubus_all.ko
endef

define Build/Prepare
	$(INSTALL_DIR) $(PKG_BUILD_DIR)
	$(CP) ./src/. $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(KERNEL_MAKE) M=$(radio_src) \
		KBUILD_EXTRA_SYMBOLS="$(KERNEL_BUILD_DIR)/symvers/cudy-ethernet.symvers" modules
endef

$(eval $(call KernelPackage,cudy-radio-bus))
