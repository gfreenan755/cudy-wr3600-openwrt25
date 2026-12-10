// SPDX-License-Identifier: GPL-2.0
/*
 * BCM6764 SYSTEMPORT v2.1 MAC + netdev, and the module entry point for
 * enet6764.ko.
 *
 * Port of UB/drivers/net/bcmbca/bcmbca_sysport_v2.c (copy in
 * port66/bcmbca_sysport_v2.c), with UB = gpl/.../u-boot-2019.07/.
 * The register programming in sp_hw_init() below is __sp_init()
 * (bcmbca_sysport_v2.c:162-278) line for line; the enable/TX/RX paths follow
 * sysport_init() / __sp_send() / __sp_recv().
 *
 * Ordering, mirroring the reference:
 *   probe : map windows -> allocate DMA buffers -> sf2_6764_init()
 *           (which itself does PMC power-up, switch reset, GPHY power-up,
 *           phy_advertise_caps, switch config) -> register_netdev
 *   open  : sf2_6764_open() (port enable + PBVLAN) -> sp_hw_init() ->
 *           enable RDMA -> enable TDMA -> start polling
 *
 * Crossbow RDMA ring 0 buffer completion drives NAPI through SysPort IRQ 0.
 * The timer backs up RX until a completion IRQ is observed, and services
 * outstanding TX completions on the single TDMA ring when needed.
 */

#include <linux/bitops.h>
#include <linux/delay.h>
#include <linux/atomic.h>
#include <linux/dma-mapping.h>
#include <linux/etherdevice.h>
#include <linux/ethtool.h>
#include <linux/hrtimer.h>
#include <linux/if_vlan.h>
#include <linux/interrupt.h>
#include <linux/iopoll.h>
#include <linux/linkmode.h>
#include <linux/mtd/mtd.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/netdevice.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/spinlock.h>
#include <linux/tcp.h>
#include <linux/timekeeping.h>
#include <linux/workqueue.h>
#if __has_include(<linux/unaligned.h>)
#include <linux/unaligned.h>
#else
#include <asm/unaligned.h>
#endif
#include <net/ip.h>

#include "enet6764.h"

/* Fallback MAC, only used if the factory one cannot be read. The stock U-Boot
 * environment uses 02:10:18:00:00:01 for its own interface; this one is
 * deliberately different so both can be on the wire.
 */
static const u8 sp_mac_addr[ETH_ALEN] = { 0x02, 0x10, 0x18, 0x00, 0x00, 0x02 };

/*
 * There is no interrupt on this path (see the note at the top of the file), so
 * the RX ring is only drained when this timer fires.  The ring is
 * SP_NUM_RX_BUFS (32) descriptors deep: at 1 Gbit/s a full-size frame arrives
 * every ~12 us, so the ring fills in ~390 us.  The old 1000 us period let it
 * overflow in every gap between polls, and the resulting packet loss dragged
 * routed TCP down to a few tens of Mbit/s (reported from the field: 36 Mbit/s
 * over the wire, while Wi-Fi upload - which does not enter this RX path - ran
 * at 235).  200 us keeps ~17 frames per period, inside the ring.
 */
static unsigned int poll_us = 200;
module_param(poll_us, uint, 0644);
MODULE_PARM_DESC(poll_us, "idle RX/TX poll period in microseconds (default 200; the 32-entry RX ring overflows above ~390)");

/*
 * Servicing the ring on a fixed idle period is not enough once traffic
 * actually flows: 32 descriptors are ~390 us of gigabit, and the depth is not
 * ours to raise - the vendor header pins SYSPORT_NUM_RX_PKT_DESC_LOG2 at 5 for
 * this SoC (7 elsewhere), because the descriptors live in on-chip RAM.  The
 * vendor gets away with it by taking the interrupt; we do not have one wired,
 * so instead the timer tightens to poll_busy_us as soon as a poll finds
 * packets, and relaxes back to poll_us when one comes up empty.  At 20 us only
 * about two frames can pile up between polls, far inside the ring, and the
 * cost is paid only while there is traffic.
 */
static unsigned int poll_busy_us = 20;
module_param(poll_busy_us, uint, 0644);
MODULE_PARM_DESC(poll_busy_us, "poll period while traffic flows, microseconds (default 20)");

#define SP_TX_RING		0	/* the single TX descriptor ring we use */
#define SP_RX_QUEUE		0
#define SP_TX_TIMEOUT_MS	200
#define SP_RX_PROFILE_MASK	63
#define SP_TX_PROFILE_MASK	63

static bool tx_profile_enabled;
module_param(tx_profile_enabled, bool, IS_ENABLED(CUDY_DATAPATH_DEBUG) ? 0600 : 0400);
MODULE_PARM_DESC(tx_profile_enabled, "Datapath debug builds: sample TX copy and polling time and count queue stalls");

static bool rx_profile_enabled;
module_param(rx_profile_enabled, bool, IS_ENABLED(CUDY_DATAPATH_DEBUG) ? 0600 : 0400);
MODULE_PARM_DESC(rx_profile_enabled, "Datapath debug builds: sample RX preparation and count ring and NAPI events");
#define SP_RX_IRQ_CPU		1
#define SP_RX_IRQ_NAME		"sysport-irq-0"
#define SP_INTRL2_STATUS	0x00
#define SP_INTRL2_CLEAR		0x08
#define SP_INTRL2_MASK_SET	0x10
#define SP_INTRL2_MASK_CLEAR	0x14
#define SP_INTC0_MAPPING_7_0	0x20c
#define SP_INTC0_RDMA_DONE	3
#define SP_RX_DONE		BIT(0)
/* Crossbow logical INTC 2 is dual bank 1, output 0, DT IRQ index 1. */
#define SP_TX_IRQ_NAME		"sysport-irq-1"
#define SP_TX_INTRL2		0x40
#define SP_TX_MAPPING_7_0	0x24c
#define SP_TX_TDMA_DONE_SOURCE	0
#define SP_TX_DONE		BIT(0)
#define SP_TX_IRQ_GRACE_MS	2
#define SP_TX_RECOVERY_US	20

static bool tx_irq_enabled = true;
module_param(tx_irq_enabled, bool, 0400);
MODULE_PARM_DESC(tx_irq_enabled, "Use SysPort TDMA completion interrupts with polling fallback");
/* Factory archer_dma_setup uses 0x00a00020. Use threshold 1 for ring 0. */
#define SP_RDMA_DONE_CFG		0x1130
#define SP_RDMA_DONE_SINGLE	0x00a00001
#define SP_SPE_CONTROL		0x00
#define SP_SPE_ENABLE		BIT(0)
#define SP_SPE_CACHE_CMD	0x50
#define SP_SPE_CACHE_BUSY	BIT(18)
#define SP_SPE_TABLE_LO		0x54
#define SP_SPE_TABLE_HI		0x58
#define SP_SPE_CACHE_MISSES	0x60
#define SP_SPE_CACHE_HITS	0x64
#define SP_SPE_SLOT_SIZE	128
#define SP_SPE_PROBE_SLOTS	2
#define SP_SPE_ROUTE_SLOT	SP_SPE_PROBE_SLOTS
#define SP_SPE_SLOTS		(SP_SPE_ROUTE_SLOT + 1)

static unsigned int spe_probe_mark;
module_param(spe_probe_mark, uint, 0600);
MODULE_PARM_DESC(spe_probe_mark, "nonzero skb mark selecting an IPv4 TTL/checksum SPE probe");

#ifdef NETDEV_HAS_FLOW_XMIT_IPV4
static bool spe_routed_flow;
module_param(spe_routed_flow, bool, 0600);
MODULE_PARM_DESC(spe_routed_flow, "Use SPE for eligible established IPv4 flows to the WAN");
#endif

/* Per-netdev private area. In split mode there are two of them (WAN and LAN)
 * over one shared SYSTEMPORT: one DMA block, one RX ring, one TX ring, one
 * NAPI instance and one poll timer. The role picks the TX directed-egress
 * map and the RX demux target (REPORT.md §2.1-§2.4). */
struct sp_priv {
	struct sysport6764	*sp;
	struct net_device	*ndev;
	u16			dest_map;
	int			role;
	bool			tx_open;	/* protected by the shared tx_lock */
	u32			tx_profile_seq;
	atomic64_t		tx_samples;
	atomic64_t		tx_copy_ns;
	atomic64_t		tx_poll_ns;
	atomic64_t		tx_queue_stalls;
};

enum sp_tx_state {
	SP_TX_IDLE,
	SP_TX_PENDING,
	SP_TX_STOPPING,
	SP_TX_STARTING,
};

struct sp_tx_slot {
	struct net_device	*ndev;
	unsigned long		start;
	unsigned int		len;
	bool			spe_routed;
};

struct sysport6764 {
	struct device		*dev;
	struct sf2_6764		*sf2;

	void __iomem		*rbuf;
	void __iomem		*rdma;
	void __iomem		*tdma;
	void __iomem		*topctrl;
	void __iomem		*spe;
	void __iomem		*intc;

	/* TX and SPE use coherent memory. RX can use streaming mappings. */
	void			*dma_va;
	dma_addr_t		dma_pa;
	size_t			dma_len;
	dma_addr_t		spe_table_pa;
	__be32			*spe_route_slot;
	bool			spe_route_valid;
	struct {
		struct page	*page;
		dma_addr_t	dma;
	} rx_buffers[SP_NUM_RX_BUFS];
	bool			streaming_rx;
	bool			rx_dma_active;

	struct napi_struct	napi;
	struct hrtimer		poll_timer;
	bool			running;
	int			rx_irq;
	spinlock_t		rx_irq_lock;
	bool			rx_irq_live;
	u32			rx_profile_seq;
	atomic64_t		rx_samples;
	atomic64_t		rx_desc_ns;
	atomic64_t		rx_alloc_ns;
	atomic64_t		rx_copy_ns;
	atomic64_t		rx_sync_cpu_ns;
	atomic64_t		rx_sync_device_ns;
	atomic64_t		rx_overruns;
	atomic64_t		rx_budget_hits;

	struct net_device	*ndevs[SP_MAX_NETDEVS];
	int			n_ndevs;
	struct net_device	*napi_ndev;	/* owns the shared NAPI */
	struct net_device	*wan_ndev;
	struct net_device	*lan_ndev;

	/* open/stop refcount: hardware comes up on 0->1, goes down on 1->0,
	 * so closing one netdev never kills the other (risk R5) */
	struct mutex		lock;
	int			open_count;
	struct delayed_work	wan_link_work;
	int			wan_link_state;

	spinlock_t		tx_lock;
	struct hrtimer		tx_timer;
	int			tx_irq;
	bool			tx_irq_active;
	bool			tx_irq_confirmed;
	bool			tx_irq_missed;
	atomic64_t		tx_irq_completions;
	atomic64_t		tx_irq_fallbacks;
	enum sp_tx_state	tx_state;
	u16			tx_prod;
	u16			tx_cons;
	struct sp_tx_slot	tx_slots[SP_NUM_TX_BUFS];
	bool			tx_queues_blocked;
	bool			tx_spe_active;
	bool			tx_dma_active;
	atomic64_t		spe_routed_completed;

	int			tag_fmt;	/* enum sp_tag_fmt */

	bool			seen_tx;
	bool			seen_rx;
	bool			rx_entered;
	bool			rx_done_once;
	bool			budget_hit;
	bool			busy;		/* last poll saw packets */
};

/* Broadcom tag (4 bytes after DA+SA). Egress, as the stock impl7 driver
 * does (bcmenet_common.h: BRCM_TAG2_EGRESS 0x2000 = opcode 1 "directed
 * egress", then a 16-bit destination port map): "20 00 <map>". The switch
 * strips it on egress and inserts an ingress tag on frames to the CPU,
 * which we decode (split mode) and strip in software (RBUF is told not to
 * strip it). See triaging/shim/sf2-vlan/REPORT.md.
 */
