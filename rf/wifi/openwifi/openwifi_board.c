// SPDX-License-Identifier: GPL-2.0-only
// SPDX-FileCopyrightText: 2026 D. Kevin Cameron
/*
 * The board under openwifi's Linux driver, for User Mode Linux: openwifi's blocks are at the other end of a socket.
 * This file is a part of a kernel and has the kernel's license, not that of stat-sim.
 *
 *   registers     0x83c00000 .. 0x83c5ffff: each access is a message, and Linux stands still until it is answered
 *   interrupts    a second connection wakes Linux; it then asks which lines there were
 *   DMA           two channels, a stand-in for Xilinx's engine and its driver: 0 from the receiver into a ring of buffers,
 *                 a packet in each; 1 to the transmitter
 *   AD9361        a stand-in for Analog Devices' driver: found, content, and without effect
 *
 * "openwifi=<path>" on the command line is the socket.  Messages, both ways: struct owb_msg, then len octets.
 */
#include <linux/clk.h>
#include <linux/clk-provider.h>
#include <linux/clkdev.h>
#include <linux/dmaengine.h>
#include <linux/interrupt.h>
#include <linux/io.h>
#include <linux/irqdomain.h>
#include <linux/logic_iomem.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/of_dma.h>
#include <linux/platform_device.h>
#include <linux/slab.h>
#include <linux/spi/spi.h>
#include <linux/time-internal.h>
#include <linux/iio/iio.h>
#include <linux/leds.h>
#include <net/mac80211.h>
#include <irq_kern.h>
#include <os.h>
#define IIO_AD9361_USE_PRIVATE_H_
#include <../../drivers/iio/adc/ad9361_regs.h>
#include <../../drivers/iio/adc/ad9361.h>
#include <../../drivers/iio/adc/ad9361_private.h>
#include <../../drivers/iio/frequency/cf_axi_dds.h>
#include "../../../dma/dmaengine.h"
#include "hw_def.h"
#include "sdr.h"

enum { OWB_WRITE = 1, OWB_READ, OWB_SEND, OWB_EVENTS };
struct owb_msg {
	u32 op, addr, value, len;
};

#define OWB_BASE 0x83c00000
#define OWB_SIZE 0x60000

static char *owb_path = "";
static int owb_bus = -1, owb_wake = -1;
static struct irq_domain *owb_domain;

static int __init owb_setup(char *s)
{
	owb_path = s;
	return 1;
}
__setup("openwifi=", owb_setup);

static void owb_all(int fd, void *buf, int n, bool out)
{
	while (n > 0) {
		int r = out ? os_write_file(fd, buf, n) : os_read_file(fd, buf, n);

		if (r == -EINTR || r == -EAGAIN)
			continue;
		if (r <= 0)
			panic("openwifi: the other end of the board is gone (%d)\n", r);
		buf += r;
		n -= r;
	}
}

/* A message and its answer; an answer's octets go to `in`, which has room for them */
static struct owb_msg owb_ask(u32 op, u32 addr, u32 value, void *out, u32 len, void *in, u32 room)
{
	struct owb_msg m = { op, addr, value, len };
	unsigned long flags;

	local_irq_save(flags);
	block_signals_hard();
	owb_all(owb_bus, &m, sizeof(m), true);
	if (len)
		owb_all(owb_bus, out, len, true);
	owb_all(owb_bus, &m, sizeof(m), false);
	if (m.len > room)
		panic("openwifi: an answer of %u octets, room for %u\n", m.len, room);
	if (m.len)
		owb_all(owb_bus, in, m.len, false);
	unblock_signals_hard();
	local_irq_restore(flags);
	return m;
}

/* ---- registers */
static unsigned long owb_read(void *priv, unsigned int offset, int size)
{
	return owb_ask(OWB_READ, offset, 0, NULL, 0, NULL, 0).value;
}

static void owb_write(void *priv, unsigned int offset, int size, unsigned long v)
{
	owb_ask(OWB_WRITE, offset, v, NULL, 0, NULL, 0);
}

