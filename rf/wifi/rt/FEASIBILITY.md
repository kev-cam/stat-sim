# Emulating radio links in real time: a feasibility report

2026-12-29.  Question: can ordinary baseband software, joined to a spectral model of the RF, run a radio link as fast
as the real one, and what would other links (satellite, tactical) need?

**Answer.** For one link, yes on average: a complete 54 Mb/s Wi-Fi link runs 2.5 times faster than real on one processor
core, and a receiver working symbol by symbol has its reply ready 3 us after a frame, where Wi-Fi allows 16.  Not yet
dependably: on the machine used, 1 to 2 replies in 100 came late.  Satellite links would be easier on reply time and
harder on Doppler and on amplifiers near saturation.  Nothing here has been compared with a radio.

## Method

What the transmitter would give its IFFT goes to the RF model, and what the model gives is what the receiver would get
from its FFT.  The RF is one complex gain a subcarrier, noise and an error floor.  This holds when senders and receiver
keep the same symbol clock to within the guard interval, the path stands still for a symbol, and the radios are linear.

Machine: Threadripper PRO 5955WX, WSL 2 on Windows 11, other work running at a low level.  802.11a/g, 1500-octet
frames, 8 echoes.  Correctness is checked by `wifi_rt.py check` against `../wifi_phy.py`.

## Measured: throughput

One core, us per 4 us symbol (median of 9 runs of 400 frames):

| Mb/s | transmit | RF | receive | faster than real | same with IFFT, delay line, FFT |
|---|---|---|---|---|---|
| 6 | 0.06 | 0.22 | 0.17 | 8.9 | 6.0 |
| 24 | 0.13 | 0.21 | 0.49 | 4.8 | 3.8 |
| 54 | 0.18 | 0.21 | 1.20 | 2.5 | 2.2 |

- The receiver's software is the cost, not the RF.  For one link the spectral route saves half of a small part: 2.5
  against 2.2.  Its case is many stations, where the RF grows with senders times receivers and the software does not.
- 16 listeners each decoding every 54 Mb/s frame on 16 threads: 1.33 times real; 32: 0.71.
- All pairs on a GPU (`../sym`, Quadro GP100, RF only, results left on the card): 64 stations 5.9 times real in windows
  of 16 ms, 2.2 in windows of 1 ms, 0.25 in windows of 64 us.  A GPU needs milliseconds of slack to be of use.

## Measured: reply time

`wifi_rt.py live`: two stations on two cores against the wall clock.  A frame's symbols arrive as they would from the
air; the receiver decodes, checks the FCS and has to have an acknowledgement ready within 16 us of the frame's end.

| Mb/s | frames | median | 99% | 99.9% | late |
|---|---|---|---|---|---|
| 6 | 3770 | 1.5 us | 5.9 | 386 | 0.7% |
| 24 | 12861 | 1.8 us | 74 | 365 | 1.4% |
| 54 | 23391 | 2.8 us | 16.7 | 365 | 1.0% |

Three more runs at 54 Mb/s gave 0.9, 1.7 and 1.8% late.  (Decoding only once the whole frame is there took 73 us.)

A loop that does nothing but read the clock, on the same cores, was held up more than 12 us about 165 times a second,
and once for 6 ms.  Pauses like that, measured just before each of the three runs, predict 0.2 to 1.0% late replies: the
same order, but not all of them.  The rest is not explained.  Native Linux with cores set aside for the job is the
obvious next test; it has not been done.

## What other links would change (estimates, not measured)

- **Reply time gets easier.**  One way to a satellite at 550 km is at least 1.8 ms, to geostationary orbit 119 ms,
  against 16 us here.  The same delay is slack for simulators run side by side, and enough for a GPU's windows.
- **Doppler gets harder.**  A low orbit at 7.6 km/s gives up to about 23 parts in 10^6: some 46 kHz at 2 GHz and
  280 kHz at 12 GHz, against lines 312.5 kHz apart here and 15 to 120 kHz in cellular waveforms.  Most of it is known
  from the orbit and can be carried as a shift of the lines; what is left mixes neighbouring lines.  `../sym/chip.py`
  does offsets of 40 ppm at 5.5 GHz as a short series of matrix products, at that many times the cost.
- **Amplifiers near saturation** mix all lines, which a gain a line cannot say.  It takes a turn through samples with
  some oversampling; the sampled route's whole RF is 0.42 us a symbol here, so this looks affordable for single links.
- **Interference and jamming off the symbol clock** need either that same turn or a spread over the lines.  Frequency
  hopping between symbols is only a change of gains.
- **Bandwidth.**  At the speeds above a core carries roughly 135 Mb/s of this code, 802.11's K = 7.  Wider links need
  cores in proportion; LDPC and turbo decoders have not been looked at.

## Open, in order

1. The same live run on native Linux with isolated cores: do the late replies go away?
2. Baseband software that was not written here, joined at the same place.
3. Doppler and a saturating amplifier in the fast path, each against the sampled route.
4. Agreement with a measured link.
