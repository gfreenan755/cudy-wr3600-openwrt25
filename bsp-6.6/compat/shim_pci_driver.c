// SPDX-License-Identifier: GPL-2.0-only
/* Keep the native PCI core from writing its larger driver into wl's .data. */
#include <linux/module.h>
#include <linux/pci.h>
#include <linux/slab.h>
#include <linux/mutex.h>
#include <linux/sched.h>
#include <linux/kthread.h>
#include <linux/proc_fs.h>
#include <linux/timer.h>
#include "shim_dma.h"
#include "shim_netdev.h"

struct pci419_prefix {
	struct list_head node;
	const char *name;
	const struct pci_device_id *id_table;
	int (*probe)(struct pci_dev *, const struct pci_device_id *);
	void (*remove)(struct pci_dev *);
	int (*suspend)(struct pci_dev *, pm_message_t);
	int (*suspend_late)(struct pci_dev *, pm_message_t);
	int (*resume_early)(struct pci_dev *);
	int (*resume)(struct pci_dev *);
	void (*shutdown)(struct pci_dev *);
	int (*sriov_configure)(struct pci_dev *, int);
	const void *err_handler;
	const void *groups;
};

struct pci419_adapter {
	struct list_head list;
	const struct pci419_prefix *old;
	struct pci_driver native;
};
static LIST_HEAD(pci419_drivers);
static DEFINE_MUTEX(pci419_mutex);
static bool trace_shutdown;
static struct task_struct *shutdown_trace_task;
module_param(trace_shutdown, bool, 0644);
MODULE_PARM_DESC(trace_shutdown, "Log entry and return of Broadcom PCI shutdown callbacks");

bool shim_pci_shutdown_tracing(void)
{
	return READ_ONCE(shutdown_trace_task) == current;
}

/* The pinned vendor build redirects individual ARM CALL relocations.
 * LR still points at the following instruction in wl, including via PLT. */