static int brcm_tag_port = 5;
static int rx_marks;
module_param(rx_marks, int, IS_ENABLED(CUDY_DATAPATH_DEBUG) ? 0644 : 0444);
MODULE_PARM_DESC(rx_marks, "Datapath debug builds: enable per-packet RX stage markers");
/* Users can opt in to the per-packet reset-reason MMIO writes. */
static int tx_marks;
module_param(tx_marks, int, IS_ENABLED(CUDY_DATAPATH_DEBUG) ? 0644 : 0444);
MODULE_PARM_DESC(tx_marks, "Datapath debug builds: enable per-packet TX stage markers");
module_param(brcm_tag_port, int, 0444);
MODULE_PARM_DESC(brcm_tag_port, "-1: no tag; else directed-egress port map bit (split=0 only)");

/* WAN/LAN split (triaging/shim/sf2-vlan/REPORT.md). split=0 is the proven
 * single-netdev configuration; split=1 creates eth0=WAN (root P0) and
 * eth1=LAN (root P5 + external 53134) and demuxes RX by ingress tag.
 */
int enet6764_split;
module_param_named(split, enet6764_split, int, 0444);
MODULE_PARM_DESC(split, "1 = separate WAN (P0) and LAN (P5) netdevs; 0 = single eth0 (default)");

/* SF2 port carrying the WAN in split mode: 0 = internal GPHY (WR3600/R77),
 * 6 = port_sgmii1 towards the 2.5G cascade PHY (WR3600H/R69). */
unsigned int enet6764_wan_port = SP_SPLIT_WAN_PORT_DEFAULT;
module_param_named(wan_port, enet6764_wan_port, uint, 0444);
MODULE_PARM_DESC(wan_port, "SF2 port used as WAN in split mode (0 = internal GPHY, 6 = serdes1/2.5G)");

unsigned int enet6764_wan_port_sel = SF2_EN_MAN_TO_WAN | (1u << SP_SPLIT_WAN_PORT_DEFAULT);
module_param_named(wan_port_sel, enet6764_wan_port_sel, uint, 0444);
MODULE_PARM_DESC(wan_port_sel, "SF2 WAN_PORT_SEL (0x130) in split mode; R2 fallbacks 0x001/0x200");

static int tag_fmt = SP_TAG_FMT_B53;
module_param(tag_fmt, int, 0644);
MODULE_PARM_DESC(tag_fmt, "split RX tag decode: 1 = b53 byte3[4:0], 2 = vendor type2 0x888a bitmap");

static int rx_diag;
module_param(rx_diag, int, IS_ENABLED(CUDY_DATAPATH_DEBUG) ? 0644 : 0444);
MODULE_PARM_DESC(rx_diag, "Datapath debug builds: print the first N RX ingress tags");

static_assert((SP_NUM_TX_BUFS & (SP_NUM_TX_BUFS - 1)) == 0);

static inline unsigned int sp_tx_index(u16 index)
{
	return index & (SP_NUM_TX_BUFS - 1);
}

static inline unsigned int sp_tx_pending(const struct sysport6764 *sp)
{
	return (u16)(sp->tx_prod - sp->tx_cons);
}

static inline void *sp_tx_va(struct sysport6764 *sp)
{
	return sp->dma_va + SP_DMA_BUFSIZE * sp_tx_index(sp->tx_prod);
}

static inline dma_addr_t sp_tx_pa(struct sysport6764 *sp)
{
	return sp->dma_pa + SP_DMA_BUFSIZE * sp_tx_index(sp->tx_prod);
}

static inline void *sp_rx_va(struct sysport6764 *sp, int i)
{
	if (sp->streaming_rx)
		return page_address(sp->rx_buffers[i].page);
	return sp->dma_va + SP_DMA_BUFSIZE * (SP_NUM_TX_BUFS + i);
}

static inline dma_addr_t sp_rx_pa(struct sysport6764 *sp, int i)
{
	if (sp->streaming_rx)
		return sp->rx_buffers[i].dma;
	return sp->dma_pa + SP_DMA_BUFSIZE * (SP_NUM_TX_BUFS + i);
}

static void sp_free_streaming_rx(void *data)
{
	struct sysport6764 *sp = data;
	int i;

	if (sp->rx_dma_active) {
		dev_err(sp->dev, "retaining streaming RX mappings because RDMA did not stop\n");
		return;
	}
	for (i = 0; i < SP_NUM_RX_BUFS; i++) {
		struct page *page = sp->rx_buffers[i].page;

		if (!page)
			break;
		dma_unmap_page(sp->dev, sp->rx_buffers[i].dma, SP_DMA_BUFSIZE,
			       DMA_FROM_DEVICE);
		__free_page(page);
		sp->rx_buffers[i].page = NULL;
	}
}

static void sp_free_coherent(void *data)
{
	struct sysport6764 *sp = data;

	if (sp->tx_dma_active || (!sp->streaming_rx && sp->rx_dma_active)) {
		dev_err(sp->dev, "retaining coherent buffers because DMA did not stop\n");
		return;
	}
	dma_free_coherent(sp->dev, sp->dma_len, sp->dma_va, sp->dma_pa);
}

static int sp_alloc_streaming_rx(struct sysport6764 *sp)
{
	int i;

	/* One lowmem page per descriptor keeps every mapping cache-line isolated. */
	BUILD_BUG_ON(SP_DMA_BUFSIZE > PAGE_SIZE);
	for (i = 0; i < SP_NUM_RX_BUFS; i++) {
		struct page *page = alloc_page(GFP_KERNEL);
		dma_addr_t dma;

		if (!page)
			goto free_buffers;
		dma = dma_map_page(sp->dev, page, 0, SP_DMA_BUFSIZE, DMA_FROM_DEVICE);
		if (dma_mapping_error(sp->dev, dma)) {
			__free_page(page);
			goto free_buffers;
		}
		sp->rx_buffers[i].page = page;
		sp->rx_buffers[i].dma = dma;
	}
	return devm_add_action_or_reset(sp->dev, sp_free_streaming_rx, sp);

free_buffers:
	sp_free_streaming_rx(sp);
	return -ENOMEM;
}

/* Decode the source port from a 4-byte ingress Broadcom tag. Returns -1 when
 * the tag does not match the selected format. Both formats are documented in
 * REPORT.md §1.4; tag_fmt selects which one is authoritative (risk R1).
 */
static int sp_tag_src_port(const u8 *tag, int fmt)
{
	if (fmt == SP_TAG_FMT_TYPE2) {
		if (tag[0] != SP_TAG_TYPE2_HI || tag[1] != SP_TAG_TYPE2_LO)
			return -1;
		/* HYPOTHESIS: bytes 2..3 hold a source-port bitmap */
		return ffs(((u16)tag[2] << 8) | tag[3]) - 1;
	}

	/* b53: byte0[7:5] == opcode 0 on ingress, byte3[4:0] == source port */
	if ((tag[0] >> 5) & 0x7)
		return -1;
	return tag[3] & SP_TAG_SRC_PORT_MASK;
}

/* ------------------------------------------------------------------ */
/* descriptor helpers                                                 */
/* ------------------------------------------------------------------ */

/*
 * The RX descriptors live in the SYSTEMPORT's own on-chip RAM at the start of
 * the RDMA window, not in DDR, so they are touched with readl/writel.
 * Layout: word0 = buffer address, word1 = { address_hi:8; status:10;
 * length:14 } little-endian -> length occupies bits 31:18
 * (bcmbca_sysport_v2.h:36-41).
 */
static void sp_rx_desc_set(struct sysport6764 *sp, int i, dma_addr_t pa)
{
	void __iomem *d = sp->rdma + RDMA_DESCRIPTOR + i * SP_DESC_STRIDE;
	u32 w1;

	w1 = ((u32)SP_DMA_BUFSIZE << SP_DESC_LEN_SHIFT) |
	     (upper_32_bits((u64)pa) & SP_DESC_ADDR_HI_MASK);

	writel(lower_32_bits(pa), d + 0);
	writel(w1, d + 4);
}

/* init_pkt_desc(), bcmbca_sysport_v2.c:68-80 -- note length = 2048, which the
 * broken earlier draft zeroed. */
static void sp_init_rx_descs(struct sysport6764 *sp)
{
	int i;

	for (i = 0; i < SP_NUM_RX_BUFS; i++)
		sp_rx_desc_set(sp, i, sp_rx_pa(sp, i));
}

/* ------------------------------------------------------------------ */
/* hardware init                                                      */
/* ------------------------------------------------------------------ */

/* __sp_init(), bcmbca_sysport_v2.c:162-278 */
static void sp_hw_init(struct sysport6764 *sp)
{
	u32 v;
	int i;

	/* RBUF: no RSB, no 4-byte IP alignment, keep the BRCM tag, discard
	 * bad packets (v2.c:169-177)
	 */
	v = readl(sp->rbuf + RBUF_CONTROL);
	v &= ~RBUF_CTRL_RSB_MODE_M;
	v &= ~RBUF_CTRL_4B_ALIGN_M;
	v &= ~RBUF_CTRL_BTAG_STRIP_M;
	v |= RBUF_CTRL_BAD_PKT_DISCARD_M;
	writel(v, sp->rbuf + RBUF_CONTROL);
	writel(0x80, sp->rbuf + RBUF_PACKET_READY_THR);

	/* RDMA (v2.c:201-225). RDMA_CONTROL is deliberately left at its chip
	 * default apart from the enable bit, exactly as the reference does.
	 */
	writel(RDMA_RING_EN | SP_NUM_RX_BUFS,
	       sp->rdma + RDMA_LOCRAM_DESCRING_SIZE(SP_RX_QUEUE));
	writel(SP_PKT_LEN_LOG2, sp->rdma + RDMA_PKTBUF_SIZE(SP_RX_QUEUE));
	writel(0, sp->rdma + RDMA_CINDEX(SP_RX_QUEUE));
	/* RDMA_PINDEX is read-only on 6764 (v2.c:208-210) -- do not write it */
	writel(0, sp->rdma + RDMA_DDR_DESC_RING_START(0));
	writel(0, sp->rdma + RDMA_DDR_DESC_RING_START(1));

	sp_init_rx_descs(sp);

	writel(SP_RX_DESC_LOG2, sp->rdma + RDMA_DDR_DESC_RING_SIZE(SP_RX_QUEUE));

	/* TDMA (v2.c:239-274) */
	writel(TDMA_DESC_RING_CONTROL_RING_EN,
	       sp->tdma + TDMA_DESC_RING_CONTROL(SP_TX_RING));
	/* RD_MAX_BURST_SIZE / RD_MIN_BURST_SIZE = 8, for 16-byte descriptors */
	writel(0x0808, sp->tdma + TDMA_DDR_DESC_RING_CTRL(SP_TX_RING));
	writel(0, sp->tdma + TDMA_DESC_RING_PC_INDEX(SP_TX_RING));
	writel(0, sp->tdma + TDMA_DDR_DESC_RING_START(0));
	writel(0, sp->tdma + TDMA_DDR_DESC_RING_START(1));
	writel(0x40, sp->tdma + TDMA_DESC_RING_MAPPING(SP_TX_RING));
	writel(0x1, sp->tdma + TDMA_DDR_DESC_RING_PUSH_TIMER(SP_TX_RING));
	/* Write-port descriptors use the on-chip queue, with DDR fetch disabled. */
	writel(0, sp->tdma + TDMA_DDR_DESC_RING_SIZE(SP_TX_RING));
	/* Threshold one also reports short bursts and the last outstanding frame. */
	writel(sp->tx_irq > 0 ? 1 : 3,
	       sp->tdma + TDMA_DESC_RING_INTR_CONTROL(SP_TX_RING));
	writel(0x00100009, sp->tdma + TDMA_DESC_RING_MAX_THRESHOLD(SP_TX_RING));

	writel(0x1, sp->tdma + TDMA_TIER2_ARBITER_CTRL);	/* round robin */
	for (i = 0; i < 4; i++)
		writel(0x1, sp->tdma + TDMA_TIER1_ARBITER_CTRL(i));
	writel(0x000000ff, sp->tdma + TDMA_TIER1_ARBITER_QUEUE_EN(0));
	writel(0x0000ff00, sp->tdma + TDMA_TIER1_ARBITER_QUEUE_EN(1));
	writel(0x00ff0000, sp->tdma + TDMA_TIER1_ARBITER_QUEUE_EN(2));
	writel(0xff000000, sp->tdma + TDMA_TIER1_ARBITER_QUEUE_EN(3));

	v = readl(sp->tdma + TDMA_CONTROL);
	v &= ~TDMA_CONTROL_TSB_EN_M;		/* no TX status block */
	v &= ~TDMA_CONTROL_RING_CFG_M;		/* no DDR descriptor fetch */
	v &= ~TDMA_CONTROL_ACB_EN_M;		/* no ACB */
	writel(v, sp->tdma + TDMA_CONTROL);

	/* v2.c:274 narrows the tier-1 queue enable back to queue 0 */
	writel(0x1, sp->tdma + TDMA_TIER1_ARBITER_QUEUE_EN(0));
}

