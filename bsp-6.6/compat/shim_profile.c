// SPDX-License-Identifier: GPL-2.0-only
#include <linux/debugfs.h>
#include <linux/hrtimer.h>
#include <linux/irqflags.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/percpu.h>
#include <linux/ptrace.h>
#include <linux/sched.h>
#include <linux/seq_file.h>
#include <linux/smp.h>
#include <linux/spinlock.h>
#include <linux/vmalloc.h>
#include <asm/irq_regs.h>

#include "shim_profile.h"

#define SAMPLE_CPU 0
#define SAMPLE_RATE 401
#define SAMPLE_LIMIT (SAMPLE_RATE * 90)
#define EVENT_INTERVAL 256

static const char *const event_names[SHIM_PROFILE_EVENTS] = {
	[SHIM_DMA_MAP_TX] = "dma_map_tx",
	[SHIM_DMA_MAP_OTHER] = "dma_map_other",
	[SHIM_DMA_UNMAP_TX] = "dma_unmap_tx",
	[SHIM_DMA_UNMAP_OTHER] = "dma_unmap_other",
	[SHIM_DMA_SYNC_CPU_TX] = "dma_sync_cpu_tx",
	[SHIM_DMA_SYNC_CPU_OTHER] = "dma_sync_cpu_other",
	[SHIM_DMA_SYNC_DEV_TX] = "dma_sync_device_tx",
	[SHIM_DMA_SYNC_DEV_OTHER] = "dma_sync_device_other",
	[SHIM_TX_RELEASE] = "tx_legacy_release",
	[SHIM_TX_WAKE] = "tx_queue_wake",
};

struct event_count {
	u64 ns;
	u32 calls;
	u32 timed;
};

struct profile_cpu {
	raw_spinlock_t lock;
	u32 run;
	struct event_count events[SHIM_PROFILE_EVENTS];
};

/* This router's kernel addresses leave 0 and 1 available for sentinels. */
#define NO_IRQ_REGS 0UL
#define USER_PC 1UL
struct pc_sample {
	unsigned long pc;
	u32 ms;
	pid_t pid;
};

static DEFINE_PER_CPU(struct profile_cpu, profile_cpus);
static DEFINE_MUTEX(profile_lock);
static struct dentry *profile_dir;
static struct hrtimer profile_timer;
static struct pc_sample *pc_samples;
static unsigned int pc_count;
static unsigned int skipped_ticks;
bool shim_profile_active;
static u32 profile_run;
static bool deferred_profile;
module_param(deferred_profile, bool, 0400);
MODULE_PARM_DESC(deferred_profile, "Allow a bounded CPU0 and deferred Wi-Fi datapath capture");

struct shim_profile_stamp shim_profile_begin_active(enum shim_profile_event event)
{
	struct shim_profile_stamp stamp = { };
	struct profile_cpu *cpu;
	unsigned long flags;
	bool sample = false;

	stamp.run = READ_ONCE(profile_run);
	cpu = get_cpu_ptr(&profile_cpus);
	stamp.cpu = smp_processor_id();
	raw_spin_lock_irqsave(&cpu->lock, flags);
	if (READ_ONCE(shim_profile_active) && stamp.run == READ_ONCE(profile_run)) {
		if (cpu->run != stamp.run) {
			memset(cpu->events, 0, sizeof(cpu->events));
			cpu->run = stamp.run;
		}
		sample = !(cpu->events[event].calls++ % EVENT_INTERVAL);
	}
	raw_spin_unlock_irqrestore(&cpu->lock, flags);
	put_cpu_ptr(cpu);
	if (sample)
		stamp.start = ktime_get_ns();
	return stamp;
}

void shim_profile_end_sample(enum shim_profile_event event, struct shim_profile_stamp stamp)
{
	struct profile_cpu *cpu;
	unsigned long flags;
	u64 ns;

	if (!READ_ONCE(shim_profile_active) || stamp.run != READ_ONCE(profile_run))
		return;
	ns = ktime_get_ns() - stamp.start;
	cpu = per_cpu_ptr(&profile_cpus, stamp.cpu);
	raw_spin_lock_irqsave(&cpu->lock, flags);
	if (cpu->run == stamp.run) {
		cpu->events[event].ns += ns;
		cpu->events[event].timed++;
	}
	raw_spin_unlock_irqrestore(&cpu->lock, flags);
}

static enum hrtimer_restart sample_pc(struct hrtimer *timer)
{
	struct pt_regs *regs = get_irq_regs();
	struct pc_sample *sample;
	ktime_t now;
	u64 elapsed;

