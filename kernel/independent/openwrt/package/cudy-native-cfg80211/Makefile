include $(TOPDIR)/rules.mk
include $(INCLUDE_DIR)/kernel.mk

PKG_NAME:=cudy-native-cfg80211
PKG_RELEASE:=1
PKG_LICENSE:=GPL-2.0-only
PKG_BUILD_DIR:=$(KERNEL_BUILD_DIR)/cudy-native-cfg80211

include $(INCLUDE_DIR)/package.mk

define KernelPackage/cudy-native-cfg80211
  SUBMENU:=Wireless Drivers
  TITLE:=Native Linux cfg80211 for the Cudy Broadcom shim
  DEPENDS:=@TARGET_bcm6764 +iw +cudy-signed-regdb +kmod-crypto-sha256
  KCONFIG:=CONFIG_WIRELESS=y CONFIG_CFG80211=m
  FILES:=$(LINUX_DIR)/net/wireless/cfg80211.ko
endef

define Build/Prepare
endef

define Build/Configure
endef

define Build/Compile
endef

$(eval $(call KernelPackage,cudy-native-cfg80211))
