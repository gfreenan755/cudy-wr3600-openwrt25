// SPDX-License-Identifier: GPL-2.0-only
/*
 * BCM6764 CPU temperature sensor.
 * The status word and ADC conversion come from Cudy's R77 GPL sources,
 * bcm_thermal_old.c and pmc_drv.c.
 */

#include <linux/bits.h>
#include <linux/device.h>
#include <linux/err.h>
#include <linux/io.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/platform_device.h>
#include <linux/slab.h>
#include <linux/thermal.h>

#define BCM6764_TEMP_VALID	BIT(31)
#define BCM6764_TEMP_ADC_MASK	GENMASK(9, 0)

struct bcm6764_thermal {
	void __iomem *reg;
};

static int bcm6764_thermal_get_temp(struct thermal_zone_device *zone, int *temp)
{
	struct bcm6764_thermal *sensor = thermal_zone_device_priv(zone);
	u32 status = readl(sensor->reg);
	int adc;

	if (!(status & BCM6764_TEMP_VALID))
		return -EAGAIN;

	adc = status & BCM6764_TEMP_ADC_MASK;
	*temp = (45000000 - 54956 * adc) / 100;
	return 0;
}

static struct thermal_zone_device_ops bcm6764_thermal_ops = {
	.get_temp = bcm6764_thermal_get_temp,
};

static void bcm6764_thermal_unregister(void *zone)
{
	thermal_zone_device_unregister(zone);
}

static int bcm6764_thermal_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct bcm6764_thermal *sensor;
	struct thermal_zone_device *zone;
	int ret;

	sensor = devm_kzalloc(dev, sizeof(*sensor), GFP_KERNEL);
	if (!sensor)
		return -ENOMEM;

	sensor->reg = devm_platform_ioremap_resource_byname(pdev, "bac_cpu_therm_temp");
	if (IS_ERR(sensor->reg))
		return PTR_ERR(sensor->reg);

	/* A tripless zone also gets the standard hwmon attributes. */
	zone = thermal_tripless_zone_device_register("bcm6764-cpu", sensor,
						    &bcm6764_thermal_ops, NULL);
	if (IS_ERR(zone))
		return dev_err_probe(dev, PTR_ERR(zone), "cannot register thermal zone\n");

	ret = devm_add_action_or_reset(dev, bcm6764_thermal_unregister, zone);
	if (ret)
		return ret;

	return thermal_zone_device_enable(zone);
}

static const struct of_device_id bcm6764_thermal_of_match[] = {
	{ .compatible = "brcm,bcm6764-thermal" },
	{ }
};
MODULE_DEVICE_TABLE(of, bcm6764_thermal_of_match);

static struct platform_driver bcm6764_thermal_driver = {
	.probe = bcm6764_thermal_probe,
	.driver = {
		.name = "bcm6764-thermal",
		.of_match_table = bcm6764_thermal_of_match,
	},
};
module_platform_driver(bcm6764_thermal_driver);

MODULE_DESCRIPTION("Broadcom BCM6764 CPU temperature sensor");
MODULE_LICENSE("GPL");
