include $(TOPDIR)/rules.mk

PKG_NAME:=luci-app-zapret-manager
PKG_VERSION:=5.105
PKG_RELEASE:=1
PKG_SOURCE_VERSION:=fba92711b994808cb8bbe6bccae9bca285bbabe9
PKG_SOURCE:=zapret-manager-$(PKG_SOURCE_VERSION).tar.gz
PKG_SOURCE_URL:=https://codeload.github.com/StressOzz/Zapret-Manager/tar.gz
PKG_SOURCE_URL_FILE:=$(PKG_SOURCE_VERSION)
PKG_HASH:=ec4a4649f7e3218a5f4d9aef95fa50797a574f9804399a30e8668aa2a1be094b
PKG_BUILD_DIR:=$(BUILD_DIR)/Zapret-Manager-$(PKG_SOURCE_VERSION)
PKG_LICENSE:=Apache-2.0
PKG_LICENSE_FILES:=LICENSE NOTICE

UPSTREAM_INSTALLER_SHA256:=c8b5afb5305fc94f2b567ee41a63d4fd1546ea508706f4c63c6148ebbfe68ca5
UPSTREAM_SOURCE_EPOCH:=1796574630

include $(INCLUDE_DIR)/package.mk

define Package/luci-app-zapret-manager
  SECTION:=luci
  CATEGORY:=LuCI
  SUBMENU:=3. Applications
  TITLE:=Zapret Manager panel and backend
  URL:=https://github.com/StressOzz/Zapret-Manager
  PKGARCH:=all
  DEPENDS:=+luci-base +rpcd +rpcd-mod-file +uhttpd-mod-ubus \
	+curl +ca-bundle +jq +unzip +jsonfilter +jshn +ubus +uci \
	+ucode +ucode-mod-fs +ucode-mod-uci +ucode-mod-ubus \
	+coreutils-base64 +coreutils-stat +coreutils-sort +coreutils-sleep +gzip +ip-full \
	+libnetfilter-queue +libcap \
	+kmod-nft-queue +kmod-nfnetlink-queue +kmod-nft-tproxy +kmod-nft-socket \
	+kmod-nft-nat +kmod-tun +kmod-inet-diag
endef

define Package/luci-app-zapret-manager/description
  Pinned Zapret Manager LuCI/Web assets and RPC backend, packaged offline
  without executing the upstream router installer. Traffic engines are
  selected and installed separately through the panel.
endef

define Build/Prepare
	$(call Build/Prepare/Default)
	python3 $(CURDIR)/extract.py \
		--installer $(PKG_BUILD_DIR)/ZapretManager_LuCI.sh \
		--output $(PKG_BUILD_DIR)/root \
		--version $(PKG_VERSION) --build-id $(UPSTREAM_SOURCE_EPOCH)$(PKG_RELEASE) \
		--sha256 $(UPSTREAM_INSTALLER_SHA256)
endef

define Build/Configure
endef

define Build/Compile
endef

define Package/luci-app-zapret-manager/conffiles
/etc/zapret-manager.nostats
/opt/zapret-manager-luci/state/watch.off
endef

define Package/luci-app-zapret-manager/install
	$(CP) $(PKG_BUILD_DIR)/root/. $(1)/
	$(INSTALL_DIR) $(1)/etc $(1)/opt/zapret-manager-luci/state
	$(INSTALL_DATA) ./files/zapret-manager.nostats $(1)/etc/zapret-manager.nostats
	$(INSTALL_DATA) ./files/watch.off $(1)/opt/zapret-manager-luci/state/watch.off
	$(INSTALL_DIR) $(1)/usr/share/licenses/luci-app-zapret-manager
	$(INSTALL_DATA) $(PKG_BUILD_DIR)/LICENSE $(PKG_BUILD_DIR)/NOTICE \
		$(1)/usr/share/licenses/luci-app-zapret-manager/
	$(INSTALL_DIR) $(1)/lib/upgrade/keep.d
	$(INSTALL_DATA) ./files/keep $(1)/lib/upgrade/keep.d/zapret-manager
endef

$(eval $(call BuildPackage,luci-app-zapret-manager))
