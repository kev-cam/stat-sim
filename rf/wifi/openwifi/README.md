# openwifi as a second device

[openwifi](https://github.com/open-sdr/openwifi-hw) is an 802.11a/g/n modem and MAC in Verilog, for Xilinx parts.  It goes
before the [tester](../tester/README.md) as bladeRF-wiphy did, compiled with Verilator behind stand-ins for the Xilinx
parts: **its receiver** and **its transmitter** by themselves, **the whole**, with the protocol logic (`xpu`, `tx_intf`,
`rx_intf`) and a stand-in for its Linux driver, and that **in the arena** with a radio, an antenna and the tester.
Together with bladeRF-wiphy it is in [`../pair`](../pair/README.md).

openwifi is not part of this repository.  The receiver (github.com/open-sdr/openofdm, branch `dot11zynq`, checked at
`2bb3ad1`, the revision openwifi-hw `fa6c896` names) is Apache-2.0; the rest of openwifi-hw is AGPL-3.0, or by a
license from its authors: look into that before giving away anything built with it.

    git clone -b dot11zynq https://github.com/open-sdr/openofdm.git
    git clone https://github.com/open-sdr/openwifi-hw.git
    python3 rx_check.py --rx openofdm --work DIR [--delays]            about 50 s; Verilator 5, numpy
    python3 tx_check.py --hw openwifi-hw --rx openofdm --work DIR      about 35 s
    python3 mac_check.py --hw openwifi-hw --rx openofdm --work DIR     about 50 s
    NB=... python3 openwifi_tester.py --hw openwifi-hw --rx openofdm --work DIR both      about 40 s; make in ../tester first

NB is a build of nvc with the arena, `8100176d8` or later: older ones may hang while they elaborate a bench, and those before `9797aeaa6` do not connect a radio inside a module to the air.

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
| `openwifi_station.vhd` | openwifi as a station of the arena, behind the AD9361 of `../wiphy/wiphy_radio.vhd` |
| `openwifi_linux.py` | openwifi's own Linux driver in place of `openwifi_device.cpp`'s: builds the kernel, stands between it and the blocks |
| `openwifi_board.c`, `openwifi_board.dts` | the board that driver finds, a part of that kernel; GPL-2.0, as a kernel's part has to be |
| `openwifi_tester.py`, `openwifi_tester_tb.vhd` | that before the tester, as an access point and as a station |

## The receiver (2026-12-29)

- Recordings of a real access point, 802.11a at 7 rates and 802.11n MCS 0 to 7: every frame reported has a right FCS.
  `../wifi_phy.py` finds the same 802.11a frames and 12 ACKs more; those start 0.8 to 6.3 us after another frame, because
  the recordings have had their gaps cut out.
- Frames of `../wifi_phy.py`, 12 a cell: all right at the 8 rates, payloads of 0 to 1500 octets, from 1000 to 8000 rms.
  At 250 rms 48 and 54 Mb/s are lost.  Signal to noise it needs: 4 dB at 6 Mb/s, 14 at 24, 22 at 54.
- Carrier offset: right at 27 ppm of 2437 MHz, nothing at 30.  The limit is the driver's (`OPENOFDM_RX_PHASE_OFFSET_ABS_TH`,
  11: some 68 kHz); without it 60 ppm is right.  Two radios 25 ppm off each, the most 802.11g allows, may be 50 apart.
- Long frames with an offset (2026-12-31): the receiver takes the sampling clock's error to be the carrier's, as it is with one crystal
  for both, and turns the subcarriers accordingly (`rot_after_fft.v`).  With both off by up to 25 ppm 1552 octets are right at 6, 24 and
  54 Mb/s.  With the carrier alone off, which is what `wiphy_radio.vhd` does, 1552 octets are lost from 15 to 20 ppm on and 1200 at 25: the
  tester's `full size` fails with `--ppm 20`.  That is our radio's fault, not openwifi's.
- The FCS is known 7.3 to 8.7 us after a frame's last sample, of the 16 there are until the ACK.

## The transmitter (2026-12-30)

- 802.11a, 19 frames at each of the 8 rates, 14 to 4095 octets (3050 at 6 Mb/s): all right by our decoder and by openwifi's
  receiver.  Sample for sample 71 dB or more below ours, the last symbol aside; EVM -70 dB (the standard asks for -25 at
  54 Mb/s).  It never runs dry.  The first sample is out 20 ns after the start, tx_intf's and the radio's delays not counted.
- 802.11n, MCS 0 to 7, both guard intervals, 24 to 1532 octets: all right by openwifi's receiver.  We have no other for it.

What is wrong with it:

- **The first frame** after a single set-up has pilots of one sign throughout: the start of the pilots, written after the reset,
  is loaded only by the next reset or at the end of a frame.  Our decoder does not get such a frame.  `tx_check.py` shows it.
  On a board it does not happen: the driver sets each block up twice, when its module is loaded and when the interface goes
  up, and so does our stand-in for it, `openwifi_device.cpp`.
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

The host stand-in is quicker than a real one: 2 us to an interrupt.  Not looked at: 802.11n and aggregation, 5 GHz, CTS to itself, power saving.