static const struct logic_iomem_ops owb_io = { .read = owb_read, .write = owb_write };

static long owb_map(unsigned long offset, size_t size, const struct logic_iomem_ops **ops, void **priv)
{
	*ops = &owb_io;
	return offset;
}

static const struct logic_iomem_region_ops owb_region = { .map = owb_map };
static struct resource owb_resource = {
	.name = "openwifi", .start = OWB_BASE, .end = OWB_BASE + OWB_SIZE - 1, .flags = IORESOURCE_MEM,
};

/* ---- DMA */
struct owb_chan {
	struct dma_chan chan;
	struct dma_async_tx_descriptor desc;
	dma_addr_t at;
	size_t len, period, next;
	bool cyclic, pending, runs;
};

static struct owb_chan owb_chans[2];
static struct dma_device owb_dma;
static u8 owb_packet[65536];

static struct owb_chan *owb_of(struct dma_chan *c)
{
	return container_of(c, struct owb_chan, chan);
}

static dma_cookie_t owb_submit(struct dma_async_tx_descriptor *d)
{
	struct owb_chan *c = owb_of(d->chan);

	c->pending = true;
	return dma_cookie_assign(d);
}

static struct dma_async_tx_descriptor *owb_prep(struct owb_chan *c, dma_addr_t at, size_t len, size_t period, bool cyclic)
{
	c->at = at;
	c->len = len;
	c->period = period;
	c->cyclic = cyclic;
	c->next = 0;
	dma_async_tx_descriptor_init(&c->desc, &c->chan);
	c->desc.tx_submit = owb_submit;
	return &c->desc;
}

static struct dma_async_tx_descriptor *owb_prep_cyclic(struct dma_chan *chan, dma_addr_t at, size_t len, size_t period,
						       enum dma_transfer_direction dir, unsigned long flags)
{
	return owb_prep(owb_of(chan), at, len, period, true);
}

static struct dma_async_tx_descriptor *owb_prep_sg(struct dma_chan *chan, struct scatterlist *sg, unsigned int n,
						   enum dma_transfer_direction dir, unsigned long flags, void *context)
{
	return n == 1 ? owb_prep(owb_of(chan), sg_dma_address(sg), sg_dma_len(sg), 0, false) : NULL;
}

static void owb_issue(struct dma_chan *chan)
{
	struct owb_chan *c = owb_of(chan);

	if (!c->pending)
		return;
	c->pending = false;
	if (c->cyclic)
		c->runs = true;
	else
		owb_ask(OWB_SEND, 0, 0, phys_to_virt(c->at), c->len, NULL, 0);
	dma_cookie_complete(&c->desc);
}

static enum dma_status owb_status(struct dma_chan *chan, dma_cookie_t cookie, struct dma_tx_state *state)
{
	return dma_cookie_status(chan, cookie, state);
}

static int owb_terminate(struct dma_chan *chan)
{
	owb_of(chan)->runs = owb_of(chan)->pending = false;
	return 0;
}

static int owb_alloc(struct dma_chan *chan)
{
	dma_cookie_init(chan);
	return 1;
}

static void owb_free(struct dma_chan *chan)
{
	owb_terminate(chan);
}

static struct dma_chan *owb_xlate(struct of_phandle_args *a, struct of_dma *d)
{
	return a->args_count == 1 && a->args[0] < 2 ? dma_get_slave_channel(&owb_chans[a->args[0]].chan) : NULL;
}

