include $(TOPDIR)/rules.mk

PKG_NAME:=cudy-signed-regdb
PKG_VERSION:=2026.05.30
PKG_RELEASE:=5
PKG_LICENSE:=ISC
PKG_LICENSE_FILES:=LICENSE

# Same pinned release as OpenWrt, retaining the upstream signed binary pair.
PKG_SOURCE:=wireless-regdb-$(PKG_VERSION).tar.xz
PKG_SOURCE_URL:=@KERNEL/software/network/wireless-regdb/
PKG_HASH:=8a27bfc081bafed8c24dd70fab0d96f098e5a0bfcd08d3da672595f225ab8993

include $(INCLUDE_DIR)/package.mk

define Package/cudy-signed-regdb
  SECTION:=firmware
  CATEGORY:=Firmware
  TITLE:=Upstream signed regulatory database for native cfg80211
  PKGARCH:=all
  CONFLICTS:=wireless-regdb
  URL:=https://git.kernel.org/pub/scm/linux/kernel/git/wens/wireless-regdb.git/
endef

define Build/Prepare
	$(INSTALL_DIR) $(PKG_BUILD_DIR)
	$(TAR) -xJf $(DL_DIR)/$(PKG_SOURCE) -C $(PKG_BUILD_DIR) --strip-components=1
endef

define Build/Compile
	printf '%s\n' \
		'2fb33ca0074db573e05ef7dd50bb45b63c0ff98b7e852e1105ebad536fae8e6b  $(PKG_BUILD_DIR)/regulatory.db' \
		'c941c08f51c93e46722293b85631604c3740d86c3de0c75f79aef50d2e919179  $(PKG_BUILD_DIR)/regulatory.db.p7s' \
		| sha256sum -c -
	python3 $(CURDIR)/files/cudy-ap-channels.py $(PKG_BUILD_DIR)/db.txt $(PKG_BUILD_DIR)/cudy-ap-channels
endef

define Package/cudy-signed-regdb/install
	$(INSTALL_DIR) $(1)/lib/firmware
	$(INSTALL_DATA) $(PKG_BUILD_DIR)/regulatory.db $(PKG_BUILD_DIR)/regulatory.db.p7s $(1)/lib/firmware/
	$(INSTALL_DIR) $(1)/usr/share/cudy-wifi
	$(INSTALL_DATA) $(PKG_BUILD_DIR)/cudy-ap-channels $(1)/usr/share/cudy-wifi/
endef

$(eval $(call BuildPackage,cudy-signed-regdb))