	if (!READ_ONCE(shim_profile_active) || pc_count == SAMPLE_LIMIT)
		return HRTIMER_NORESTART;
	now = hrtimer_cb_get_time(timer);
	sample = &pc_samples[pc_count++];
	sample->ms = ktime_to_ms(now);
	sample->pid = task_pid_nr(current);
	sample->pc = !regs ? NO_IRQ_REGS : user_mode(regs) ? USER_PC : instruction_pointer(regs);
	if (pc_count == SAMPLE_LIMIT)
		return HRTIMER_NORESTART;
	elapsed = hrtimer_forward(timer, now, ns_to_ktime(NSEC_PER_SEC / SAMPLE_RATE));
	if (elapsed > 1)
		skipped_ticks += elapsed - 1;
	return HRTIMER_RESTART;
}

static void start_cpu0_timer(void *unused)
{
	hrtimer_start(&profile_timer, ns_to_ktime(NSEC_PER_SEC / SAMPLE_RATE), HRTIMER_MODE_REL_PINNED_HARD);
}

static int capture_set(const char *val, const struct kernel_param *kp)
{
	bool start;
	int ret = kstrtobool(val, &start);

	if (ret)
		return ret;
	mutex_lock(&profile_lock);
	if (!pc_samples) {
		ret = -ENODEV;
	} else if (!start) {
		WRITE_ONCE(shim_profile_active, false);
		hrtimer_cancel(&profile_timer);
	} else if (shim_profile_active) {
		ret = -EBUSY;
	} else {
		pc_count = 0;
		skipped_ticks = 0;
		WRITE_ONCE(profile_run, profile_run + 1);
		smp_store_release(&shim_profile_active, true);
		ret = smp_call_function_single(SAMPLE_CPU, start_cpu0_timer, NULL, 1);
		if (ret)
			WRITE_ONCE(shim_profile_active, false);
	}
	mutex_unlock(&profile_lock);
	return ret;
}

static const struct kernel_param_ops capture_ops = { .set = capture_set };
module_param_cb(deferred_capture, &capture_ops, NULL, 0200);

static int capture_show(struct seq_file *m, void *v)
{
	unsigned int i;
	int cpu;

	mutex_lock(&profile_lock);
	if (shim_profile_active) {
		mutex_unlock(&profile_lock);
		return -EBUSY;
	}
	seq_printf(m, "cpu=%u target_hz=%u samples=%u skipped_ticks=%u full=%u\n",
		   SAMPLE_CPU, SAMPLE_RATE, pc_count, skipped_ticks, pc_count == SAMPLE_LIMIT);
	seq_puts(m, "cpu event calls timed elapsed_ns\n");
	for_each_possible_cpu(cpu) {
		struct profile_cpu *stats = per_cpu_ptr(&profile_cpus, cpu);
		struct event_count counts[SHIM_PROFILE_EVENTS] = { };
		unsigned long flags;

		raw_spin_lock_irqsave(&stats->lock, flags);
		if (stats->run == profile_run)
			memcpy(counts, stats->events, sizeof(counts));
		raw_spin_unlock_irqrestore(&stats->lock, flags);
		for (i = 0; i < SHIM_PROFILE_EVENTS; i++)
			seq_printf(m, "%d %s %u %u %llu\n", cpu, event_names[i],
				   counts[i].calls, counts[i].timed, counts[i].ns);
	}
	seq_puts(m, "uptime_ms pid cpu0_symbol\n");
	for (i = 0; i < pc_count; i++) {
		const struct pc_sample *s = &pc_samples[i];

		if (s->pc == NO_IRQ_REGS || s->pc == USER_PC)
			seq_printf(m, "%u %d <%s>\n", s->ms, s->pid,
				   s->pc == USER_PC ? "userspace" : "no-irq-registers");
		else
			seq_printf(m, "%u %d %ps\n", s->ms, s->pid, (void *)s->pc);
	}
	mutex_unlock(&profile_lock);
	return 0;
}
DEFINE_SHOW_ATTRIBUTE(capture);

void shim_profile_init(void)
{
	int cpu;
	struct dentry *entry;

	if (!IS_ENABLED(CUDY_DATAPATH_DEBUG) || !deferred_profile)
		return;
	pc_samples = kvcalloc(SAMPLE_LIMIT, sizeof(*pc_samples), GFP_KERNEL);
	if (!pc_samples)
		return;
	for_each_possible_cpu(cpu)
		raw_spin_lock_init(&per_cpu(profile_cpus, cpu).lock);
	hrtimer_init(&profile_timer, CLOCK_MONOTONIC, HRTIMER_MODE_REL_HARD);
	profile_timer.function = sample_pc;
	profile_dir = debugfs_create_dir("bcm419-profile", NULL);
	entry = debugfs_create_file("deferred_tx", 0400, profile_dir, NULL, &capture_fops);
	if (IS_ERR_OR_NULL(entry)) {
		debugfs_remove_recursive(profile_dir);
		profile_dir = NULL;
		kvfree(pc_samples);
		pc_samples = NULL;
	}
}

void shim_profile_exit(void)
{
	if (!pc_samples)
		return;
	WRITE_ONCE(shim_profile_active, false);
	hrtimer_cancel(&profile_timer);
	debugfs_remove_recursive(profile_dir);
	kvfree(pc_samples);
}