static int owb_dma_probe(struct platform_device *p)
{
	int i, rc;

	dma_set_mask_and_coherent(&p->dev, DMA_BIT_MASK(32));
	INIT_LIST_HEAD(&owb_dma.channels);
	for (i = 0; i < 2; i++) {
		owb_chans[i].chan.device = &owb_dma;
		list_add_tail(&owb_chans[i].chan.device_node, &owb_dma.channels);
	}
	dma_cap_set(DMA_SLAVE, owb_dma.cap_mask);
	dma_cap_set(DMA_CYCLIC, owb_dma.cap_mask);
	dma_cap_set(DMA_PRIVATE, owb_dma.cap_mask);
	owb_dma.dev = &p->dev;
	owb_dma.device_alloc_chan_resources = owb_alloc;
	owb_dma.device_free_chan_resources = owb_free;
	owb_dma.device_prep_dma_cyclic = owb_prep_cyclic;
	owb_dma.device_prep_slave_sg = owb_prep_sg;
	owb_dma.device_issue_pending = owb_issue;
	owb_dma.device_tx_status = owb_status;
	owb_dma.device_terminate_all = owb_terminate;
	owb_dma.src_addr_widths = owb_dma.dst_addr_widths = BIT(DMA_SLAVE_BUSWIDTH_8_BYTES);
	owb_dma.directions = BIT(DMA_DEV_TO_MEM) | BIT(DMA_MEM_TO_DEV);
	rc = dma_async_device_register(&owb_dma);
	return rc ? rc : of_dma_controller_register(p->dev.of_node, owb_xlate, NULL);
}

/* ---- interrupts */
static void owb_woken(int irq, int fd, void *data, struct time_travel_event *ev)
{
	u8 c;

	while (os_read_file(fd, &c, 1) == 1) {
		time_travel_add_irq_event(ev);
		os_write_file(fd, &c, 1);
	}
}

/* An answer to OWB_EVENTS is one thing: value 0 nothing, 1 the interrupt line `addr`, 2 a packet received */
static irqreturn_t owb_interrupt(int irq, void *data)
{
	struct owb_chan *rx = &owb_chans[0];

	while (1) {
		struct owb_msg m = owb_ask(OWB_EVENTS, 0, 0, NULL, 0, owb_packet, sizeof(owb_packet));

		if (!m.value)
			return IRQ_HANDLED;
		if (m.value == 1) {
			generic_handle_domain_irq(owb_domain, m.addr);
		} else if (rx->runs) {
			memcpy(phys_to_virt(rx->at + rx->next), owb_packet, min_t(size_t, m.len, rx->period));
			rx->next = (rx->next + rx->period) % rx->len;
		}
	}
}

static void owb_nothing(struct irq_data *d)
{
}

static struct irq_chip owb_chip = { .name = "openwifi", .irq_mask = owb_nothing, .irq_unmask = owb_nothing, .irq_ack = owb_nothing };

static int owb_irq_map(struct irq_domain *d, unsigned int irq, irq_hw_number_t line)
{
	irq_set_chip_and_handler(irq, &owb_chip, handle_simple_irq);
	return 0;
}

static const struct irq_domain_ops owb_irq_ops = { .map = owb_irq_map, .xlate = irq_domain_xlate_onecell };

/* ---- the AD9361 */
static struct ad9361_rf_phy_state owb_phy_state;
static struct ad9361_rf_phy owb_phy = { .state = &owb_phy_state };
static u32 owb_atten[3];

struct ad9361_rf_phy *ad9361_spi_to_phy(struct spi_device *spi) { owb_phy.spi = spi; return &owb_phy; }
int ad9361_do_calib_run(struct ad9361_rf_phy *phy, u32 cal, int arg) { return 0; }
int cf_axi_dds_datasel(struct cf_axi_dds_state *st, int channel, enum dds_data_select sel) { return 0; }
int ad9361_tx_mute(struct ad9361_rf_phy *phy, u32 state) { return 0; }
int ad9361_ctrl_outs_setup(struct ad9361_rf_phy *phy, struct ctrl_outs_control *ctrl) { return 0; }
int ad9361_spi_read(struct spi_device *spi, u32 reg) { return 0; }
int ad9361_get_tx_atten(struct ad9361_rf_phy *phy, u32 tx) { return tx < 3 ? owb_atten[tx] : 0; }
int ad9361_set_trx_clock_chain_freq(struct ad9361_rf_phy *phy, unsigned long freq) { return 0; }
int ad9361_update_rf_bandwidth(struct ad9361_rf_phy *phy, u32 rx, u32 tx) { return 0; }
int ad9361_set_tx_atten(struct ad9361_rf_phy *phy, u32 mdb, bool tx1, bool tx2, bool immed)
{
	if (tx1)
		owb_atten[1] = mdb;
	if (tx2)
		owb_atten[2] = mdb;
	return 0;
}