#define TRACE_SHUTDOWN_CALL(name, site, target, args, pass) \
noinline void bcm_shim_shutdown_##name args \
{ \
	unsigned long caller = (unsigned long)__builtin_return_address(0); \
	void (*original) args = (void *)(caller - ((site) + 4) + (target)); \
	bool trace = shim_pci_shutdown_tracing(); \
	if (trace) \
		pr_info("Broadcom shutdown " #name " enter\n"); \
	original pass; \
	if (trace) \
		pr_info("Broadcom shutdown " #name " returned\n"); \
} \
EXPORT_SYMBOL(bcm_shim_shutdown_##name)

TRACE_SHUTDOWN_CALL(wl_free, 0x31086c, 0x30db20, (void *wl), (wl));
TRACE_SHUTDOWN_CALL(eventq_detach, 0x30dc80, 0x30881c, (void *queue), (queue));
TRACE_SHUTDOWN_CALL(awl_detach, 0x30dca0, 0x197c, (void *wl), (wl));
TRACE_SHUTDOWN_CALL(awl_pktlist_free, 0x19e4, 0x594,
		    (void *wl, void *list), (wl, list));
TRACE_SHUTDOWN_CALL(awl_locked_pktlist_free, 0x1a28, 0x594,
		    (void *wl, void *list), (wl, list));
TRACE_SHUTDOWN_CALL(awl_proc_deinit, 0x19f0, 0x3a4,
		    (void *awl, unsigned int unit), (awl, unit));
TRACE_SHUTDOWN_CALL(mlo_ipc_deinit, 0x30e058, 0x315f1c, (void *wl), (wl));

#define TRACE_SHUTDOWN_RESULT(type, name, site, target, args, pass) \
noinline type bcm_shim_shutdown_##name args \
{ \
	unsigned long caller = (unsigned long)__builtin_return_address(0); \
	type (*original) args = (void *)(caller - ((site) + 4) + (target)); \
	bool trace = shim_pci_shutdown_tracing(); \
	type result; \
	if (trace) \
		pr_info("Broadcom shutdown " #name " enter\n"); \
	result = original pass; \
	if (trace) \
		pr_info("Broadcom shutdown " #name " returned\n"); \
	return result; \
} \
EXPORT_SYMBOL(bcm_shim_shutdown_##name)

TRACE_SHUTDOWN_RESULT(int, wlc_module_unregister, 0x30dcb4, 0x3202d4,
		      (void *pub, const char *name, void *handle), (pub, name, handle));
TRACE_SHUTDOWN_RESULT(unsigned int, wlc_detach, 0x30dd30, 0x31d764,
		      (void *wlc), (wlc));

int bcm_shim_shutdown_mlo_kthread_stop(struct task_struct *thread)
{
	bool trace = shim_pci_shutdown_tracing();
	int result;

	if (trace)
		pr_info("Broadcom shutdown mlo_kthread_stop enter\n");
	result = kthread_stop(thread);
	if (trace)
		pr_info("Broadcom shutdown mlo_kthread_stop returned rc=%d\n", result);
	return result;
}
EXPORT_SYMBOL(bcm_shim_shutdown_mlo_kthread_stop);

void bcm_shim_shutdown_wl_remove_proc_entry(const char *name, struct proc_dir_entry *parent)
{
	bool trace = shim_pci_shutdown_tracing();

	if (trace)
		pr_info("Broadcom shutdown wl_remove_proc_entry enter\n");
	remove_proc_entry(name, parent);
	if (trace)
		pr_info("Broadcom shutdown wl_remove_proc_entry returned\n");
}
EXPORT_SYMBOL(bcm_shim_shutdown_wl_remove_proc_entry);

TRACE_SHUTDOWN_CALL(wlc_led_deinit, 0x31d780, 0x4625dc, (void *led), (led));
TRACE_SHUTDOWN_CALL(wlc_detach_pllreq, 0x31e6ac, 0x3ba540,
		    (void *hw, bool set, unsigned int mask), (hw, set, mask));
TRACE_SHUTDOWN_RESULT(int, wlc_detach_pll_timer_stop, 0x31e6b4, 0x249224,
		      (void *timer), (timer));
TRACE_SHUTDOWN_RESULT(int, wlc_detach_timer_stop, 0x31d79c, 0x249224,
		      (void *timer), (timer));

int bcm_shim_shutdown_wlc_detach_del_timer_sync(struct timer_list *timer)
{
	bool trace = shim_pci_shutdown_tracing();
	int result;

	if (trace)
		pr_info("Broadcom shutdown wlc_detach_del_timer_sync enter\n");
	result = timer_delete_sync(timer);
	if (trace)
		pr_info("Broadcom shutdown wlc_detach_del_timer_sync returned\n");
	return result;
}
EXPORT_SYMBOL(bcm_shim_shutdown_wlc_detach_del_timer_sync);

TRACE_SHUTDOWN_RESULT(unsigned int, wlc_led_detach, 0x31d7b0, 0x462538,
		      (void *led), (led));
TRACE_SHUTDOWN_RESULT(bool, wlc_first_scbfree, 0x31d800, 0x57a944,
		      (void *wlc, void *scb), (wlc, scb));
TRACE_SHUTDOWN_CALL(wlc_txs_detach, 0x31d830, 0x603258, (void *txs), (txs));
TRACE_SHUTDOWN_RESULT(bool, wlc_second_scbfree, 0x31d870, 0x57a944,
		      (void *wlc, void *scb), (wlc, scb));
TRACE_SHUTDOWN_CALL(wlc_bsscfg_free, 0x31d8ac, 0x3d21ec,
		    (void *wlc, void *cfg), (wlc, cfg));
TRACE_SHUTDOWN_RESULT(bool, wlc_bss_scbfree, 0x3d2238, 0x57a944,
		      (void *wlc, void *scb), (wlc, scb));
TRACE_SHUTDOWN_CALL(wlc_first_bss_cubby_deinit, 0x3d22e8, 0x40d9bc,
		    (void *cubby, void *obj, void *get, void *set, void *ctx, unsigned int flags),
		    (cubby, obj, get, set, ctx, flags));
TRACE_SHUTDOWN_CALL(wlc_second_bss_cubby_deinit, 0x3d25b4, 0x40d9bc,
		    (void *cubby, void *obj, void *get, void *set, void *ctx, unsigned int flags),
		    (cubby, obj, get, set, ctx, flags));

static int pci419_probe(struct pci_dev *pdev, const struct pci_device_id *id)
{
	struct pci419_adapter *entry = container_of(pdev->driver,
					struct pci419_adapter, native);
	void *old_dev = (u8 *)pdev + 104;
	int ret;

	/* The blob's inline &pdev->dev still forms its old +104 pointer.
	 * Keep it opaque and map to the real +120 object at the DMA boundary. */
	ret = shim_dma_bind(old_dev, &pdev->dev);
	if (ret)
		return ret;
	ret = entry->old->probe(pdev, id);
	if (ret)
		shim_dma_unbind(old_dev);
	return ret;
}

static void pci419_remove(struct pci_dev *pdev)
{
	struct pci419_adapter *entry = container_of(pdev->driver,
					struct pci419_adapter, native);
	if (entry->old->remove)
		entry->old->remove(pdev);
	shim_dma_unbind((u8 *)pdev + 104);
}

static void pci419_shutdown(struct pci_dev *pdev)
{
	struct pci419_adapter *entry = container_of(pdev->driver,
					struct pci419_adapter, native);
	bool trace = READ_ONCE(trace_shutdown);

	if (trace) {
		dev_notice(&pdev->dev, "Broadcom PCI shutdown enter (drvdata=%d)\n",
			   !!pci_get_drvdata(pdev));
		WRITE_ONCE(shutdown_trace_task, current);
	}
	entry->old->shutdown(pdev);
	if (trace) {
		WRITE_ONCE(shutdown_trace_task, NULL);
		dev_notice(&pdev->dev, "Broadcom PCI shutdown returned\n");
	}
}

int bcm419___pci_register_driver(const struct pci419_prefix *old,
				struct module *owner, const char *mod_name)
{
	struct pci419_adapter *entry, *it;
	int ret;

	static_assert(sizeof(struct pci419_prefix) == 56);
	/* The audited wl driver only populates name/id/probe/remove/shutdown.
	 * Additional old nested interfaces need their own translation. */
	if (!old || old->suspend_late || old->resume_early || old->err_handler ||
	    old->groups || memchr_inv((const u8 *)old + 56, 0, 136 - 56))
		return -EOPNOTSUPP;
	entry = kzalloc(sizeof(*entry), GFP_KERNEL);
	if (!entry)
		return -ENOMEM;
	entry->old = old;
	entry->native.name = old->name;
	entry->native.id_table = old->id_table;
	entry->native.probe = old->probe ? pci419_probe : NULL;
	entry->native.remove = pci419_remove;
	entry->native.suspend = old->suspend;
	entry->native.resume = old->resume;
	entry->native.shutdown = old->shutdown ? pci419_shutdown : NULL;
	entry->native.sriov_configure = old->sriov_configure;
	mutex_lock(&pci419_mutex);
	list_for_each_entry(it, &pci419_drivers, list) {
		if (it->old == old) {
			mutex_unlock(&pci419_mutex);
			kfree(entry);
			return -EBUSY;
		}
	}
	list_add(&entry->list, &pci419_drivers);
	mutex_unlock(&pci419_mutex);
	ret = __pci_register_driver(&entry->native, owner, mod_name);
	if (ret) {
		mutex_lock(&pci419_mutex);
		list_del(&entry->list);
		mutex_unlock(&pci419_mutex);
		kfree(entry);
	}
	return ret;
}
EXPORT_SYMBOL(bcm419___pci_register_driver);

void bcm419_pci_unregister_driver(const struct pci419_prefix *old)
{
	struct pci419_adapter *entry;
	mutex_lock(&pci419_mutex);
	list_for_each_entry(entry, &pci419_drivers, list) {
		if (entry->old == old) {
			list_del(&entry->list);
			mutex_unlock(&pci419_mutex);
			pci_unregister_driver(&entry->native);
			kfree(entry);
			return;
		}
	}
	mutex_unlock(&pci419_mutex);
}
EXPORT_SYMBOL(bcm419_pci_unregister_driver);
