include $(TOPDIR)/rules.mk
include $(INCLUDE_DIR)/kernel.mk

PKG_NAME:=cudy-ethernet
PKG_RELEASE:=4
PKG_LICENSE:=GPL-2.0-only
PKG_BUILD_DIR:=$(KERNEL_BUILD_DIR)/cudy-ethernet

include $(INCLUDE_DIR)/package.mk

define KernelPackage/cudy-ethernet
  SUBMENU:=Network Devices
  TITLE:=Cudy WR3600 V1 BCM6764 Ethernet and front-panel LEDs
  DEPENDS:=@TARGET_bcm6764
  FILES:=$(PKG_BUILD_DIR)/enet6764.ko $(PKG_BUILD_DIR)/serdes6764.ko $(PKG_BUILD_DIR)/extsw6764.ko $(PKG_BUILD_DIR)/leds-bca-cled.ko
endef

# ModuleAutoLoad sorts module names; this board requires SerDes before extsw.
define KernelPackage/cudy-ethernet/install
	$(INSTALL_DIR) $(1)/etc/modules.d $(1)/etc/modules-boot.d
	printf '%s\n' \
		'enet6764 split=1 tag_fmt=1 wan_port=0 serdes_port=5' \
		'serdes6764 cores=1' \
		'extsw6764 reset_gpio=24 reset_active_low=1 ext_sw_sgmii=6' \
		'leds-bca-cled' \
		> $(1)/etc/modules.d/15-cudy-ethernet
	$(LN) ../modules.d/15-cudy-ethernet $(1)/etc/modules-boot.d/15-cudy-ethernet
endef

define Build/Prepare
	$(INSTALL_DIR) $(PKG_BUILD_DIR)
	$(CP) ./src/. $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(KERNEL_MAKE) M=$(PKG_BUILD_DIR) ENET66B_STANDALONE_MDIO=0 modules
endef

$(eval $(call KernelPackage,cudy-ethernet))
