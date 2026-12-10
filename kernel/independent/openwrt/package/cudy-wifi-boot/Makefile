include $(TOPDIR)/rules.mk

PKG_NAME:=cudy-wifi-boot
PKG_RELEASE:=17
PKG_LICENSE:=GPL-2.0-only

include $(INCLUDE_DIR)/package.mk

define Package/cudy-wifi-boot
  SECTION:=net
  CATEGORY:=Network
  TITLE:=Experimental WR3600 Wi-Fi once-per-boot startup
  DEPENDS:=@TARGET_bcm6764 +kmod-cudy-wifi-vendor +cudy-wifi-tools +hostapd-utils +iw +luci-base +rpcd-mod-iwinfo \
	+@DRIVER_11AC_SUPPORT +@DRIVER_11AX_SUPPORT
endef

define Package/cudy-wifi-boot/conffiles
/etc/config/cudy_wifi_boot
endef

define Build/Compile
endef

define Package/cudy-wifi-boot/install
	$(INSTALL_DIR) $(1)/etc/init.d $(1)/etc/config $(1)/usr/sbin $(1)/usr/libexec
	$(INSTALL_BIN) ./files/cudy-wifi-boot.init $(1)/etc/init.d/cudy-wifi-boot
	$(INSTALL_BIN) ./files/cudy-wifi-boot $(1)/usr/sbin/
	$(INSTALL_DATA) ./files/cudy-wifi-security $(1)/usr/libexec/
	$(INSTALL_CONF) ./files/cudy_wifi_boot $(1)/etc/config/
endef

$(eval $(call BuildPackage,cudy-wifi-boot))
