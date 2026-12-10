// SPDX-License-Identifier: GPL-2.0-only
/* Compile-only ABI measurements; this module is never loaded on the router. */
#include <linux/module.h>
#include <linux/pci.h>
#include <linux/mm_types.h>
#include <linux/thread_info.h>
#include <linux/sched.h>
#include <linux/netdevice.h>
#include <net/cfg80211.h>

const unsigned int cudy_wifi_layout[] __used
__section(".rodata.cudy_wifi_layout") = {
	sizeof(struct module), offsetof(struct module, init), offsetof(struct module, exit),
	offsetof(struct pci_dev, dev), offsetof(struct pci_dev, irq),
	offsetof(struct pci_dev, resource), sizeof(struct resource),
	offsetof(struct pci_dev, dev) + offsetof(struct device, driver_data),
	offsetof(struct pci_dev, dev) + offsetof(struct device, coherent_dma_mask),
	offsetof(struct pci_dev, vendor), offsetof(struct pci_dev, device),
	offsetof(struct pci_dev, devfn), offsetof(struct pci_dev, bus),
	sizeof(struct page), offsetof(struct thread_info, preempt_count),
	sizeof(struct netdev_queue), offsetof(struct netdev_queue, state),
	offsetof(struct netdev_queue, trans_start), offsetof(struct netdev_queue, _xmit_lock),
	sizeof(struct wiphy), offsetof(struct wiphy, bands), offsetof(struct wiphy, privid),
	offsetof(struct wiphy, dev), offsetof(struct wiphy, priv),
	offsetof(struct task_struct, thread_info), offsetof(struct thread_info, cpu),
};
MODULE_LICENSE("GPL");
