# openwifi as a second device

[openwifi](https://github.com/open-sdr/openwifi-hw) is an 802.11a/g/n modem and MAC in Verilog, for Xilinx parts.  It is
to go before the [tester](../tester/README.md) as bladeRF-wiphy did.  So far: **its receiver**, compiled with Verilator
behind stand-ins for the Xilinx parts, and checked by itself.  Not yet: transmitter, MAC (`xpu`), the arena.

openwifi is not part of this repository.  The receiver (github.com/open-sdr/openofdm, branch `dot11zynq`, checked at
`2bb3ad1`, the revision openwifi-hw `fa6c896` names) is Apache-2.0; the rest of openwifi-hw is AGPL-3.0, or by a
license from its authors: look into that before giving away anything built with it.

    git clone -b dot11zynq https://github.com/open-sdr/openofdm.git
    python3 rx_check.py --rx openofdm --work DIR [--delays]            about 50 s; Verilator 5, numpy

| file | |
|---|---|
| `xilinx_sim.v` | stand-ins: FIFO, complex multiplier, 3 dividers, FFT, Viterbi decoder |
| `openwifi_build.py` | makes the tables from their .coe files, compiles; the sources as they are |
| `rx_sim.cpp` | samples from a file in, frames out; a 100 MHz clock, registers as the Linux driver sets them |
| `rx_check.py` | the recordings that come with the receiver, and frames of `../wifi_phy.py` |

## Results (2026-12-29)

- Recordings of a real access point, 802.11a at 7 rates and 802.11n MCS 0 to 7: every frame reported has a right FCS.
  `../wifi_phy.py` finds the same 802.11a frames and 12 ACKs more; those start 0.8 to 6.3 us after another frame, because
  the recordings have had their gaps cut out.
- Frames of `../wifi_phy.py`, 12 a cell: all right at the 8 rates, payloads of 0 to 1500 octets, from 1000 to 8000 rms.
  At 250 rms 48 and 54 Mb/s are lost.  Signal to noise it needs: 4 dB at 6 Mb/s, 14 at 24, 22 at 54.
- Carrier offset: right at 27 ppm of 2437 MHz, nothing at 30.  The limit is the driver's (`OPENOFDM_RX_PHASE_OFFSET_ABS_TH`,
  11: some 68 kHz); without it 60 ppm is right.  Two radios 25 ppm off each, the most 802.11g allows, may be 50 apart.
- The FCS is known 7.3 to 8.7 us after a frame's last sample, of the 16 there are until the ACK.

## Limits of the stand-ins

- `VITERBI_DELAY` is from a manual's "about twice the traceback length"; `FFT_DELAY` is a guess.  `--delays` moves both a good
  deal: the same frames come out, 1 us sooner or 1.5 later.  So take no ACK time for openwifi's to better than that.
- `FFT_DEAF` is an assumption that matters: see `xilinx_sim.v`.  Without it, frames after some 48 Mb/s ones are lost.  A look
  at Xilinx's own model would settle it.
- The FFT's rounding is not Xilinx's.  FIFOs are not busy after a reset.
