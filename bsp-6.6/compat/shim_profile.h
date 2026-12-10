/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef BCM_SHIM_PROFILE_H
#define BCM_SHIM_PROFILE_H

#include <linux/types.h>
#include <asm/barrier.h>

enum shim_profile_event {
	SHIM_DMA_MAP_TX, SHIM_DMA_MAP_OTHER,
	SHIM_DMA_UNMAP_TX, SHIM_DMA_UNMAP_OTHER,
	SHIM_DMA_SYNC_CPU_TX, SHIM_DMA_SYNC_CPU_OTHER,
	SHIM_DMA_SYNC_DEV_TX, SHIM_DMA_SYNC_DEV_OTHER,
	SHIM_TX_RELEASE, SHIM_TX_WAKE,
	SHIM_PROFILE_EVENTS,
};

struct shim_profile_stamp {
	u64 start;
	u32 run;
	u32 cpu;
};

extern bool shim_profile_active;
struct shim_profile_stamp shim_profile_begin_active(enum shim_profile_event event);
void shim_profile_end_sample(enum shim_profile_event event, struct shim_profile_stamp stamp);

static inline struct shim_profile_stamp shim_profile_begin(enum shim_profile_event event)
{
	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && unlikely(smp_load_acquire(&shim_profile_active)))
		return shim_profile_begin_active(event);
	return (struct shim_profile_stamp) { };
}

static inline void shim_profile_end(enum shim_profile_event event, struct shim_profile_stamp stamp)
{
	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && unlikely(stamp.start))
		shim_profile_end_sample(event, stamp);
}
void shim_profile_init(void);
void shim_profile_exit(void);

#endif
