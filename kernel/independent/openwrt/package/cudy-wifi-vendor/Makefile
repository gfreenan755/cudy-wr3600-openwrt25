include $(TOPDIR)/rules.mk
include $(INCLUDE_DIR)/kernel.mk

PKG_NAME:=cudy-wifi-vendor
PKG_RELEASE:=2
PKG_LICENSE:=Proprietary
PKG_BUILD_DIR:=$(KERNEL_BUILD_DIR)/cudy-wifi-vendor

include $(INCLUDE_DIR)/package.mk

SHUTDOWN_TRACE_1:=--trace-shutdown
SHUTDOWN_TRACE_2:=--trace-post-awl
SHUTDOWN_TRACE_3:=--trace-wlc-detach
SHUTDOWN_TRACE:=$(SHUTDOWN_TRACE_$(CUDY_WIFI_TRACE_SHUTDOWN))
ARCHER_TX:=$(if $(wildcard $(TOPDIR)/target/linux/bcm6764/base-files/etc/cudy-archer-tx),--archer-tx)
STAMP_CONFIGURED:=$(STAMP_CONFIGURED)_$(if $(SHUTDOWN_TRACE),$(SHUTDOWN_TRACE),ordinary)$(ARCHER_TX)

# Preserve the pinned modules exactly as adapted: runtime and image checks
# validate full-file hashes, and local symbols help locate probe failures.
RSTRIP:=:

define KernelPackage/cudy-wifi-vendor
  SUBMENU:=Wireless Drivers
  TITLE:=Manual-only experimental Broadcom Wi-Fi vendor modules
  DEPENDS:=@TARGET_bcm6764 +kmod-cudy-wifi-compat
  FILES:=$(PKG_BUILD_DIR)/out/wlshared.ko $(PKG_BUILD_DIR)/out/hnd.ko $(PKG_BUILD_DIR)/out/wl.ko
endef

define Build/Prepare
	$(INSTALL_DIR) $(PKG_BUILD_DIR)
	$(CP) ./src/. $(PKG_BUILD_DIR)/
endef

define Build/Compile
	python3 $(PKG_BUILD_DIR)/prepare_vendor_wifi.py $(PKG_BUILD_DIR)/reference \
		$(KERNEL_BUILD_DIR)/cudy-wifi-compat/bsp-6.6/compat/bcm_shim.ko \
		$(KERNEL_BUILD_DIR)/cudy-wifi-compat/native-layout.json $(PKG_BUILD_DIR)/out $(SHUTDOWN_TRACE) $(ARCHER_TX)
	python3 $(PKG_BUILD_DIR)/check_vendor_wifi.py $(PKG_BUILD_DIR)/out $(LINUX_DIR)/Module.symvers \
		$(KERNEL_BUILD_DIR)/cudy-wifi-compat/bsp-6.6/compat/bcm_shim.ko --fix-depends
	: > $(PKG_BUILD_DIR)/Module.symvers
	(cd $(PKG_BUILD_DIR)/out && sha256sum wlshared.ko hnd.ko wl.ko > vendor.SHA256SUMS)
endef

define KernelPackage/cudy-wifi-vendor/install
	$(INSTALL_DIR) $(1)/usr/share/cudy-wifi
	$(INSTALL_DATA) $(PKG_BUILD_DIR)/out/manifest.json $(1)/usr/share/cudy-wifi/vendor-manifest.json
	$(INSTALL_DATA) $(PKG_BUILD_DIR)/out/vendor.SHA256SUMS $(1)/usr/share/cudy-wifi/
	$(INSTALL_DATA) $(PKG_BUILD_DIR)/out/import-audit.json $(1)/usr/share/cudy-wifi/vendor-import-audit.json
endef

# No AUTOLOAD: all hardware operations remain explicit UART/SSH test stages.
$(eval $(call KernelPackage,cudy-wifi-vendor))