/* __sp_enable_rdma(), v2.c:122-141, with a real timeout */
static int sp_enable_rdma(struct sysport6764 *sp)
{
	u32 v;
	int i;

	writel(readl(sp->rdma + RDMA_CONTROL) | RDMA_CTRL_RDMA_EN_M,
	       sp->rdma + RDMA_CONTROL);

	for (i = 0; i < 1000; i++) {
		v = readl(sp->rdma + RDMA_STATUS);
		if (!(v & (RDMA_STATUS_DISABLED | RDMA_STATUS_DESC_RAM_BUSY)))
			return 0;
		udelay(10);
	}
	netdev_err(sp->napi_ndev, "RDMA not ready, status 0x%08x\n", v);
	bcm96764_mark(MK_ERR_RDMA);
	return -ETIMEDOUT;
}

/* __sp_enable_tdma(), v2.c:83-102, with a real timeout */
static int sp_enable_tdma(struct sysport6764 *sp)
{
	u32 v;
	int i;

	writel(readl(sp->tdma + TDMA_CONTROL) |
	       TDMA_CONTROL_TDMA_EN_M | TDMA_CONTROL_TPD_16B_EN,
	       sp->tdma + TDMA_CONTROL);

	for (i = 0; i < 1000; i++) {
		v = readl(sp->tdma + TDMA_STATUS);
		if (!(v & (TDMA_STATUS_DISABLED | TDMA_STATUS_INIT_BUSY)))
			return 0;
		udelay(10);
	}
	netdev_err(sp->napi_ndev, "TDMA not ready, status 0x%08x\n", v);
	bcm96764_mark(MK_ERR_TDMA);
	return -ETIMEDOUT;
}

static void sp_spe_stop(struct sysport6764 *sp)
{
	if (!sp->tx_spe_active)
		return;

	writel(readl(sp->spe + SP_SPE_CONTROL) & ~SP_SPE_ENABLE,
	       sp->spe + SP_SPE_CONTROL);
	readl(sp->spe + SP_SPE_CONTROL);
	sp->tx_spe_active = false;
}

static void sp_flush_tx(struct sysport6764 *sp)
{
	while (sp->tx_cons != sp->tx_prod) {
		struct sp_tx_slot *slot = &sp->tx_slots[sp_tx_index(sp->tx_cons++)];

		slot->ndev->stats.tx_dropped++;
	}
	sp->tx_prod = 0;
	sp->tx_cons = 0;
	sp_spe_stop(sp);
	sp->spe_route_valid = false;
	writel(0, sp->tdma + TDMA_DESC_RING_PC_INDEX(SP_TX_RING));
	writel(1, sp->topctrl + TOPCTRL_TX_FLUSH_CNTL);
	udelay(100);
	writel(0, sp->topctrl + TOPCTRL_TX_FLUSH_CNTL);
}

/* sysport_reset(), v2.c:679-764, minus the GIB/UMAC/xbow blocks which this
 * SoC's DT does not expose.
 */
static void sp_hw_stop(struct sysport6764 *sp)
{
	u32 v;
	u16 p_idx, c_idx;
	int i;

	/* Disable and flush RX */
	writel(readl(sp->rdma + RDMA_CONTROL) & ~RDMA_CTRL_RDMA_EN_M,
	       sp->rdma + RDMA_CONTROL);
	writel(1, sp->topctrl + TOPCTRL_RX_FLUSH_CNTL);

	/* Disable TX and wait for the ring to drain */
	writel(readl(sp->tdma + TDMA_CONTROL) & ~TDMA_CONTROL_TDMA_EN_M,
	       sp->tdma + TDMA_CONTROL);

	for (i = 0; i < 1000; i++) {
		v = readl(sp->tdma + TDMA_DESC_RING_PC_INDEX(SP_TX_RING));
		p_idx = v & 0xffff;
		c_idx = (v >> 16) & 0xffff;
		if (p_idx == c_idx && (readl(sp->tdma + TDMA_STATUS) & TDMA_STATUS_DISABLED))
			break;
		usleep_range(1000, 2000);
	}
	if (i == 1000)
		netdev_warn(sp->napi_ndev, "TX ring did not drain (p %u c %u)\n",
			    p_idx, c_idx);
	if (readl(sp->tdma + TDMA_STATUS) & TDMA_STATUS_DISABLED) {
		sp_flush_tx(sp);
		sp->tx_dma_active = false;
		WRITE_ONCE(sp->tx_state, SP_TX_IDLE);
	}
	if (sp->rx_dma_active) {
		if (readl_poll_timeout(sp->rdma + RDMA_STATUS, v,
				      (v & (RDMA_STATUS_DISABLED | RDMA_STATUS_DESC_RAM_BUSY)) ==
				      RDMA_STATUS_DISABLED, 10, 10000)) {
			netdev_warn(sp->napi_ndev, "RDMA did not stop, status 0x%08x\n", v);
			return;
		}
		sp->rx_dma_active = false;
	}
	writel(0, sp->topctrl + TOPCTRL_RX_FLUSH_CNTL);
}

/* ------------------------------------------------------------------ */
/* RX                                                                 */
/* ------------------------------------------------------------------ */

/* __sp_recv(), v2.c:558-589, with the length field read from the right bits.
 * In split mode the ingress Broadcom tag also selects the target netdev:
 * src port 0 = WAN, anything else = LAN (REPORT.md §2.4).
 */
static int sp_rx_one(struct sysport6764 *sp)
{
	void __iomem *d;
	struct sk_buff *skb;
	const u8 *buf;
	dma_addr_t dma;
	struct net_device *ndev = sp->lan_ndev;
	u32 p_idx, c_idx, w1;
	u64 start = 0, alloc_start = 0, copy_start = 0, cpu_sync_ns = 0;
	unsigned int idx, len;
	int src_port = -1;
	bool tagged = enet6764_split || brcm_tag_port >= 0;
	bool profile = IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(rx_profile_enabled);
	bool cpu_owned = false;

	p_idx = readl(sp->rdma + RDMA_PINDEX(SP_RX_QUEUE)) & 0xffff;
	c_idx = readl(sp->rdma + RDMA_CINDEX(SP_RX_QUEUE)) & 0xffff;
	if (p_idx == c_idx)
		return -EAGAIN;
	if (profile && !(sp->rx_profile_seq++ & SP_RX_PROFILE_MASK))
		start = ktime_get_ns();
	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && !sp->rx_entered) {
		sp->rx_entered = true;
		bcm96764_mark(0x6E);
	}

	/* run #70: livelock guard. If the producer index runs more than a ring
	 * ahead, resync the consumer index to the producer instead of spinning. */
	if (((p_idx - c_idx) & 0xffff) > SP_NUM_RX_BUFS) {
		bcm96764_mark(0x7C);
		ndev->stats.rx_fifo_errors++;
		if (profile)
			atomic64_inc(&sp->rx_overruns);
		writel(p_idx, sp->rdma + RDMA_CINDEX(SP_RX_QUEUE));
		return -EAGAIN;
	}
	idx = c_idx % SP_NUM_RX_BUFS;
	dma = sp_rx_pa(sp, idx);
	d = sp->rdma + RDMA_DESCRIPTOR + idx * SP_DESC_STRIDE;
	w1 = readl(d + 4);
	len = (w1 >> SP_DESC_LEN_SHIFT) & SP_DESC_LEN_MASK;

	if (len < SP_ENET_ZLEN || len > SP_MAX_PKT_LEN) {
		bcm96764_mark(0x7B);
		ndev->stats.rx_errors++;
		ndev->stats.rx_length_errors++;
		netdev_dbg(ndev, "RX desc %u bad length %u (word1 0x%08x)\n",
			   idx, len, w1);
		goto out;
	}

	if (sp->streaming_rx) {
		u64 sync_start = start ? ktime_get_ns() : 0;

		dma_sync_single_for_cpu(sp->dev, dma, SP_DMA_BUFSIZE, DMA_FROM_DEVICE);
		cpu_owned = true;
		if (sync_start)
			cpu_sync_ns = ktime_get_ns() - sync_start;
	}
	buf = sp_rx_va(sp, idx);
	if (tagged && len > 12 + SP_TAG_LEN) {
		const u8 *tag = buf + 12;

		/* R1: print the raw tag and both decodes for the first
		 * rx_diag packets without changing the routing */
		if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(rx_diag) > 0) {
			int b53 = ((tag[0] >> 5) & 0x7) ? -1 :
				  (tag[3] & SP_TAG_SRC_PORT_MASK);
			int t2 = (tag[0] == SP_TAG_TYPE2_HI &&
				  tag[1] == SP_TAG_TYPE2_LO) ?
				 ffs(((u16)tag[2] << 8) | tag[3]) - 1 : -1;

			rx_diag--;
			dev_info(sp->dev,
				 "rx tag %02x %02x %02x %02x len %u: b53 src %d, type2 src %d\n",
				 tag[0], tag[1], tag[2], tag[3], len, b53, t2);
		}

		if (enet6764_split) {
			src_port = sp_tag_src_port(tag, sp->tag_fmt);
			if (src_port == SP_SPLIT_WAN_PORT && sp->wan_ndev)
				ndev = sp->wan_ndev;
		}
	}

	if (!netif_running(ndev)) {
		ndev->stats.rx_dropped++;
		goto out;
	}

	if (start)
		alloc_start = ktime_get_ns();
	skb = netdev_alloc_skb_ip_align(ndev, len);
	if (!skb) {
		ndev->stats.rx_dropped++;
		goto out;
	}

	if (start)
		copy_start = ktime_get_ns();
	if (tagged && len > 12 + SP_TAG_LEN) {
		memcpy(skb_put(skb, 12), buf, 12);
		memcpy(skb_put(skb, len - 12 - SP_TAG_LEN),
		       buf + 12 + SP_TAG_LEN, len - 12 - SP_TAG_LEN);
	} else {
		memcpy(skb_put(skb, len), buf, len);
	}
	if (start) {
		atomic64_add(ktime_get_ns() - copy_start, &sp->rx_copy_ns);
		atomic64_add(copy_start - alloc_start, &sp->rx_alloc_ns);
		atomic64_add(alloc_start - start - cpu_sync_ns, &sp->rx_desc_ns);
		atomic64_add(cpu_sync_ns, &sp->rx_sync_cpu_ns);
		atomic64_inc(&sp->rx_samples);
	}
	skb->protocol = eth_type_trans(skb, ndev);
	ndev->stats.rx_packets++;
	ndev->stats.rx_bytes += len;

	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && !sp->seen_rx) {
		sp->seen_rx = true;
		bcm96764_mark(MK_FIRST_RX);
		netdev_info(ndev, "first RX packet, %u bytes (src port %d)\n",
			    len, src_port);
	}

	napi_gro_receive(&sp->napi, skb);
	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(rx_marks))
		bcm96764_mark(0x7A);

