include $(TOPDIR)/rules.mk

PKG_NAME:=cudy-wifi-tools
PKG_RELEASE:=2
PKG_LICENSE:=GPL-2.0-only

include $(INCLUDE_DIR)/package.mk

define Package/cudy-wifi-tools
  SECTION:=net
  CATEGORY:=Network
  TITLE:=Cudy Broadcom fullmac diagnostic ioctl helper
  DEPENDS:=@TARGET_bcm6764
endef

define Build/Prepare
	$(INSTALL_DIR) $(PKG_BUILD_DIR)
	$(CP) ./src/wl66ctl.c $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(TARGET_CC) $(TARGET_CPPFLAGS) $(TARGET_CFLAGS) -Wall -Wextra \
		$(PKG_BUILD_DIR)/wl66ctl.c $(TARGET_LDFLAGS) -o $(PKG_BUILD_DIR)/wl66ctl
endef

define Package/cudy-wifi-tools/install
	$(INSTALL_DIR) $(1)/usr/bin
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/wl66ctl $(1)/usr/bin/
endef

$(eval $(call BuildPackage,cudy-wifi-tools))
