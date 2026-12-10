// SPDX-License-Identifier: GPL-2.0-only
/* 4.19 -> 6.6 event boundaries. Scalar prototypes below match both local
 * include/net/cfg80211.h headers. Device/channel identity does not: resolve
 * every borrowed object before entering cfg80211. Station info is copied
 * synchronously; cfg80211_new/del_sta do not retain the supplied structure. */
#include <linux/module.h>
#include <linux/version.h>
#include <linux/workqueue.h>
#include <net/cfg80211.h>
#include "cfg80211_compat.h"
#include "shim_netdev.h"
#include "shim_wiphy.h"
#include "shim_gfp.h"

static bool sta_event_trace;
module_param(sta_event_trace, bool, 0600);
MODULE_PARM_DESC(sta_event_trace, "Trace vendor station event delivery without station addresses");

#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 12, 0)
bool bcm419_queue_cfg80211_event(int cpu, struct workqueue_struct *queue,
				struct work_struct *work)
{
	static_assert(offsetof(struct work_struct, entry) == 4);
	static_assert(offsetof(struct work_struct, func) == 12);

	/* The legacy no-pool value sets every bit of the native disable depth. */
	atomic_long_cmpxchg(&work->data, (long)0xffffffe0UL, WORK_STRUCT_NO_POOL);
	return queue_work_on(cpu, queue, work);
}
EXPORT_SYMBOL(bcm419_queue_cfg80211_event);
#endif

/* The pinned wl caller passes a 48-byte 4.19 object on its stack. */
struct wl419_inform_bss {
	struct ieee80211_channel *chan;
	enum nl80211_bss_scan_width scan_width;
	s32 signal;
	u64 boottime_ns;
	u64 parent_tsf;
	u8 parent_bssid[ETH_ALEN] __aligned(2);
	u8 chains;
	s8 chain_signal[4];
};

static_assert(sizeof(struct wl419_inform_bss) == 48);
static_assert(offsetof(struct wl419_inform_bss, chain_signal) == 39);
static_assert(IEEE80211_MAX_CHAINS == 4);

struct cfg80211_bss *
bcm419_cfg80211_inform_bss_frame_data(struct wiphy419_view *old_wiphy,
				     const struct wl419_inform_bss *old,
				     struct ieee80211_mgmt *mgmt, size_t len,
				     unsigned int gfp)
{
	struct wiphy *wiphy = shim_wiphy_native(old_wiphy);
	struct cfg80211_inform_bss data = {};

	if (!wiphy || !old || !mgmt)
		return NULL;

	data.chan = shim_channel_native(old->chan);
	if (!data.chan)
		return NULL;

#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 12, 0)
	if (old->scan_width != NL80211_BSS_CHAN_WIDTH_20)
		return NULL;
#else
	data.scan_width = old->scan_width;
#endif
	data.signal = old->signal;
	data.boottime_ns = old->boottime_ns;
	data.parent_tsf = old->parent_tsf;
	ether_addr_copy(data.parent_bssid, old->parent_bssid);
	data.chains = old->chains;
	memcpy(data.chain_signal, old->chain_signal, sizeof(data.chain_signal));
	return cfg80211_inform_bss_frame_data(wiphy, &data, mgmt, len,
					     shim_gfp419(gfp));
}
EXPORT_SYMBOL(bcm419_cfg80211_inform_bss_frame_data);

#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 12, 0)
struct cfg80211_bss *bcm419_cfg80211_get_bss(struct wiphy419_view *old_wiphy,
					 struct ieee80211_channel *old_channel,
					 const u8 *bssid, const u8 *ssid,
					 size_t ssid_len, enum ieee80211_bss_type type,
					 enum ieee80211_privacy privacy)
{
	struct wiphy *wiphy = shim_wiphy_native(old_wiphy);
	struct ieee80211_channel *channel = shim_channel_native(old_channel);

	if (!wiphy || (old_channel && !channel))
		return NULL;
	return cfg80211_get_bss(wiphy, channel, bssid, ssid, ssid_len, type, privacy);
}
EXPORT_SYMBOL(bcm419_cfg80211_get_bss);

void bcm419_cfg80211_unlink_bss(struct wiphy419_view *old_wiphy,
			      struct cfg80211_bss *bss)
{
	struct wiphy *wiphy = shim_wiphy_native(old_wiphy);

	if (wiphy && bss)
		cfg80211_unlink_bss(wiphy, bss);
}
EXPORT_SYMBOL(bcm419_cfg80211_unlink_bss);
#endif

/* The driver's BSS reference came from native cfg80211. Translate its
 * wiphy before taking the native BSS lock and releasing the reference.
 */
void bcm419_cfg80211_put_bss(struct wiphy419_view *old_wiphy,
			    struct cfg80211_bss *bss)
{
	struct wiphy *wiphy = shim_wiphy_native(old_wiphy);

	if (wiphy && bss)
		cfg80211_put_bss(wiphy, bss);
}
EXPORT_SYMBOL(bcm419_cfg80211_put_bss);

void bcm419_cfg80211_new_sta(struct netdev419_view *old, const u8 *mac,
		struct wl419_station_info *info, unsigned int gfp)
{
	struct net_device *raw = shim_netdev_native(old);
	struct net_device *dev;
	struct station_info native;
	struct wl_sinfo_owned tok;
	gfp_t ngfp = shim_gfp419(gfp);