out:
	if (cpu_owned) {
		u64 sync_start = copy_start ? ktime_get_ns() : 0;

		dma_sync_single_for_device(sp->dev, dma, SP_DMA_BUFSIZE, DMA_FROM_DEVICE);
		if (sync_start)
			atomic64_add(ktime_get_ns() - sync_start, &sp->rx_sync_device_ns);
	}
	/* Re-arm the descriptor. The hardware overwrites status and length in
	 * place, so restore both to the state sp_init_rx_descs() created.
	 */
	sp_rx_desc_set(sp, idx, dma);
	/* v2.c:586: advance the consumer index by one. The upper half is
	 * read-only, so only the low 16 bits are written back.
	 */
	writel((c_idx + 1) & 0xffff, sp->rdma + RDMA_CINDEX(SP_RX_QUEUE));
	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && !sp->rx_done_once) {
		sp->rx_done_once = true;
		if (!sp->seen_rx)
			bcm96764_mark(0x6F);
	}
	return 0;
}

/* ------------------------------------------------------------------ */
/* TX                                                                 */
/* ------------------------------------------------------------------ */

static bool sp_tx_available(const struct sysport6764 *sp)
{
	return sp->tx_state <= SP_TX_PENDING && !sp->tx_spe_active &&
	       sp_tx_pending(sp) < SP_NUM_TX_BUFS;
}

static void sp_tx_block_queues(struct sysport6764 *sp)
{
	int i;

	if (sp->tx_queues_blocked)
		return;
	sp->tx_queues_blocked = true;
	for (i = 0; i < sp->n_ndevs; i++)
		netif_stop_queue(sp->ndevs[i]);
}

static void sp_tx_wake_queues(struct sysport6764 *sp)
{
	int i;

	if (!sp->tx_queues_blocked || !sp_tx_available(sp))
		return;
	sp->tx_queues_blocked = false;
	for (i = 0; i < sp->n_ndevs; i++) {
		struct net_device *ndev = sp->ndevs[i];
		struct sp_priv *priv = netdev_priv(ndev);

		if (priv->tx_open && netif_running(ndev))
			netif_wake_queue(ndev);
	}
}

static void sp_tx_reclaim_locked(struct sysport6764 *sp, bool from_irq)
{
	unsigned int done;
	u32 v;

	lockdep_assert_held(&sp->tx_lock);
	if (!sp->running)
		return;

	switch (sp->tx_state) {
	case SP_TX_IDLE:
		return;
	case SP_TX_PENDING:
		v = readl(sp->tdma + TDMA_DESC_RING_PC_INDEX(SP_TX_RING));
		done = (u16)((v >> 16) - sp->tx_cons);
		if (done && done <= sp_tx_pending(sp)) {
			if (from_irq) {
				sp->tx_irq_missed = false;
				atomic64_add(done, &sp->tx_irq_completions);
				if (!sp->tx_irq_confirmed) {
					sp->tx_irq_confirmed = true;
					dev_info(sp->dev, "SysPort TX IRQ %d confirmed on CPU%d\n",
						 sp->tx_irq, raw_smp_processor_id());
				}
			} else if (sp->tx_irq_active && !sp->tx_irq_missed) {
				sp->tx_irq_missed = true;
				atomic64_inc(&sp->tx_irq_fallbacks);
			}
			do {
				struct sp_tx_slot *slot = &sp->tx_slots[sp_tx_index(sp->tx_cons++)];

				slot->ndev->stats.tx_packets++;
				slot->ndev->stats.tx_bytes += slot->len;
				if (slot->spe_routed)
					atomic64_inc(&sp->spe_routed_completed);
				if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && !sp->seen_tx) {
					sp->seen_tx = true;
					bcm96764_mark(MK_FIRST_TX);
					netdev_info(slot->ndev, "first TX completed\n");
				}
			} while (--done);
			if (!sp_tx_pending(sp)) {
				sp_spe_stop(sp);
				sp->tx_state = SP_TX_IDLE;
			}
			sp_tx_wake_queues(sp);
		}
		if (sp_tx_pending(sp)) {
			struct sp_tx_slot *oldest = &sp->tx_slots[sp_tx_index(sp->tx_cons)];

			if (time_after(jiffies, oldest->start + msecs_to_jiffies(SP_TX_TIMEOUT_MS))) {
				oldest->ndev->stats.tx_errors++;
				netdev_err(oldest->ndev, "TX descriptor timed out, stopping TDMA\n");
				bcm96764_mark(MK_ERR_TX_STUCK);
				sp_tx_block_queues(sp);
				writel(readl(sp->tdma + TDMA_CONTROL) & ~TDMA_CONTROL_TDMA_EN_M,
				       sp->tdma + TDMA_CONTROL);
				sp->tx_state = SP_TX_STOPPING;
			}
		}
		return;
	case SP_TX_STOPPING:
		/* DMA retains ownership until TDMA acknowledges the stop. */
		if (!(readl(sp->tdma + TDMA_STATUS) & TDMA_STATUS_DISABLED))
			return;
		sp_flush_tx(sp);
		writel(readl(sp->tdma + TDMA_CONTROL) | TDMA_CONTROL_TDMA_EN_M,
		       sp->tdma + TDMA_CONTROL);
		sp->tx_state = SP_TX_STARTING;
		return;
	case SP_TX_STARTING:
		if (readl(sp->tdma + TDMA_STATUS) & (TDMA_STATUS_DISABLED | TDMA_STATUS_INIT_BUSY))
			return;
		sp->tx_state = SP_TX_IDLE;
		sp_tx_wake_queues(sp);
	}
}

static irqreturn_t sp_tx_irq(int irq, void *data)
{
	struct sysport6764 *sp = data;
	void __iomem *intr = sp->intc + SP_TX_INTRL2;
	unsigned long flags;

	spin_lock_irqsave(&sp->tx_lock, flags);
	if (!(readl(intr + SP_INTRL2_STATUS) & SP_TX_DONE)) {
		spin_unlock_irqrestore(&sp->tx_lock, flags);
		return IRQ_NONE;
	}
	writel(SP_TX_DONE, intr + SP_INTRL2_CLEAR);
	readl(intr + SP_INTRL2_STATUS);
	if (sp->tx_irq_active)
		sp_tx_reclaim_locked(sp, true);
	spin_unlock_irqrestore(&sp->tx_lock, flags);
	return IRQ_HANDLED;
}

static ktime_t sp_tx_poll_interval(const struct sysport6764 *sp)
{
	return sp->tx_irq_active && !sp->tx_irq_missed ? ms_to_ktime(SP_TX_IRQ_GRACE_MS) :
	       ns_to_ktime(SP_TX_RECOVERY_US * NSEC_PER_USEC);
}

static enum hrtimer_restart sp_tx_tick(struct hrtimer *timer)
{
	struct sysport6764 *sp = container_of(timer, struct sysport6764, tx_timer);
	enum hrtimer_restart restart = HRTIMER_NORESTART;
	unsigned long flags;

	spin_lock_irqsave(&sp->tx_lock, flags);
	/* A new submit can rearm an expiring timer before we take the lock. */
	if (sp->running && !hrtimer_is_queued(timer)) {
		struct sp_priv *profile = NULL;
		u64 start;

		if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(tx_profile_enabled) &&
		    sp_tx_pending(sp)) {
			struct sp_tx_slot *slot = &sp->tx_slots[sp_tx_index(sp->tx_cons)];

			profile = netdev_priv(slot->ndev);
			start = ktime_get_ns();
		}
		/* Reclaim missed completions while leaving the IRQ armed. */
		sp_tx_reclaim_locked(sp, false);
		if (profile)
			atomic64_add(ktime_get_ns() - start, &profile->tx_poll_ns);
		if (sp->tx_state != SP_TX_IDLE) {
			hrtimer_forward_now(timer, sp_tx_poll_interval(sp));
			restart = HRTIMER_RESTART;
		}
	}
	spin_unlock_irqrestore(&sp->tx_lock, flags);
	return restart;
}

static bool sp_spe_start(struct sysport6764 *sp, unsigned int slot, bool invalidate)
{
	u32 v;

	dma_wmb();
	writel(lower_32_bits(sp->spe_table_pa), sp->spe + SP_SPE_TABLE_LO);
	writel(upper_32_bits(sp->spe_table_pa), sp->spe + SP_SPE_TABLE_HI);
	writel(readl(sp->spe + SP_SPE_CONTROL) | SP_SPE_ENABLE,
	       sp->spe + SP_SPE_CONTROL);
	sp->tx_spe_active = true;
	if (!invalidate)
		return true;

	/* Operation zero invalidates the slot before TDMA can fetch the list. */
	writel(SP_SPE_CACHE_BUSY | slot, sp->spe + SP_SPE_CACHE_CMD);
	if (!readl_poll_timeout_atomic(sp->spe + SP_SPE_CACHE_CMD, v,
				       !(v & SP_SPE_CACHE_BUSY), 1, 100))
		return true;

	dev_warn_ratelimited(sp->dev, "SPE cache invalidate timed out\n");
	sp_spe_stop(sp);
	return false;
}

static u32 sp_spe_probe_word(struct sysport6764 *sp, const struct sk_buff *skb,
			    bool tagged)
{
	const struct ethhdr *eth = (const struct ethhdr *)skb->data;
	unsigned int mark = READ_ONCE(spe_probe_mark);
	struct iphdr ip;

	if (!sp->spe || !mark || skb->mark != mark ||
	    skb->ip_summed == CHECKSUM_PARTIAL ||
	    skb_headlen(skb) < ETH_HLEN + sizeof(ip) ||
	    eth->h_proto != htons(ETH_P_IP))
		return 0;

	memcpy(&ip, skb->data + ETH_HLEN, sizeof(ip));
	if (ip.version != 4 || ip.ihl != 5 || ip.ttl <= 1 ||
	    ntohs(ip.tot_len) < sizeof(ip) ||
	    ntohs(ip.tot_len) > skb->len - ETH_HLEN || ip_is_fragment(&ip))
		return 0;

	if (!sp_spe_start(sp, tagged, true))
		return 0;

	/* One 16-byte fetch block, with the two command words and padding. */
	return BIT(16) | tagged;
}

static void sp_tx_submit(struct sysport6764 *sp, struct net_device *ndev,
			 unsigned int len, u32 spe_word, bool routed)
{
	dma_addr_t pa = sp_tx_pa(sp);
	struct sp_tx_slot *slot = &sp->tx_slots[sp_tx_index(sp->tx_prod)];
	bool idle = sp->tx_state == SP_TX_IDLE;

	lockdep_assert_held(&sp->tx_lock);
	slot->ndev = ndev;
	slot->len = len;
	slot->start = jiffies;
	slot->spe_routed = routed;
	sp->tx_prod++;
	sp->tx_state = SP_TX_PENDING;
	if (!sp_tx_available(sp))
		sp_tx_block_queues(sp);

	/* All four descriptor words go through ring 0's write-port pair. */
	writel(lower_32_bits(pa), sp->tdma + TDMA_WRITE_PORT_LO(SP_TX_RING));
	wmb();
	writel(SP_TXDESC_W1(len) |
	       (upper_32_bits((u64)pa) & SP_DESC_ADDR_HI_MASK),
	       sp->tdma + TDMA_WRITE_PORT_HI(SP_TX_RING));
	wmb();
	writel(spe_word, sp->tdma + TDMA_WRITE_PORT_LO(SP_TX_RING));
	wmb();
	writel(0, sp->tdma + TDMA_WRITE_PORT_HI(SP_TX_RING));
	wmb();
	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(tx_marks))
		bcm96764_mark(0x71);

	if (idle && !hrtimer_is_queued(&sp->tx_timer))
		hrtimer_start(&sp->tx_timer, sp_tx_poll_interval(sp), HRTIMER_MODE_REL);
}

