// SPDX-License-Identifier: GPL-2.0-only
/*
 * wlshared's optional bridge acceleration callbacks dereference legacy
 * sk_buff/net_device fields directly. In particular bcm_br_handle_wl_d3lut
 * reads mac_header at +274 and head at +364. Native netfilter passes a
 * native skb: forwarding that callback unchanged faults in NET_RX.
 * Switchdev notifications similarly contain native device pointers.
 *
 * Only the four audited wlshared imports are redirected here. Refuse
 * registration with an explicit error; its init ignores those errors and
 * still provides the blob-to-blob helpers. No callbacks or object pointers
 * are retained. Normal Linux bridge/netfilter/switchdev APIs are untouched.
 * Accelerated bridge forwarding needs a complete ABI translator before
 * these registrations can be supported.
 */
#include <linux/module.h>
#include <linux/errno.h>
#include <linux/notifier.h>
#include <linux/netfilter.h>

int bcm419_nf_register_net_hook(struct net *net,
			       const struct nf_hook_ops *legacy)
{
	pr_info("BRIDGE419: optional legacy netfilter offload hook rejected\n");
	return -EOPNOTSUPP;
}
EXPORT_SYMBOL(bcm419_nf_register_net_hook);

void bcm419_nf_unregister_net_hook(struct net *net,
				 const struct nf_hook_ops *legacy)
{
	/* Nothing was registered or retained by the paired registration. */
}
EXPORT_SYMBOL(bcm419_nf_unregister_net_hook);

int bcm419_register_switchdev_notifier(struct notifier_block *legacy)
{
	pr_info("BRIDGE419: optional legacy switchdev offload notifier rejected\n");
	return -EOPNOTSUPP;
}
EXPORT_SYMBOL(bcm419_register_switchdev_notifier);

int bcm419_unregister_switchdev_notifier(struct notifier_block *legacy)
{
	return -EOPNOTSUPP;
}
EXPORT_SYMBOL(bcm419_unregister_switchdev_notifier);
