# openwifi as a second device

[openwifi](https://github.com/open-sdr/openwifi-hw) is an 802.11a/g/n modem and MAC in Verilog, for Xilinx parts.  It is
to go before the [tester](../tester/README.md) as bladeRF-wiphy did.  So far, compiled with Verilator behind
stand-ins for the Xilinx parts: **its receiver** and **its transmitter** by themselves, and **the whole**, with the protocol
logic (`xpu`, `tx_intf`, `rx_intf`) and a stand-in for its Linux driver.  Not yet: the tester, the arena.

openwifi is not part of this repository.  The receiver (github.com/open-sdr/openofdm, branch `dot11zynq`, checked at
`2bb3ad1`, the revision openwifi-hw `fa6c896` names) is Apache-2.0; the rest of openwifi-hw is AGPL-3.0, or by a
license from its authors: look into that before giving away anything built with it.

    git clone -b dot11zynq https://github.com/open-sdr/openofdm.git
    git clone https://github.com/open-sdr/openwifi-hw.git
    python3 rx_check.py --rx openofdm --work DIR [--delays]            about 50 s; Verilator 5, numpy
    python3 tx_check.py --hw openwifi-hw --rx openofdm --work DIR      about 35 s
    python3 mac_check.py --hw openwifi-hw --rx openofdm --work DIR     about 50 s

| file | |
|---|---|
| `xilinx_sim.v` | stand-ins: FIFOs, memory, clock crossings, complex multiplier, 3 dividers, FFT, Viterbi decoder |
| `openwifi_build.py` | makes the tables from their .coe files, compiles; the sources as they are |
| `rx_sim.cpp` | samples from a file in, frames out; a 100 MHz clock, registers as the Linux driver sets them |
| `rx_check.py` | the recordings that come with the receiver, and frames of `../wifi_phy.py` |
| `tx_sim.cpp` | frames in, samples out; behind the transmitter the gain, FIFO and hold of `tx_intf` |
| `tx_check.py` | its samples against those of `../wifi_phy.py`, through that decoder, and through openwifi's receiver |
| `openwifi_top.py` | wires the five blocks as openwifi's block design does, side channel, DMA and buses left out |
| `openwifi_device.cpp` | the whole as a device: the driver's registers in its order, DMA, transmit interrupt; samples and frames in and out |
| `openwifi_device.py` | that from Python, and the air around it |
| `mac_check.py` | the protocol: what it acknowledges, hands on, sends, repeats, and how it gives way |

## The receiver (2026-12-29)

- Recordings of a real access point, 802.11a at 7 rates and 802.11n MCS 0 to 7: every frame reported has a right FCS.
  `../wifi_phy.py` finds the same 802.11a frames and 12 ACKs more; those start 0.8 to 6.3 us after another frame, because
  the recordings have had their gaps cut out.
- Frames of `../wifi_phy.py`, 12 a cell: all right at the 8 rates, payloads of 0 to 1500 octets, from 1000 to 8000 rms.
  At 250 rms 48 and 54 Mb/s are lost.  Signal to noise it needs: 4 dB at 6 Mb/s, 14 at 24, 22 at 54.
- Carrier offset: right at 27 ppm of 2437 MHz, nothing at 30.  The limit is the driver's (`OPENOFDM_RX_PHASE_OFFSET_ABS_TH`,
  11: some 68 kHz); without it 60 ppm is right.  Two radios 25 ppm off each, the most 802.11g allows, may be 50 apart.
- The FCS is known 7.3 to 8.7 us after a frame's last sample, of the 16 there are until the ACK.

## The transmitter (2026-12-30)

- 802.11a, 19 frames at each of the 8 rates, 14 to 4095 octets (3050 at 6 Mb/s): all right by our decoder and by openwifi's
  receiver.  Sample for sample 71 dB or more below ours, the last symbol aside; EVM -70 dB (the standard asks for -25 at
  54 Mb/s).  It never runs dry.  The first sample is out 20 ns after the start, tx_intf's and the radio's delays not counted.
- 802.11n, MCS 0 to 7, both guard intervals, 24 to 1532 octets: all right by openwifi's receiver.  We have no other for it.