static void sp_write_egress_tag(u8 *d, u16 map)
{
	d[12] = SP_TAG_EGRESS_OPCODE;
	d[13] = 0;
	put_unaligned_be16(map, d + 14);
}

#ifdef NETDEV_HAS_FLOW_XMIT_IPV4
static bool sp_spe_route_start(struct sysport6764 *sp, const u8 *daddr,
			       const u8 *saddr)
{
	const unsigned int ip_word = (ETH_HLEN + SP_TAG_LEN) / 2;
	unsigned int ttl = ip_word + offsetof(struct iphdr, ttl) / 2;
	unsigned int sum = ip_word + offsetof(struct iphdr, check) / 2;
	__be32 commands[8];
	unsigned int i;
	bool changed;

	/* Factory 0x43 replaces a network-order halfword in the frame. */
	for (i = 0; i < ETH_ALEN / 2; i++) {
		commands[i] = cpu_to_be32(0x43800000 | (i << 16) |
					  get_unaligned_be16(daddr + 2 * i));
		commands[i + ETH_ALEN / 2] =
			cpu_to_be32(0x43800000 | ((i + ETH_ALEN / 2) << 16) |
				    get_unaligned_be16(saddr + 2 * i));
	}
	commands[6] = cpu_to_be32(0x4a8080ff | (ttl << 16) | (ttl << 8));
	commands[7] = cpu_to_be32(0xd0800100 | (sum << 16));

	/* The caller holds the TX lock and the one in-flight slot is retired. */
	changed = !sp->spe_route_valid ||
		  memcmp(sp->spe_route_slot, commands, sizeof(commands));
	if (changed)
		memcpy(sp->spe_route_slot, commands, sizeof(commands));
	sp->spe_route_valid = sp_spe_start(sp, SP_SPE_ROUTE_SLOT, changed);
	return sp->spe_route_valid;
}

static bool sp_flow_xmit_ipv4(struct sk_buff *skb, struct net_device *ndev,
			     const u8 *daddr)
{
	const unsigned int l3_offset = ETH_HLEN + SP_TAG_LEN;
	struct sp_priv *priv = netdev_priv(ndev);
	struct sysport6764 *sp = priv->sp;
	unsigned int ip_len, frame_len;
	const struct iphdr *iph;
	unsigned long flags;
	u8 *d;

	if (!READ_ONCE(spe_routed_flow) || !sp->spe || ndev != sp->wan_ndev ||
	    skb->mark || skb->priority || skb_is_gso(skb) ||
	    skb_vlan_tag_present(skb) || skb->ip_summed == CHECKSUM_PARTIAL ||
	    skb->protocol != htons(ETH_P_IP) || skb_network_offset(skb) ||
	    skb_headlen(skb) < sizeof(*iph) || !skb_mac_header_was_set(skb) ||
	    skb_mac_offset(skb) != -ETH_HLEN || skb_headroom(skb) < ETH_HLEN ||
	    !is_valid_ether_addr(daddr) || !is_valid_ether_addr(ndev->dev_addr))
		return false;

	iph = ip_hdr(skb);
	ip_len = ntohs(iph->tot_len);
	if (iph->version != 4 || iph->ihl != 5 || iph->ttl <= 1 ||
	    iph->protocol != IPPROTO_TCP || ip_is_fragment(iph) ||
	    ip_len < sizeof(*iph) + sizeof(struct tcphdr) || ip_len > skb->len ||
	    ip_len > READ_ONCE(ndev->mtu) ||
	    ip_len > SP_MAX_PKT_LEN - ETH_HLEN)
		return false;
	frame_len = max_t(unsigned int, ETH_ZLEN + SP_TAG_LEN, l3_offset + ip_len);

	spin_lock_irqsave(&sp->tx_lock, flags);
	if (!READ_ONCE(sp->running) || sp->tx_state != SP_TX_IDLE ||
	    !priv->tx_open || !netif_running(ndev) || !netif_carrier_ok(ndev) ||
	    netif_queue_stopped(ndev))
		goto fallback;

	d = sp_tx_va(sp);
	memcpy(d, eth_hdr(skb), 2 * ETH_ALEN);
	sp_write_egress_tag(d, priv->dest_map);
	put_unaligned_be16(ETH_P_IP, d + 12 + SP_TAG_LEN);
	if (skb_copy_bits(skb, 0, d + l3_offset, ip_len))
		goto fallback;
	memset(d + l3_offset + ip_len, 0, frame_len - l3_offset - ip_len);

	/* Leave SPE off for ordinary traffic until mixed-mode bypass is verified. */
	if (!sp_spe_route_start(sp, daddr, ndev->dev_addr))
		goto fallback;
	sp_tx_submit(sp, ndev, frame_len, (2 << 16) | SP_SPE_ROUTE_SLOT, true);
	spin_unlock_irqrestore(&sp->tx_lock, flags);
	consume_skb(skb);
	return true;

fallback:
	spin_unlock_irqrestore(&sp->tx_lock, flags);
	return false;
}
#endif

/* __sp_send(), v2.c:454-508. Words 2 and 3 of the 16-byte descriptor go to
 * WRITE_PORT[0].LO / .HI a second time -- not to WRITE_PORT[1], which is what
 * the earlier draft did and which would have fed half a descriptor to ring 1.
 */

static netdev_tx_t sp_xmit(struct sk_buff *skb, struct net_device *ndev)
{
	struct sp_priv *priv = netdev_priv(ndev);
	struct sysport6764 *sp = priv->sp;
	unsigned long flags;
	unsigned int len = skb->len;
	unsigned int frame_len = max_t(unsigned int, len, ETH_ZLEN);
	bool tagged = enet6764_split || brcm_tag_port >= 0;
	bool profile = IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(tx_profile_enabled);
	bool sample;
	u64 start_ns;
	u32 spe_word = 0;
	u8 *d;

	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(tx_marks))
		bcm96764_mark(0x70);

	spin_lock_irqsave(&sp->tx_lock, flags);
	if (unlikely(len < ETH_HLEN || len > SP_MAX_PKT_LEN ||
		     !sp->running || !priv->tx_open))
		goto drop;
	if (!sp_tx_available(sp)) {
		if (profile)
			atomic64_inc(&priv->tx_queue_stalls);
		sp_tx_block_queues(sp);
		spin_unlock_irqrestore(&sp->tx_lock, flags);
		return NETDEV_TX_BUSY;
	}

	sample = profile && !(priv->tx_profile_seq++ & SP_TX_PROFILE_MASK);
	if (sample)
		start_ns = ktime_get_ns();
	d = sp_tx_va(sp);
	if (tagged) {
		u16 map;

		if (enet6764_split) {
			/* WAN -> P0, LAN -> P5 (REPORT.md §2.3); the switch
			 * maps this to the role's netdev via the ingress tag */
			map = priv->dest_map;
		} else if (brcm_tag_port == 99) {
			/* diagnostic rotation: P5, IMP loopback, P0 (run #42) */
			static const u16 maps[3] = { 1u << 5, 1u << 8, 1u << 0 };
			static unsigned int tx_seq;

			map = maps[tx_seq++ % 3];
		} else {
			map = 1u << brcm_tag_port;
		}

		if (likely(!skb_is_nonlinear(skb))) {
			memcpy(d, skb->data, 2 * ETH_ALEN);
			memcpy(d + 2 * ETH_ALEN + SP_TAG_LEN, skb->data + 2 * ETH_ALEN,
			       len - 2 * ETH_ALEN);
		} else if (skb_copy_bits(skb, 0, d, 2 * ETH_ALEN) ||
			   skb_copy_bits(skb, 2 * ETH_ALEN, d + 2 * ETH_ALEN + SP_TAG_LEN,
					 len - 2 * ETH_ALEN)) {
			goto drop;
		}
		sp_write_egress_tag(d, map);
		len += SP_TAG_LEN;
		frame_len += SP_TAG_LEN;
	} else if (likely(!skb_is_nonlinear(skb))) {
		memcpy(d, skb->data, len);
	} else if (skb_copy_bits(skb, 0, d, len)) {
		goto drop;
	}
	if (len < frame_len)
		memset(d + len, 0, frame_len - len);
	if (sample) {
		atomic64_add(ktime_get_ns() - start_ns, &priv->tx_copy_ns);
		atomic64_inc(&priv->tx_samples);
	}
	if (sp->tx_state == SP_TX_IDLE)
		spe_word = sp_spe_probe_word(sp, skb, tagged);
	sp_tx_submit(sp, ndev, frame_len, spe_word, false);

	spin_unlock_irqrestore(&sp->tx_lock, flags);
	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(tx_marks))
		bcm96764_mark(0x72);

	dev_consume_skb_any(skb);
	return NETDEV_TX_OK;

drop:
	ndev->stats.tx_dropped++;
	spin_unlock_irqrestore(&sp->tx_lock, flags);
	dev_kfree_skb_any(skb);
	return NETDEV_TX_OK;
}

static void sp_tx_timeout(struct net_device *ndev, unsigned int txqueue)
{
	struct sp_priv *priv = netdev_priv(ndev);
	struct sysport6764 *sp = priv->sp;
	unsigned long flags;

	netdev_err(ndev, "TX watchdog fired\n");
	spin_lock_irqsave(&sp->tx_lock, flags);
	sp_tx_reclaim_locked(sp, false);
	spin_unlock_irqrestore(&sp->tx_lock, flags);
}

/* ------------------------------------------------------------------ */
/* NAPI / poll tick                                                   */
/* ------------------------------------------------------------------ */

static irqreturn_t sp_rx_irq(int irq, void *data)
{
	struct sysport6764 *sp = data;
	bool first = false;

	spin_lock(&sp->rx_irq_lock);
	if (!(readl(sp->intc + SP_INTRL2_STATUS) & SP_RX_DONE)) {
		spin_unlock(&sp->rx_irq_lock);
		return IRQ_NONE;
	}
	writel(SP_RX_DONE, sp->intc + SP_INTRL2_MASK_SET);
	writel(SP_RX_DONE, sp->intc + SP_INTRL2_CLEAR);
	readl(sp->intc + SP_INTRL2_STATUS);
	if (READ_ONCE(sp->running)) {
		if (!sp->rx_irq_live &&
		    (readl(sp->rdma + RDMA_PINDEX(SP_RX_QUEUE)) & 0xffff) !=
		    (readl(sp->rdma + RDMA_CINDEX(SP_RX_QUEUE)) & 0xffff)) {
			WRITE_ONCE(sp->rx_irq_live, true);
			first = true;
		}
		napi_schedule_irqoff(&sp->napi);
	}
	spin_unlock(&sp->rx_irq_lock);
	if (first)
		dev_info(sp->dev, "SysPort RX IRQ %d confirmed on CPU%d\n",
			 irq, raw_smp_processor_id());
	return IRQ_HANDLED;
}

