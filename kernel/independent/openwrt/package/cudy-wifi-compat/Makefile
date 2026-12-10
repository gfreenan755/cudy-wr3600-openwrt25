include $(TOPDIR)/rules.mk
include $(INCLUDE_DIR)/kernel.mk

PKG_NAME:=cudy-wifi-compat
PKG_RELEASE:=3
PKG_LICENSE:=GPL-2.0-only
PKG_BUILD_DIR:=$(KERNEL_BUILD_DIR)/cudy-wifi-compat

include $(INCLUDE_DIR)/package.mk

ifeq ($(CONFIG_LINUX_6_12),y)
  radio_dep:=+kmod-cudy-radio-bus
  radio_files:=
  # The vendor symbol wrappers intentionally use the legacy declarations.
  shim_cflags:=CFLAGS_MODULE="-Wno-missing-prototypes -Wno-missing-declarations"
else
  radio_dep:=+@DRIVER_11AC_SUPPORT
  radio_files:=$(PKG_BUILD_DIR)/port66/vpcie66/vpcie66.ko \
	$(PKG_BUILD_DIR)/port66/vpcie66/wlprobe66.ko \
	$(PKG_BUILD_DIR)/port66/shim66/h30_ubus_all.ko \
	$(PKG_BUILD_DIR)/port66/shim66/h30_irqgate.ko
endif

define KernelPackage/cudy-wifi-compat
  SUBMENU:=Wireless Drivers
  TITLE:=Experimental Cudy WR3600 Broadcom compatibility modules
  DEPENDS:=@TARGET_bcm6764 +kmod-cudy-ethernet +kmod-cudy-native-cfg80211 $(radio_dep)
  KCONFIG:=CONFIG_PCI=y CONFIG_PCI_DOMAINS=y CONFIG_PCI_DOMAINS_GENERIC=y \
	CONFIG_PCI_MSI=y CONFIG_NET_SWITCHDEV=y CONFIG_MODULE_FORCE_LOAD=y
  FILES:=$(PKG_BUILD_DIR)/bsp-6.6/compat/bcm_shim.ko \
	$(radio_files) \
	$(PKG_BUILD_DIR)/port66/shim66/h30_rx_snapshot.ko \
	$(PKG_BUILD_DIR)/port66/shim66/h30_bpm_live.ko
endef

ifneq ($(CONFIG_LINUX_6_12),y)
define Build/Compile/Vpcie
	$(KERNEL_MAKE) M=$(PKG_BUILD_DIR)/port66/vpcie66 \
		KBUILD_EXTRA_SYMBOLS="$(KERNEL_BUILD_DIR)/symvers/cudy-ethernet.symvers" modules
endef
endif

define Build/Prepare
	$(INSTALL_DIR) $(PKG_BUILD_DIR)
	$(CP) ./src/. $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(KERNEL_MAKE) M=$(PKG_BUILD_DIR)/probes wifi_layout.o
	$(TARGET_CROSS)objcopy --dump-section .rodata.cudy_wifi_layout=$(PKG_BUILD_DIR)/native-layout.bin $(PKG_BUILD_DIR)/probes/wifi_layout.o
	python3 $(CURDIR)/native_abi.py $(PKG_BUILD_DIR)/native-layout.bin $(PKG_BUILD_DIR)/native-layout.json $(PKG_BUILD_DIR)/native-abi.h
	$(KERNEL_MAKE) M=$(PKG_BUILD_DIR)/bsp-6.6/compat $(shim_cflags) BCM_SHIM_NATIVE_ABI_HEADER=$(PKG_BUILD_DIR)/native-abi.h modules
	$(Build/Compile/Vpcie)
	$(KERNEL_MAKE) M=$(PKG_BUILD_DIR)/port66/shim66 \
		KBUILD_EXTRA_SYMBOLS="$(PKG_BUILD_DIR)/bsp-6.6/compat/Module.symvers $(KERNEL_BUILD_DIR)/symvers/cudy-ethernet.symvers" modules
endef

define KernelPackage/cudy-wifi-compat/install
	$(INSTALL_DIR) $(1)/usr/sbin $(1)/usr/share/cudy-wifi $(1)/etc
	$(INSTALL_BIN) ./files/cudy-wifi-stage $(1)/usr/sbin/
	$(INSTALL_DATA) $(PKG_BUILD_DIR)/native-layout.json $(1)/usr/share/cudy-wifi/
	$(INSTALL_CONF) ./files/cudy-wifi-board $(1)/etc/cudy-wifi-board
endef

# No AUTOLOAD: radio power-up and proprietary modules require a staged test.
$(eval $(call KernelPackage,cudy-wifi-compat))
