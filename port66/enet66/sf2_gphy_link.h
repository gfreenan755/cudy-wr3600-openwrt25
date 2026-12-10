/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef CUDY_SF2_GPHY_LINK_H
#define CUDY_SF2_GPHY_LINK_H

/* GPL phy_drv_brcm.c:brcm_read_status(), AUXSTAT register 0x19.
 * Return SF2 P0 override: override | speed | duplex | link, no pause.
 * Unknown negotiated modes must leave the MAC down.
 */
static inline unsigned int sf2_gphy_override(unsigned int aux)
{
	if (!(aux & 0x0004))
		return 0x40;
	switch ((aux >> 8) & 7) {
	case 1: return 0x41; /* 10 half */
	case 2: return 0x43; /* 10 full */
	case 3: return 0x45; /* 100 half */
	case 5: return 0x47; /* 100 full */
	case 6: return 0x49; /* 1000 half */
	case 7: return 0x4b; /* 1000 full */
	default: return 0x40;
	}
}

#endif