static int sp_napi_poll(struct napi_struct *napi, int budget)
{
	struct sysport6764 *sp = container_of(napi, struct sysport6764, napi);
	unsigned long flags;
	int work = 0;

	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(rx_marks))
		bcm96764_mark(0x7D);

	while (work < budget) {
		if (sp_rx_one(sp))
			break;
		work++;
	}

	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && budget && work == budget &&
	    READ_ONCE(rx_profile_enabled))
		atomic64_inc(&sp->rx_budget_hits);
	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && work >= budget && !sp->budget_hit) {
		sp->budget_hit = true;
		if (!sp->seen_rx)
			bcm96764_mark(0x6D);
	}
	WRITE_ONCE(sp->busy, work > 0);
	if (work < budget && napi_complete_done(napi, work) && sp->rx_irq > 0) {
		spin_lock_irqsave(&sp->rx_irq_lock, flags);
		if (READ_ONCE(sp->running) && !test_bit(NAPI_STATE_SCHED, &napi->state))
			writel(SP_RX_DONE, sp->intc + SP_INTRL2_MASK_CLEAR);
		spin_unlock_irqrestore(&sp->rx_irq_lock, flags);
	}
	if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(rx_marks))
		bcm96764_mark(0x7E);

	return work;
}

/* poll_us can be changed at runtime through sysfs; clamp it so a value of 0
 * cannot turn hrtimer_forward_now() into an infinite loop.
 */
static u64 sp_poll_ns(void)
{
	unsigned int us = poll_us;

	if (us < 100)
		us = 100;
	return (u64)us * NSEC_PER_USEC;
}

static u64 sp_poll_busy_ns(void)
{
	unsigned int us = poll_busy_us;

	if (us < 5)
		us = 5;
	if (us > poll_us)
		us = poll_us;
	return (u64)us * NSEC_PER_USEC;
}

static enum hrtimer_restart sp_poll_tick(struct hrtimer *t)
{
	struct sysport6764 *sp = container_of(t, struct sysport6764, poll_timer);
	unsigned long flags;
	enum hrtimer_restart restart = HRTIMER_NORESTART;

	if (!READ_ONCE(sp->running))
		return HRTIMER_NORESTART;
	if (!READ_ONCE(sp->rx_irq_live)) {
		if (IS_ENABLED(CUDY_DATAPATH_DEBUG) && READ_ONCE(rx_marks))
			bcm96764_mark(0x7F);
		napi_schedule(&sp->napi);
	}
	spin_lock_irqsave(&sp->tx_lock, flags);
	if (sp->running && !hrtimer_is_queued(t) &&
	    !READ_ONCE(sp->rx_irq_live)) {
		hrtimer_forward_now(t, ns_to_ktime(READ_ONCE(sp->busy) ||
						    READ_ONCE(sp->rx_irq_live) ?
						    sp_poll_busy_ns() : sp_poll_ns()));
		restart = HRTIMER_RESTART;
	}
	spin_unlock_irqrestore(&sp->tx_lock, flags);
	return restart;
}

#ifdef CONFIG_NET_POLL_CONTROLLER
/* Hand the work to NAPI rather than calling sp_rx_one() directly: RX packets
 * are delivered with napi_gro_receive(), which may only run inside a NAPI
 * poll.
 */
static void sp_poll_controller(struct net_device *ndev)
{
	struct sp_priv *priv = netdev_priv(ndev);
	struct sysport6764 *sp = priv->sp;

	napi_schedule(&sp->napi);
}
#endif

/* ------------------------------------------------------------------ */
/* netdev open / stop                                                 */
/* ------------------------------------------------------------------ */

/* Hardware bring-up/down is refcounted: with two netdevs over one
 * SYSTEMPORT, the first open initialises the MAC and the last close stops it
 * (risk R5).
 */
static int sp_hw_up(struct sysport6764 *sp)
{
	int ret;

	if (sp->rx_dma_active) {
		u32 status = readl(sp->rdma + RDMA_STATUS);

		if ((status & (RDMA_STATUS_DISABLED | RDMA_STATUS_DESC_RAM_BUSY)) !=
		    RDMA_STATUS_DISABLED)
			return -EBUSY;
		sp->rx_dma_active = false;
		writel(0, sp->topctrl + TOPCTRL_RX_FLUSH_CNTL);
	}
	if (sp->tx_dma_active) {
		if (!(readl(sp->tdma + TDMA_STATUS) & TDMA_STATUS_DISABLED))
			return -EBUSY;
		sp_flush_tx(sp);
		sp->tx_dma_active = false;
	}

	/* sysport_init(), v2.c:389-391: the switch is opened before the MAC */
	ret = sf2_6764_open(sp->sf2);
	if (ret)
		return ret;

	sp_hw_init(sp);
	if (sp->rx_irq > 0) {
		/* Factory Crossbow selects RDMA source 3 for bit 0 of INTC 0.
		 * INTC 0 is dual bank 0, output 0, hence DT IRQ index 0.
		 */
		writel(U32_MAX, sp->intc + SP_INTRL2_MASK_SET);
		writel(U32_MAX, sp->intc + SP_INTRL2_CLEAR);
		writel(SP_INTC0_RDMA_DONE, sp->intc + SP_INTC0_MAPPING_7_0);
		writel(SP_RDMA_DONE_SINGLE, sp->rdma + SP_RDMA_DONE_CFG);
		WRITE_ONCE(sp->rx_irq_live, false);
	}
	if (sp->tx_irq > 0) {
		void __iomem *intr = sp->intc + SP_TX_INTRL2;

		writel(U32_MAX, intr + SP_INTRL2_MASK_SET);
		writel(U32_MAX, intr + SP_INTRL2_CLEAR);
		writel(SP_TX_TDMA_DONE_SOURCE, sp->intc + SP_TX_MAPPING_7_0);
		sp->tx_irq_confirmed = false;
		sp->tx_irq_missed = false;
	}

	sp->rx_dma_active = true;
	ret = sp_enable_rdma(sp);
	if (ret)
		goto err;
	sp->tx_dma_active = true;
	ret = sp_enable_tdma(sp);
	if (ret)
		goto err;

	usleep_range(100, 200);		/* v2.c:441 */
	netdev_info(sp->napi_ndev, "sysport init done, RDMA 0x%08x TDMA 0x%08x\n",
		    readl(sp->rdma + RDMA_STATUS),
		    readl(sp->tdma + TDMA_STATUS));
	bcm96764_mark(MK_SYSPORT_INIT);

	sp->tx_state = SP_TX_IDLE;
	sp->tx_queues_blocked = false;
	WRITE_ONCE(sp->running, true);
	napi_enable(&sp->napi);
	if (sp->rx_irq > 0) {
		enable_irq(sp->rx_irq);
		if (cpu_online(SP_RX_IRQ_CPU) &&
		    irq_set_affinity(sp->rx_irq, cpumask_of(SP_RX_IRQ_CPU)))
			dev_warn(sp->dev, "cannot place SysPort RX IRQ on CPU1\n");
		writel(SP_RX_DONE, sp->intc + SP_INTRL2_MASK_CLEAR);
	}
	if (sp->tx_irq > 0) {
		void __iomem *intr = sp->intc + SP_TX_INTRL2;

		WRITE_ONCE(sp->tx_irq_active, true);
		enable_irq(sp->tx_irq);
		if (cpu_online(SP_RX_IRQ_CPU) &&
		    irq_set_affinity(sp->tx_irq, cpumask_of(SP_RX_IRQ_CPU)))
			dev_warn(sp->dev, "cannot place SysPort TX IRQ on CPU1\n");
		writel(SP_TX_DONE, intr + SP_INTRL2_MASK_CLEAR);
	}
	hrtimer_start(&sp->poll_timer, ns_to_ktime(sp_poll_ns()),
		      HRTIMER_MODE_REL);
	return 0;

err:
	sp_hw_stop(sp);
	sf2_6764_close(sp->sf2);
	return ret;
}

static void sp_hw_down(struct sysport6764 *sp)
{
	unsigned long flags;

	spin_lock_irqsave(&sp->tx_lock, flags);
	WRITE_ONCE(sp->running, false);
	WRITE_ONCE(sp->tx_irq_active, false);
	if (sp->tx_irq > 0) {
		void __iomem *intr = sp->intc + SP_TX_INTRL2;

		writel(SP_TX_DONE, intr + SP_INTRL2_MASK_SET);
		readl(intr + SP_INTRL2_STATUS);
	}
	spin_unlock_irqrestore(&sp->tx_lock, flags);
	if (sp->tx_irq > 0)
		disable_irq(sp->tx_irq);
	hrtimer_cancel(&sp->tx_timer);
	if (sp->rx_irq > 0) {
		spin_lock_irqsave(&sp->rx_irq_lock, flags);
		writel(SP_RX_DONE, sp->intc + SP_INTRL2_MASK_SET);
		readl(sp->intc + SP_INTRL2_STATUS);
		spin_unlock_irqrestore(&sp->rx_irq_lock, flags);
		disable_irq(sp->rx_irq);
	}
	hrtimer_cancel(&sp->poll_timer);
	napi_disable(&sp->napi);

	sp_hw_stop(sp);
	sf2_6764_close(sp->sf2);
}

/* All scheduling/cancellation is serialized by ndo_open/stop under RTNL.
 * The worker only takes sp->lock then the SF2 lock; it never takes RTNL.
 * Stop cancels it before acquiring sp->lock or restoring switch registers.
 */
static void sp_wan_link_work(struct work_struct *work)
{
	struct sysport6764 *sp = container_of(to_delayed_work(work),
					    struct sysport6764, wan_link_work);
	int state;

	mutex_lock(&sp->lock);
	state = sf2_6764_sync_gphy(sp->sf2);
	WRITE_ONCE(sp->wan_link_state, state);
	if (state >= 0 && (state & 1))
		netif_carrier_on(sp->wan_ndev);
	else
		netif_carrier_off(sp->wan_ndev);
	schedule_delayed_work(&sp->wan_link_work, msecs_to_jiffies(500));
	mutex_unlock(&sp->lock);
}

static bool sp_wan_has_gphy(struct sp_priv *priv)
{
	return enet6764_split && SP_SPLIT_WAN_PORT == 0 &&
	       priv->role == SP_ROLE_WAN;
}

static int sp_get_link_ksettings(struct net_device *ndev,
				 struct ethtool_link_ksettings *cmd)
{
	static const u32 speeds[] = { SPEED_10, SPEED_100, SPEED_1000, SPEED_UNKNOWN };
	struct sp_priv *priv = netdev_priv(ndev);
	int state;

	/* The LAN netdev represents the switch uplink, not a copper PHY. */
	if (!sp_wan_has_gphy(priv))
		return -EOPNOTSUPP;
	ethtool_link_ksettings_add_link_mode(cmd, supported, TP);
	ethtool_link_ksettings_add_link_mode(cmd, supported, Autoneg);
	ethtool_link_ksettings_add_link_mode(cmd, supported, 10baseT_Half);
	ethtool_link_ksettings_add_link_mode(cmd, supported, 10baseT_Full);
	ethtool_link_ksettings_add_link_mode(cmd, supported, 100baseT_Half);
	ethtool_link_ksettings_add_link_mode(cmd, supported, 100baseT_Full);
	ethtool_link_ksettings_add_link_mode(cmd, supported, 1000baseT_Half);
	ethtool_link_ksettings_add_link_mode(cmd, supported, 1000baseT_Full);
	linkmode_copy(cmd->link_modes.advertising, cmd->link_modes.supported);
	cmd->base.port = PORT_TP;
	cmd->base.autoneg = AUTONEG_ENABLE;
	cmd->base.speed = SPEED_UNKNOWN;
	cmd->base.duplex = DUPLEX_UNKNOWN;
	state = READ_ONCE(priv->sp->wan_link_state);
	if (netif_running(ndev) && state >= 0 && (state & 1)) {
		cmd->base.speed = speeds[(state >> 2) & 3];
		cmd->base.duplex = state & 2 ? DUPLEX_FULL : DUPLEX_HALF;
	}
	return 0;
}

