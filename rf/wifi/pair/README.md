# openwifi and bladeRF-wiphy on the air together

Two open Wi-Fi designs, in HDL as their authors wrote them, on one channel of the arena: one is the access point, the other
joins it, then the other way round.  Each has its AD9361 and antenna; the [tester](../tester/README.md)'s radio stands between
them and only listens.  What Linux does on the boards (beacons, joining, what is sent) is done by the tester's scripts; for openwifi, if asked, by [Linux and its own driver](#openwifi-with-its-own-driver-2026-12-31).

    NB=... WIPHY_SRC=... WIPHY_HOST_PKG=... python3 pair.py --hw openwifi-hw --rx openofdm --work DIR both      about 6 minutes

For what is to be fetched see [`openwifi`](../openwifi/README.md) and [`wiphy`](../README.md); `make` in `../tester` first.

| file | |
|---|---|
| `pair_tb.vhd` | the two stations and the listener, on a line |
| `pair.py` | the traffic: a frame at each rate and back, a queue from the access point, a queue from the station; what became of it |
| `../openwifi/openwifi_station.vhd`, `../wiphy/wiphy_station.vhd` | the stations, to put into any bench |

## What came of it (2026-12-31, 10 m)

**bladeRF-wiphy the access point, openwifi the station: they get on.**  Joined at 1.1 ms, all 8 rates both ways, both queues; 35 data
frames, 35 ACKs, none sent twice, both hosts told the truth.

**openwifi the access point, bladeRF-wiphy the station: joined at 1.3 ms, then of little use.**  All 15 frames to openwifi arrive and are
acknowledged.  Of openwifi's none is: it sends each 7 times with ever longer waits, some 8 ms a frame, and in 31 ms gets through 3 of 20.
Those 3 arrive at the first try, but openwifi's host is told that the first two are lost (the third is still being repeated at the end).  The fault is bladeRF-wiphy's:
of a frame from an access point it compares the second address with its own, not the first (`wlan_rx_framer.vhd`, line 396).

Faults that each has, seen here, and that the other puts up with:

- bladeRF-wiphy's ACK starts 7 to 12 us after the frame, not 16.  openwifi takes it: it listens from the end of its frame.
- bladeRF-wiphy sends its next frame 25 us after an ACK; 34 is the least.
- Neither acknowledges faster than 6 Mb/s.

## openwifi with its own driver (2026-12-31)

    ... pair.py ... --driver linux-6.18.2/linux --tools DIRS both      about 10 minutes

The kernel is that of [`openwifi_linux.py build`](../openwifi/README.md#with-its-own-driver-2026-12-31); `--tools` says where hostapd,
wpa_supplicant and iw are.  bladeRF-wiphy keeps its script.  Linux only answers, so when openwifi is the station the traffic
begins at the access point.  "Told" is what the driver reads from openwifi's registers; `driver.log` has it.

**openwifi the station** (wpa_supplicant): joined at 50 ms, 40 of them its scan.  35 data frames, 35 ACKs, none sent twice, both sides told the
truth.  Its first probe request and bladeRF-wiphy's first beacon collide.

**openwifi the access point** (hostapd): joined at 1.5 ms, and it works better than with our script: all 20 of its frames arrive, 3 of 20
there.  bladeRF-wiphy acknowledges none here either, but Linux asks for 2 tries of a frame where our script has 7, so the queue moves on.  It is
told that all 20 are lost, and sends all but the first at 6 Mb/s.

## Limits

- One run each, free space, nobody else on the channel.  The queues went out while the other side had little to send: how they
  share a full channel is in [`../share`](../share/README.md).
- An ACK time at the antenna has the radio models' delay in it, 3.2 us: `../openwifi/README.md` on why openwifi's is not proven.
- The scripts do not change the rate when frames are lost, as Linux does.
- No encryption, aggregation or 802.11b.