QoS data goes into the queue of its class (`ow_send`); how they get on is in [`share`](../share/README.md#openwifi-2026-12-31).

## Before the tester (2026-12-30)

10 m away, through the air of the arena; the joining is done by the tester's scripts, on the board it is Linux's.  It is found
and joined, and finds and joins, at the first try.  As an access point 19 of 22 steps pass, as a station 17 of 20.
The same three fail in either part, the first two known from above, the third since there is a test for it (2026-12-31):

    FAIL  ack rate     6 for 12 (12), 6 for 18 (12), 6 for 24 (24), 6 for 36 (24), 6 for 48 (24), 6 for 54 (24) Mb/s: sent for frame (due)
    FAIL  backoff      9 gaps, in slots after DIFS: [0]; 0 to 15 at random
    FAIL  block ack    QoS data left to a Block Ack: 3 of 3 acknowledged all the same

The same at 3 and 30 m, and with its reference 20 ppm off either way.

On a WPA2 network (`--wpa`, 2026-12-31) it is the same three and no other, in either part.  Neither its FPGA nor its driver
knows of keys: Linux does all of it, here the tester's scripts.  Its radio passes 1552 octets, a full packet under CCMP, both ways,
acknowledges what is protected as anything else, and its retries still open.

With Linux itself (`--linux`, see [`../tester`](../tester/README.md#linux-as-the-devices-software)): hostapd 2.11 and wpa_supplicant 2.11
on the mac80211 of Linux 6.18, open and WPA2, in either part.  The same three fail, everything else passes, the KRACK step among
it.
DD-WRT's hostapd and wpa_supplicant in their place (`--root`): the same.

### With its own driver (2026-12-31)

`--driver` puts openwifi's Linux driver there too, `sdr.c` and its five fellows as they are published (openwifi `c721b67`): what
they write to a register goes to the simulated block, what they read comes from it, and so for frames and interrupts.

    python3 openwifi_linux.py build --source linux-6.18.2 --openwifi openwifi --adi DIR        2 minutes; --help says what DIR holds
    NB=... python3 openwifi_tester.py ... --linux linux-6.18.2/linux --tools DIRS --driver [--wpa PASSPHRASE] both

Changed in the driver for this kernel: `const` in three places of `sysfs_intf.c`, and names of variables that its modules have
in common, by the compiler's options.  A stand-in is what is around it (`openwifi_board.c`): Xilinx's DMA engine with its
driver, and the AD9361's driver, which does nothing: the radio is on its channel from the start.  Linux computes in no time; a
register takes its clocks on the bus, an interrupt 2 us.  `OPENWIFI_TRACE=1` has every access in `driver.log`.

It joins and is joined, open and WPA2, passes data both ways and all steps on the keys.  The three faults above remain, so they
are not due to our stand-in for the driver.  One is new, as an access point:

    FAIL  beacon time  every 119.80, 120.00 ms, says 102.40; ssid 'plugfest'

The driver times its beacons with `schedule_delayed_work`, in ticks of the kernel, 10 ms here and in openwifi's configuration
for 32-bit boards (`CONFIG_HZ=100`), and starts the next wait when the last is over.  With an interval of 15 units it is 30 ms for
15.36.  A station that sleeps by the interval announced would wake at the wrong times.  On its 64-bit boards a tick is 4 ms:
the error should be smaller, not tried.

Its registers against those our stand-in writes, before the first frame as an access point: the same but for the receive
filter (ours lets the beacons of all networks through, the driver only while it scans), the contention windows (the driver has
each class's own from the start, ours from the first QoS frame on) and short slots (the driver a moment later).

- **ack time passes, 15.8 to 15.9 us, but proves nothing**: the radio model puts a sample on the air 3.2 us after the converter, for
  reasons of its own, and that happens to be near the 3.4 us openwifi's settings leave for a board.
- **At 1 m** (-40 dBm) it hears nothing, at 2 m not everything.  The gain control takes three or four steps then, up to 3.2 of the short
  training's 8 us, and the driver asks for 100 steady samples, 5 us, to take it for a frame; with 90 it is right at 1 m.  How
  fast the AD9361's fast attack is, is an assumption of our chip model, so this may not be so on the board.
- **At 60 m** its frames come in at -81 dBm (it sends at -5): 48 Mb/s is lost, and the repeats hold up what is queued
  behind them.  Linux would go to a slower rate; the scripts do not.  Use the tester within 30 m of it.
- The level openwifi reports is 3 dB above the true one, from -50 to -80 dBm.

## Limits of the stand-ins

- `VITERBI_DELAY` is from a manual's "about twice the traceback length"; `FFT_DELAY` is a guess.  `--delays` moves both a good
  deal: the same frames come out, 1 us sooner or 1.5 later.  So take no ACK time for openwifi's to better than that.
- `FFT_DEAF` is an assumption that matters: see `xilinx_sim.v`.  Without it, frames after some 48 Mb/s ones are lost.  A look
  at Xilinx's own model would settle it.
- The FFT's rounding is not Xilinx's.  FIFOs are not busy after a reset.