static const char sp_stat_names[][ETH_GSTRING_LEN] = {
	"sysport_spe_cache_hits",
	"sysport_spe_cache_misses",
	"sysport_spe_routed_completed",
	"sysport_rx_samples",
	"sysport_rx_desc_ns",
	"sysport_rx_alloc_ns",
	"sysport_rx_copy_ns",
	"sysport_rx_overruns",
	"sysport_rx_budget_hits",
	"sysport_rx_streaming",
	"sysport_rx_sync_cpu_ns",
	"sysport_rx_sync_device_ns",
	"sysport_tx_samples",
	"sysport_tx_copy_ns",
	"sysport_tx_poll_ns",
	"sysport_tx_queue_stalls",
	"sysport_tx_irq_completions",
	"sysport_tx_irq_fallbacks",
	"sysport_tx_ring_size",
};

static int sp_get_sset_count(struct net_device *ndev, int sset)
{
	if (sset != ETH_SS_STATS)
		return -EOPNOTSUPP;
	return ARRAY_SIZE(sp_stat_names);
}

static void sp_get_strings(struct net_device *ndev, u32 sset, u8 *data)
{
	if (sp_get_sset_count(ndev, sset) > 0)
		memcpy(data, sp_stat_names, sizeof(sp_stat_names));
}

static void sp_get_ethtool_stats(struct net_device *ndev,
				struct ethtool_stats *stats, u64 *data)
{
	struct sp_priv *priv = netdev_priv(ndev);
	struct sysport6764 *sp = priv->sp;

	mutex_lock(&sp->lock);
	data[0] = 0;
	data[1] = 0;
	if (sp->spe && sp->running) {
		data[0] = readl(sp->spe + SP_SPE_CACHE_HITS);
		data[1] = readl(sp->spe + SP_SPE_CACHE_MISSES);
	}
	data[2] = atomic64_read(&sp->spe_routed_completed);
	data[3] = atomic64_read(&sp->rx_samples);
	data[4] = atomic64_read(&sp->rx_desc_ns);
	data[5] = atomic64_read(&sp->rx_alloc_ns);
	data[6] = atomic64_read(&sp->rx_copy_ns);
	data[7] = atomic64_read(&sp->rx_overruns);
	data[8] = atomic64_read(&sp->rx_budget_hits);
	data[9] = sp->streaming_rx;
	data[10] = atomic64_read(&sp->rx_sync_cpu_ns);
	data[11] = atomic64_read(&sp->rx_sync_device_ns);
	data[12] = atomic64_read(&priv->tx_samples);
	data[13] = atomic64_read(&priv->tx_copy_ns);
	data[14] = atomic64_read(&priv->tx_poll_ns);
	data[15] = atomic64_read(&priv->tx_queue_stalls);
	data[16] = atomic64_read(&sp->tx_irq_completions);
	data[17] = atomic64_read(&sp->tx_irq_fallbacks);
	data[18] = SP_NUM_TX_BUFS;
	mutex_unlock(&sp->lock);
}

static const struct ethtool_ops sp_ethtool_ops = {
	.get_link = ethtool_op_get_link,
	.get_link_ksettings = sp_get_link_ksettings,
	.get_sset_count = sp_get_sset_count,
	.get_strings = sp_get_strings,
	.get_ethtool_stats = sp_get_ethtool_stats,
};

static int sp_open(struct net_device *ndev)
{
	struct sp_priv *priv = netdev_priv(ndev);
	struct sysport6764 *sp = priv->sp;
	unsigned long flags;
	int ret = 0;

	mutex_lock(&sp->lock);
	if (sp->open_count == 0)
		ret = sp_hw_up(sp);
	if (!ret) {
		sp->open_count++;
		if (sp_wan_has_gphy(priv)) {
			netif_carrier_off(ndev);
			schedule_delayed_work(&sp->wan_link_work, 0);
		} else {
			netif_carrier_on(ndev);
		}
		spin_lock_irqsave(&sp->tx_lock, flags);
		priv->tx_open = true;
		if (sp_tx_available(sp))
			netif_start_queue(ndev);
		else
			netif_stop_queue(ndev);
		spin_unlock_irqrestore(&sp->tx_lock, flags);
	}
	mutex_unlock(&sp->lock);
	return ret;
}

static int sp_stop(struct net_device *ndev)
{
	struct sp_priv *priv = netdev_priv(ndev);
	struct sysport6764 *sp = priv->sp;
	unsigned long flags;

	if (sp_wan_has_gphy(priv))
		cancel_delayed_work_sync(&sp->wan_link_work);
	mutex_lock(&sp->lock);
	if (sp_wan_has_gphy(priv))
		WRITE_ONCE(sp->wan_link_state, 0);
	spin_lock_irqsave(&sp->tx_lock, flags);
	priv->tx_open = false;
	netif_stop_queue(ndev);
	spin_unlock_irqrestore(&sp->tx_lock, flags);
	netif_carrier_off(ndev);
	if (sp->open_count > 0 && --sp->open_count == 0)
		sp_hw_down(sp);
	mutex_unlock(&sp->lock);
	return 0;
}

#ifdef NETDEV_HAS_CUDY_LAN_CLASSIFIER
MODULE_INFO(cudy_lan_classifier, "sysport-lan");

static bool sp_cudy_lan_wired(const struct net_device *ndev)
{
	const struct sp_priv *priv = netdev_priv(ndev);

	return enet6764_split && priv->role == SP_ROLE_LAN;
}
#endif

static const struct net_device_ops sp_netdev_ops = {
#ifdef NETDEV_HAS_CUDY_LAN_CLASSIFIER
	.ndo_cudy_lan_wired	= sp_cudy_lan_wired,
#endif
	.ndo_open		= sp_open,
	.ndo_stop		= sp_stop,
	.ndo_start_xmit		= sp_xmit,
#ifdef NETDEV_HAS_FLOW_XMIT_IPV4
	.ndo_flow_xmit_ipv4	= sp_flow_xmit_ipv4,
#endif
	.ndo_tx_timeout		= sp_tx_timeout,
	.ndo_set_mac_address	= eth_mac_addr,
	.ndo_validate_addr	= eth_validate_addr,
#ifdef CONFIG_NET_POLL_CONTROLLER
	.ndo_poll_controller	= sp_poll_controller,
#endif
};

/* ------------------------------------------------------------------ */
/* probe                                                              */
/* ------------------------------------------------------------------ */

/* Allocate one netdev private area + netdev and register it. The first
 * registered netdev owns the shared NAPI instance. In split mode WAN is
 * registered first so it becomes eth0 and LAN eth1, matching the stock
 * board-db (4lans1wan: ethernetWanPort='eth0').
 */
/* Read the MAC the board was manufactured with. The stock DTB points at it:
 *   mtd-mac-address = <&bdinfo 0xde00>;            (phandle + offset)
 *   mtd-mac-address-increment = <1>;               (WAN port only)
 * so the base address is the LAN MAC and the WAN one is base + 1, exactly the
 * pair the factory firmware puts on the wire. The R77 capture confirmed that
 * bdinfo+0xde00 matches the per-unit value reported by `bdinfo mac`.
 *
 * Shipping a made-up MAC is not acceptable in a release, but it must never
 * prevent the router from booting either: every failure path falls back to the
 * local address above.
 */
static int sp_read_mac_from_mtd(u32 phandle, u32 off, u8 *mac)
{
	struct device_node *part;
	const char *label;
	struct mtd_info *mtd;
	size_t rd = 0;
	int i, ret = -ENOENT;

	part = of_find_node_by_phandle(phandle);
	if (!part)
		return -ENOENT;
	label = of_get_property(part, "label", NULL);

	for (i = 0; i < 16; i++) {
		mtd = get_mtd_device(NULL, i);
		if (IS_ERR(mtd))
			break;
		if (label && mtd->name && !strcmp(mtd->name, label)) {
			ret = mtd_read(mtd, off, ETH_ALEN, &rd, mac);
			put_mtd_device(mtd);
			ret = (ret || rd != ETH_ALEN ||
			       !is_valid_ether_addr(mac)) ? -EINVAL : 0;
			break;
		}
		put_mtd_device(mtd);
	}
	of_node_put(part);
	return ret;
}

static int sp_factory_mac(bool with_increment, u8 *mac)
{
	struct device_node *ports, *port;
	const __be32 *prop;
	u8 buf[ETH_ALEN];
	int len, ret = -ENOENT;

	for_each_node_by_name(ports, "ports") {
		for_each_available_child_of_node(ports, port) {
			u32 phandle, off, inc = 0;

			prop = of_get_property(port, "mtd-mac-address", &len);
			if (!prop || len < 8)
				continue;
			phandle = be32_to_cpup(prop);
			off = be32_to_cpup(prop + 1);
			of_property_read_u32(port, "mtd-mac-address-increment",
					     &inc);
			ret = sp_read_mac_from_mtd(phandle, off, buf);
			if (ret)
				continue;	/* the iterator drops the ref */
			of_node_put(port);
			if (with_increment)
				eth_addr_add(buf, inc);
			memcpy(mac, buf, ETH_ALEN);
			of_node_put(ports);
			return 0;
		}
	}
	return ret;
}

static int sp_register_netdev(struct sysport6764 *sp, int role, const u8 *mac)
{
	struct net_device *ndev;
	struct sp_priv *priv;
	u8 factory[ETH_ALEN];
	int ret;

	ndev = devm_alloc_etherdev(sp->dev, sizeof(*priv));
	if (!ndev)
		return -ENOMEM;

	SET_NETDEV_DEV(ndev, sp->dev);
	priv = netdev_priv(ndev);
	priv->sp = sp;
	priv->ndev = ndev;
	priv->role = role;
	priv->dest_map = 1u << (role == SP_ROLE_WAN ? SP_SPLIT_WAN_PORT :
						      SP_SPLIT_LAN_PORT);

	if (!sp_factory_mac(role == SP_ROLE_WAN, factory)) {
		dev_info(sp->dev, "%s: factory MAC %pM\n",
			 role == SP_ROLE_WAN ? "WAN" : "LAN", factory);
		mac = factory;
	} else {
		dev_info(sp->dev, "%s: factory MAC unavailable, using %pM\n",
			 role == SP_ROLE_WAN ? "WAN" : "LAN", mac);
	}
	eth_hw_addr_set(ndev, mac);
	ndev->netdev_ops = &sp_netdev_ops;
	ndev->ethtool_ops = &sp_ethtool_ops;
	ndev->watchdog_timeo = msecs_to_jiffies(2000);
	ndev->mtu = ETH_DATA_LEN;
	ndev->max_mtu = SP_MAX_PKT_LEN - ETH_HLEN - ETH_FCS_LEN;

	/* one NAPI instance for the shared RX ring (R6): RX delivery picks
	 * the netdev from the ingress tag, not from the NAPI owner */
	if (sp->n_ndevs == 0) {
		sp->napi_ndev = ndev;
		netif_napi_add(ndev, &sp->napi, sp_napi_poll);
	}

	ret = register_netdev(ndev);
	if (ret) {
		dev_err(sp->dev, "register_netdev failed (%d)\n", ret);
		if (sp->n_ndevs == 0) {
			netif_napi_del(&sp->napi);
			sp->napi_ndev = NULL;
		}
		bcm96764_mark(MK_ERR_NETDEV);
		return ret;
	}

	sp->ndevs[sp->n_ndevs++] = ndev;
	if (role == SP_ROLE_WAN)
		sp->wan_ndev = ndev;
	else
		sp->lan_ndev = ndev;

	dev_info(sp->dev,
		 "BCM6764 SYSTEMPORT registered as %s, MAC %pM, role %s, dest map 0x%04x\n",
		 ndev->name, ndev->dev_addr,
		 role == SP_ROLE_WAN ? "WAN" : "LAN", priv->dest_map);
	return 0;
}