	if (sta_event_trace)
		pr_info_ratelimited("H30_STA_EVENT vendor new_sta dev=%s info=%d address=%d\n",
				    raw ? raw->name : "-", !!info, !!mac);
	if (!raw || !info || !mac)
		return;
	wl_shim_station_info_19_to_66(info, &native);
	if (wl_shim_sinfo_own_ies(&native, ngfp, &tok)) {
		/* IE copy OOM: event dropped, converter pertid still ours. */
		wl_shim_sinfo_release_pertid(&native);
		return;
	}
	dev = wl_shim_sta_emit_dev(raw, "new_sta");
	if (!dev) {
		/* Gate refused: IEs stay ours, converter pertid still ours. */
		wl_shim_sinfo_disown_ies(&native, &tok);
		wl_shim_sinfo_release_pertid(&native);
		return;
	}
	if (sta_event_trace)
		pr_info_ratelimited("H30_STA_EVENT forwarding new_sta dev=%s assoc_ie_bytes=%zu\n",
				    dev->name, native.assoc_req_ies_len);
	cfg80211_new_sta(dev, mac, &native, ngfp);
	/* Core consumed (and freed) native.pertid; IEs stay ours. */
	wl_shim_sinfo_disown_ies(&native, &tok);
}
EXPORT_SYMBOL(bcm419_cfg80211_new_sta);

void bcm419_cfg80211_del_sta_sinfo(struct netdev419_view *old, const u8 *mac,
		struct wl419_station_info *info, unsigned int gfp)
{
	struct net_device *raw = shim_netdev_native(old);
	struct net_device *dev;
	struct station_info native;
	struct wl_sinfo_owned tok;
	gfp_t ngfp = shim_gfp419(gfp);

	if (!raw || !mac)
		return;
	dev = wl_shim_sta_emit_dev(raw, "del_sta");
	if (!dev)
		return;
	if (!info) {
		/* NULL sinfo leg still derefs dev->ieee80211_ptr->wiphy
		 * inside cfg80211_del_sta_sinfo (nl80211.c), hence gated. */
		cfg80211_del_sta_sinfo(dev, mac, NULL, ngfp);
		return;
	}
	wl_shim_station_info_19_to_66(info, &native);
	if (wl_shim_sinfo_own_ies(&native, ngfp, &tok)) {
		/* IE copy OOM: event dropped, converter pertid still ours. */
		wl_shim_sinfo_release_pertid(&native);
		return;
	}
	cfg80211_del_sta_sinfo(dev, mac, &native, ngfp);
	/* Core consumed (and freed) native.pertid; IEs stay ours. */
	wl_shim_sinfo_disown_ies(&native, &tok);
}
EXPORT_SYMBOL(bcm419_cfg80211_del_sta_sinfo);

void bcm419_cfg80211_disconnected(struct netdev419_view *old, u16 reason,
		const u8 *ie, size_t len, bool local, unsigned int gfp)
{
	struct net_device *dev = shim_netdev_native(old);

	if (dev)
		cfg80211_disconnected(dev, reason, ie, len, local, shim_gfp419(gfp));
}
EXPORT_SYMBOL(bcm419_cfg80211_disconnected);

void bcm419_cfg80211_ready_on_channel(struct wdev419_view *old, u64 cookie,
		struct ieee80211_channel *channel, unsigned int duration,
		unsigned int gfp)
{
	struct wireless_dev *wdev = shim_wdev_native(old);
	struct ieee80211_channel *native = shim_channel_native(channel);

	if (wdev && native)
		cfg80211_ready_on_channel(wdev, cookie, native, duration, shim_gfp419(gfp));
}
EXPORT_SYMBOL(bcm419_cfg80211_ready_on_channel);

void bcm419_cfg80211_remain_on_channel_expired(struct wdev419_view *old,
		u64 cookie, struct ieee80211_channel *channel, unsigned int gfp)
{
	struct wireless_dev *wdev = shim_wdev_native(old);
	struct ieee80211_channel *native = shim_channel_native(channel);

	if (wdev && native)
		cfg80211_remain_on_channel_expired(wdev, cookie, native, shim_gfp419(gfp));
}
EXPORT_SYMBOL(bcm419_cfg80211_remain_on_channel_expired);

void bcm419_cfg80211_ibss_joined(struct netdev419_view *old, const u8 *bssid,
		struct ieee80211_channel *channel, unsigned int gfp)
{
	struct net_device *dev = shim_netdev_native(old);
	struct ieee80211_channel *native = shim_channel_native(channel);

	if (dev && native)
		cfg80211_ibss_joined(dev, bssid, native, shim_gfp419(gfp));
}
EXPORT_SYMBOL(bcm419_cfg80211_ibss_joined);

void bcm419_cfg80211_cqm_rssi_notify(struct netdev419_view *old,
		enum nl80211_cqm_rssi_threshold_event event, s32 level, unsigned int gfp)
{
	struct net_device *dev = shim_netdev_native(old);

	if (dev)
		cfg80211_cqm_rssi_notify(dev, event, level, shim_gfp419(gfp));
}
EXPORT_SYMBOL(bcm419_cfg80211_cqm_rssi_notify);

void bcm419_cfg80211_michael_mic_failure(struct netdev419_view *old,
		const u8 *addr, enum nl80211_key_type type, int id,
		const u8 *tsc, unsigned int gfp)
{
	struct net_device *dev = shim_netdev_native(old);

	if (dev)
		cfg80211_michael_mic_failure(dev, addr, type, id, tsc, shim_gfp419(gfp));
}
EXPORT_SYMBOL(bcm419_cfg80211_michael_mic_failure);
