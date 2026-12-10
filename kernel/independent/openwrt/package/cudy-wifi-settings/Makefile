include $(TOPDIR)/rules.mk

PKG_NAME:=cudy-wifi-settings
PKG_RELEASE:=16
PKG_LICENSE:=GPL-2.0-only

include $(INCLUDE_DIR)/package.mk

define Package/cudy-wifi-settings
  SECTION:=net
  CATEGORY:=Network
  TITLE:=WR3600 Wi-Fi settings and live apply
  DEPENDS:=@TARGET_bcm6764 +cudy-wifi-boot +libuci +libjson-c +libmbedtls +rpcd +luci-base
endef

define Build/Prepare
	mkdir -p $(PKG_BUILD_DIR)
	$(CP) ./src/* $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(TARGET_CC) $(TARGET_CFLAGS) -std=c11 -Wall -Wextra -Werror \
		$(TARGET_LDFLAGS) -o $(PKG_BUILD_DIR)/cudy-wifi-settings \
		$(PKG_BUILD_DIR)/settings.c -luci -ljson-c -lmbedcrypto
endef

define Package/cudy-wifi-settings/install
	$(INSTALL_DIR) $(1)/etc/uci-defaults $(1)/usr/libexec/rpcd $(1)/usr/share/rpcd/acl.d $(1)/usr/share/luci/menu.d \
		$(1)/www/luci-static/resources/view/network
	$(INSTALL_BIN) ./files/99-cudy-wifi-settings-v8 $(1)/etc/uci-defaults/
	$(INSTALL_BIN) ./files/cudy-wifi-apply $(1)/usr/libexec/
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/cudy-wifi-settings $(1)/usr/libexec/rpcd/
	$(INSTALL_DATA) ./files/acl.json $(1)/usr/share/rpcd/acl.d/cudy-wifi-settings.json
	$(INSTALL_DATA) ./files/menu.json $(1)/usr/share/luci/menu.d/cudy-wifi-settings.json
	$(INSTALL_DATA) ./files/cudy_wifi_settings.js $(1)/www/luci-static/resources/view/network/cudy_wifi_settings_v8.js
endef

$(eval $(call BuildPackage,cudy-wifi-settings))