static int owb_phy_probe(struct spi_device *spi)
{
	spi_set_drvdata(spi, &owb_phy);
	return 0;
}

static int owb_transfer(struct spi_controller *c, struct spi_device *s, struct spi_transfer *t)
{
	return 0;
}

static int owb_spi_probe(struct platform_device *p)
{
	struct spi_controller *c = devm_spi_alloc_host(&p->dev, 0);

	if (!c)
		return -ENOMEM;
	c->dev.of_node = p->dev.of_node;
	c->num_chipselect = 1;
	c->transfer_one = owb_transfer;
	return devm_spi_register_controller(&p->dev, c);
}

static int owb_dds_probe(struct platform_device *p)
{
	static struct cf_axi_dds_chip_info info = { .name = "openwifi_board" };
	struct iio_dev *d = devm_iio_device_alloc(&p->dev, sizeof(struct cf_axi_dds_state));

	if (!d)
		return -ENOMEM;
	((struct cf_axi_dds_state *)iio_priv(d))->chip_info = &info;
	platform_set_drvdata(p, d);
	return 0;
}

#define OWB_DRIVER(x, what)									\
	static const struct of_device_id owb_##x##_ids[] = { { .compatible = what }, {} };	\
	static struct platform_driver owb_##x##_driver = {					\
		.probe = owb_##x##_probe, .driver = { .name = what, .of_match_table = owb_##x##_ids } }
OWB_DRIVER(dma, "stat-sim,openwifi-dma");
OWB_DRIVER(spi, "stat-sim,openwifi-spi");
OWB_DRIVER(dds, "stat-sim,openwifi-dds");
static const struct of_device_id owb_phy_ids[] = { { .compatible = "stat-sim,ad9361" }, {} };
static const struct spi_device_id owb_phy_spi_ids[] = { { "ad9361" }, {} };
static struct spi_driver owb_phy_driver = {
	.probe = owb_phy_probe, .id_table = owb_phy_spi_ids, .driver = { .name = "ad9361", .of_match_table = owb_phy_ids },
};

static int __init owb_init(void)			/* before the devices of the tree are made */
{
	struct device_node *np = of_find_compatible_node(NULL, NULL, "stat-sim,openwifi-irq");
	int rc;

	if (!np || !*owb_path)
		return 0;
	owb_bus = os_connect_socket(owb_path);
	owb_wake = os_connect_socket(owb_path);
	if (owb_bus < 0 || owb_wake < 0)
		panic("openwifi: no connection to %s\n", owb_path);
	os_set_fd_block(owb_wake, 0);
	rc = logic_iomem_add_region(&owb_resource, &owb_region);
	if (rc)
		panic("openwifi: no room for its registers (%d)\n", rc);
	owb_domain = irq_domain_create_linear(of_fwnode_handle(np), 8, &owb_irq_ops, NULL);
	rc = um_request_irq_tt(UM_IRQ_ALLOC, owb_wake, IRQ_READ, owb_interrupt, IRQF_SHARED, "openwifi", &owb_domain, owb_woken);
	return rc < 0 ? rc : 0;
}
arch_initcall(owb_init);

static int __init owb_drivers(void)
{
	spi_register_driver(&owb_phy_driver);
	platform_driver_register(&owb_dma_driver);
	platform_driver_register(&owb_spi_driver);
	return platform_driver_register(&owb_dds_driver);
}
subsys_initcall_sync(owb_drivers);