What is wrong with it:

- **The first frame** after its driver starts has pilots of one sign throughout.  The driver lets go of the reset, then
  writes the pilots' start; that is loaded only at the end of a frame.  Our decoder does not get such a frame.
- **Long frames**: when 65536 samples without guard intervals have gone (`|pkt_iq_sent[15:8]` in `dot11_tx.v`) it leaves out
  guard intervals.  At 6 Mb/s 3053 octets are right, 3057 wrong, 3070 never end, and it stays so until a reset.  Only
  6 Mb/s and MCS 0, and longer aggregates, get there: some 4 ms on the air.  Not above the 2304 octets of a plain MSDU.
- **The last sample** of a frame is lost if the FIFO behind holds it just then.  How often depends on how late Xilinx's FIFO
  counts, which is not known: 4 to 12 of 32 frames.  A receiver does not notice.
- **Peaks**: `tx_intf` takes 16 bits of the sample times 250/128 without a look at overflow.  The scrambler starts at 1111111 for
  every frame (the standard asks for a pseudo-random start), so there is a payload that undoes it: all peaks,
  24 to 106 overflows, and the frame is wrong at every rate; sent again it is the same samples.  None in the ordinary frames above.
- Pad bits differ from the standard's, since its scrambler stops during the tail.  Nobody looks at them.

## The protocol logic (2026-12-30)

2437 MHz, short slots, contention window 15 to 1023; `mac_check.py`, about 1/130 of real time.  Right:

- 56 frames at the 8 rates, 28 to 1428 octets: to the host and acknowledged.  Another's, broken ones, ACK and CTS: no answer.
  To all or a group: to the host, no ACK.  RTS: CTS, its duration right.
- 32 frames of its host's at the 8 rates; the host is told of the ACK.  Without one: again as often as asked for, the same
  but for the Retry bit, the window doubling to 1023.  An ACK to somebody else does not count; one up to 8 us late does.
- After a busy channel DIFS and 0 to 15 slots; it heeds another's reservation, and noise as strong as a frame.
- Both sides sending: 39 of 40 rounds without a loss.

What is wrong with it:

- **No backoff between its own frames**: a queue goes out at DIFS + 3 us after each ACK, 159 of 159 times.  It draws slots only
  if the channel was busy or an ACK missing (`csma_ca.v`, BACKOFF_WAIT_1); the standard asks for them after every frame.  With
  frames waiting it leaves the others on the channel little chance.
- **ACK and CTS at 6 Mb/s always**, by the driver's setting (`XPU_REG_CTS_TO_RTS_CONFIG`); due are 12 for 12 and 18, 24 from 24 up.
- **After a frame with a wrong FCS** it waits 90.5 us at least, not 94: small, and hardly more than is certain here.

Its ACK starts 12.6 us after a frame at the converters, within 0.1 whatever the rate and length.  16 are due at the antenna.
The driver's setting was found on the board by measurement, and what the board adds is not known: the AD9361's filters some
0.7 us (32 taps at 40 MHz), and the two delays below move it from 12.1 to 13.5.  So `mac_check.py` takes the 16 us
for granted, and with them 3.4 us for the way there and back (`RADIO`): **the simulation does not show that its ACK is on time**, only that it is steady.

The checks notice when openwifi is upset by its registers (`--write`): no ACK, ACK 3 us late, no CTS, reservations, DIFS or
carrier sense off, a window of 0, ACKs not heard, another address.

The host stand-in is quicker than a real one: 2 us to an interrupt.  Not looked at: 802.11n and aggregation, 5 GHz, queues of different
priority, CTS to itself, power saving.

## Limits of the stand-ins

- `VITERBI_DELAY` is from a manual's "about twice the traceback length"; `FFT_DELAY` is a guess.  `--delays` moves both a good
  deal: the same frames come out, 1 us sooner or 1.5 later.  So take no ACK time for openwifi's to better than that.
- `FFT_DEAF` is an assumption that matters: see `xilinx_sim.v`.  Without it, frames after some 48 Mb/s ones are lost.  A look
  at Xilinx's own model would settle it.
- The FFT's rounding is not Xilinx's.  FIFOs are not busy after a reset.
