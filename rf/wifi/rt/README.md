# Real-time Wi-Fi: baseband software on a spectral RF model

The transmitter's software stops where its IFFT would start, the receiver's starts where its FFT would have
ended.  Between them the RF is one complex gain a subcarrier, noise at the radio's noise figure and an EVM floor.

    make
    python3 wifi_rt.py check      against ../wifi_phy.py, and against the same path over samples (IFFT, delay line, FFT)
    python3 wifi_rt.py bench      real-time factor, stage by stage

One core of a Threadripper PRO 5955WX (WSL, 2026-12-31), 1500-octet frames, median of 9 runs of 400, us per 4 us symbol:

| Mb/s | transmit | spectral RF | receive | real time | same with samples |
|---|---|---|---|---|---|
| 6 | 0.06 | 0.21 | 0.24 | 7.8x | 5.5x |
| 24 | 0.13 | 0.21 | 0.55 | 4.4x | 3.6x |
| 54 | 0.18 | 0.21 | 1.28 | 2.4x | 2.1x |

Every listener decoding every 54 Mb/s frame, 16 threads: 16 listeners 1.30x, 32 0.71x.

`python3 wifi_rt.py live` runs two stations against the wall clock with a receiver that works symbol by symbol: the
acknowledgement is ready about 3 us after a 54 Mb/s frame (16 allowed), but 1 to 2 in 100 come late on WSL.
[FEASIBILITY.md](FEASIBILITY.md) has the figures and what other kinds of link would need.

Not here: frame detection and timing, carrier offset, overlapping senders, compression, gain control, a MAC.