/* Reverse of sp_register_netdev(): used by remove() and by the probe error
 * path when the second netdev cannot be registered. */
static void sp_unregister_netdevs(struct sysport6764 *sp)
{
	int i;

	for (i = sp->n_ndevs - 1; i >= 0; i--)
		unregister_netdev(sp->ndevs[i]);
	if (sp->napi_ndev)
		netif_napi_del(&sp->napi);
	sp->n_ndevs = 0;
	sp->napi_ndev = NULL;
	sp->wan_ndev = NULL;
	sp->lan_ndev = NULL;
}

static int sysport6764_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct sysport6764 *sp;
	struct sf2_6764 *sf2;
	struct resource *spe, *intc;
	int ret, i;

	bcm96764_mark(0x6C);	/* sysport probe entered */
	sf2 = sf2_6764_get();
	if (!sf2) {
		bcm96764_mark(0xF1);	/* sysport probe deferred: sf2 not ready */
		return -EPROBE_DEFER;
	}

	sp = devm_kzalloc(dev, sizeof(*sp), GFP_KERNEL);
	if (!sp)
		return -ENOMEM;
	sp->dev = dev;
	sp->sf2 = sf2;
	sp->tag_fmt = tag_fmt;
	spin_lock_init(&sp->tx_lock);
	spin_lock_init(&sp->rx_irq_lock);
	mutex_init(&sp->lock);
	INIT_DELAYED_WORK(&sp->wan_link_work, sp_wan_link_work);

	/* Stock DTB node systemport@0x340000, reg-names
	 * "systemport-rbuf-base","systemport-rdma-base","systemport-tdma-base",
	 * "systemport-topctrl-base". There is no GIB, UMAC or IPA window on
	 * this SoC, so the corresponding reference blocks are skipped.
	 */
	sp->rbuf = devm_platform_ioremap_resource_byname(pdev, "systemport-rbuf-base");
	if (IS_ERR(sp->rbuf))
		goto err_map;
	sp->rdma = devm_platform_ioremap_resource_byname(pdev, "systemport-rdma-base");
	if (IS_ERR(sp->rdma))
		goto err_map;
	sp->tdma = devm_platform_ioremap_resource_byname(pdev, "systemport-tdma-base");
	if (IS_ERR(sp->tdma))
		goto err_map;
	sp->topctrl = devm_platform_ioremap_resource_byname(pdev, "systemport-topctrl-base");
	if (IS_ERR(sp->topctrl))
		goto err_map;

	/* Older DTBs have neither window. Keep both under the DMA owner's
	 * lifetime so an offload provider cannot claim them independently.
	 */
	spe = platform_get_resource_byname(pdev, IORESOURCE_MEM, "systemport-spe-base");
	intc = platform_get_resource_byname(pdev, IORESOURCE_MEM, "systemport-intc-base");
	if (spe || intc) {
		if (!spe || !intc || resource_size(spe) < SP_SPE_CACHE_HITS + sizeof(u32))
			return dev_err_probe(dev, -EINVAL, "incomplete SysPort offload resources\n");
		sp->spe = devm_ioremap_resource(dev, spe);
		if (IS_ERR(sp->spe))
			return PTR_ERR(sp->spe);
		sp->intc = devm_ioremap_resource(dev, intc);
		if (IS_ERR(sp->intc))
			return PTR_ERR(sp->intc);
	}

	ret = dma_set_mask_and_coherent(dev, DMA_BIT_MASK(32));
	if (ret) {
		dev_err(dev, "no 32-bit DMA mask\n");
		bcm96764_mark(MK_ERR_SP_DMA);
		return ret;
	}

	if (of_property_read_bool(dev->of_node, "cudy,streaming-rx")) {
		ret = sp_alloc_streaming_rx(sp);
		if (ret)
			dev_warn(dev, "streaming RX setup failed (%d), using coherent buffers\n", ret);
		else {
			sp->streaming_rx = true;
			dev_info(dev, "SysPort RX uses streaming DMA buffers\n");
		}
	}
	sp->dma_len = SP_NUM_TX_BUFS * SP_DMA_BUFSIZE;
	if (!sp->streaming_rx)
		sp->dma_len += SP_NUM_RX_BUFS * SP_DMA_BUFSIZE;
	if (sp->spe)
		sp->dma_len += SP_SPE_SLOTS * SP_SPE_SLOT_SIZE;
	sp->dma_va = dma_alloc_coherent(dev, sp->dma_len, &sp->dma_pa, GFP_KERNEL);
	if (!sp->dma_va) {
		dev_err(dev, "cannot allocate %zu bytes of DMA memory\n",
			sp->dma_len);
		bcm96764_mark(MK_ERR_SP_DMA);
		return -ENOMEM;
	}
	ret = devm_add_action_or_reset(dev, sp_free_coherent, sp);
	if (ret)
		return ret;
	if (upper_32_bits((u64)sp->dma_pa +
			  sp->dma_len - 1) > SP_DESC_ADDR_HI_MASK) {
		dev_err(dev, "DMA buffer at 0x%llx is outside the descriptor's address range\n",
			(unsigned long long)sp->dma_pa);
		bcm96764_mark(MK_ERR_SP_DMA);
		return -ERANGE;
	}
	if (sp->spe) {
		size_t table_offset = sp->dma_len - SP_SPE_SLOTS * SP_SPE_SLOT_SIZE;
		u8 *table = (u8 *)sp->dma_va + table_offset;

		sp->spe_table_pa = sp->dma_pa + table_offset;
		sp->spe_route_slot = (__be32 *)(table + SP_SPE_ROUTE_SLOT * SP_SPE_SLOT_SIZE);
		memset(table, 0xff, SP_SPE_SLOTS * SP_SPE_SLOT_SIZE);
		for (i = 0; i < SP_SPE_PROBE_SLOTS; i++) {
			unsigned int ip_offset = ETH_HLEN + i * SP_TAG_LEN;
			__be32 *slot = (__be32 *)(table + i * SP_SPE_SLOT_SIZE);
			unsigned int ttl = (ip_offset + offsetof(struct iphdr, ttl)) / 2;
			unsigned int sum = (ip_offset + offsetof(struct iphdr, check)) / 2;

			slot[0] = cpu_to_be32(0x4a8080ff | (ttl << 16) | (ttl << 8));
			slot[1] = cpu_to_be32(0xd0800100 | (sum << 16));
		}
	}
	dev_info(dev, "DMA buffers: %zu bytes at pa 0x%llx\n", sp->dma_len,
		 (unsigned long long)sp->dma_pa);

	/* v2.c:909: the switch is initialised from the sysport probe */
	ret = sf2_6764_init(sf2);
	if (ret) {
		dev_err(dev, "switch init failed (%d)\n", ret);
		return ret;
	}

	hrtimer_init(&sp->poll_timer, CLOCK_MONOTONIC, HRTIMER_MODE_REL);
	sp->poll_timer.function = sp_poll_tick;
	if (sp->intc && resource_size(intc) >= SP_INTC0_MAPPING_7_0 + sizeof(u32)) {
		ret = platform_get_irq_byname_optional(pdev, SP_RX_IRQ_NAME);
		if (ret == -EPROBE_DEFER)
			return ret;
		if (ret > 0) {
			int irq = ret;

			ret = devm_request_irq(dev, irq, sp_rx_irq, IRQF_NO_AUTOEN,
					       "sysport-rx", sp);
			if (!ret) {
				sp->rx_irq = irq;
			} else {
				dev_warn(dev, "SysPort RX IRQ unavailable (%d), polling\n", ret);
			}
		}
	}

	hrtimer_init(&sp->tx_timer, CLOCK_MONOTONIC, HRTIMER_MODE_REL);
	sp->tx_timer.function = sp_tx_tick;
	if (tx_irq_enabled && sp->intc &&
	    resource_size(intc) >= SP_TX_MAPPING_7_0 + sizeof(u32)) {
		ret = platform_get_irq_byname_optional(pdev, SP_TX_IRQ_NAME);
		if (ret == -EPROBE_DEFER)
			return ret;
		if (ret > 0) {
			int irq = ret;

			ret = devm_request_irq(dev, irq, sp_tx_irq, IRQF_NO_AUTOEN,
					       "sysport-tx", sp);
			if (!ret)
				sp->tx_irq = irq;
			else
				dev_warn(dev, "SysPort TX IRQ unavailable (%d), polling\n", ret);
		}
	}

	if (enet6764_split) {
		u8 mac[ETH_ALEN];

		memcpy(mac, sp_mac_addr, ETH_ALEN);
		ret = sp_register_netdev(sp, SP_ROLE_WAN, mac);
		if (ret)
			return ret;
		mac[ETH_ALEN - 1]++;	/* LAN = WAN MAC + 1 */
		ret = sp_register_netdev(sp, SP_ROLE_LAN, mac);
		if (ret) {
			sp_unregister_netdevs(sp);
			return ret;
		}
	} else {
		ret = sp_register_netdev(sp, SP_ROLE_LAN, sp_mac_addr);
		if (ret)
			return ret;
	}

	platform_set_drvdata(pdev, sp);
	for (i = 0; i < sp->n_ndevs; i++)
		netif_carrier_off(sp->ndevs[i]);

	dev_info(dev, "WAN/LAN split %s\n",
		 enet6764_split ? "enabled" : "disabled");
	bcm96764_mark(MK_NETDEV_OK);
	return 0;

err_map:
	dev_err(dev, "cannot map one of the systemport register windows\n");
	bcm96764_mark(MK_ERR_SP_MAP);
	return -ENXIO;
}

static void sysport6764_remove(struct platform_device *pdev)
{
	struct sysport6764 *sp = platform_get_drvdata(pdev);

	sp_unregister_netdevs(sp);
}

static const struct of_device_id sysport6764_of_match[] = {
	{ .compatible = "brcm,bcmbca-systemport-v2.0" },
	{ }
};
MODULE_DEVICE_TABLE(of, sysport6764_of_match);

struct platform_driver sysport6764_driver = {
	.probe	= sysport6764_probe,
	.remove_new = sysport6764_remove,
	.driver	= {
		.name		= "sysport6764",
		.of_match_table	= sysport6764_of_match,
	},
};

/* ------------------------------------------------------------------ */
/* module                                                             */
/* ------------------------------------------------------------------ */

/*
 * All three platform drivers live in one module and are registered in
 * dependency order, so there is no insmod ordering to get wrong. Each probe
 * still returns -EPROBE_DEFER if its dependency is somehow not bound yet.
 */
static struct platform_driver * const enet6764_drivers[] = {
	&pmc6764_driver,
	&sf2_6764_driver,
	&sysport6764_driver,
};

static int __init enet6764_init(void)
{
	/* wan_port_sel defaults to "the default WAN port"; when only wan_port
	 * was given (WR3600H), make the register follow it instead of silently
	 * steering the manager port at the internal GPHY. */
	if (enet6764_wan_port_sel ==
	    (SF2_EN_MAN_TO_WAN | (1u << SP_SPLIT_WAN_PORT_DEFAULT)) &&
	    enet6764_wan_port != SP_SPLIT_WAN_PORT_DEFAULT)
		enet6764_wan_port_sel = SF2_EN_MAN_TO_WAN |
					(1u << enet6764_wan_port);

	return platform_register_drivers(enet6764_drivers,
					 ARRAY_SIZE(enet6764_drivers));
}
module_init(enet6764_init);

static void __exit enet6764_exit(void)
{
	platform_unregister_drivers(enet6764_drivers,
				    ARRAY_SIZE(enet6764_drivers));
}
module_exit(enet6764_exit);

MODULE_DESCRIPTION("Broadcom BCM6764 SYSTEMPORT + SF2 Ethernet bring-up driver");
MODULE_LICENSE("GPL");
