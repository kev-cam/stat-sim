# openwifi and bladeRF-wiphy on the air together

Two open Wi-Fi designs, in HDL as their authors wrote them, on one channel of the arena: one is the access point, the other
joins it, then the other way round.  Each has its AD9361 and antenna; the [tester](../tester/README.md)'s radio stands between
them and only listens.  What Linux does on the boards (beacons, joining, what is sent) is done by the tester's scripts.

    NB=... WIPHY_SRC=... WIPHY_HOST_PKG=... python3 pair.py --hw openwifi-hw --rx openofdm --work DIR both      about 6 minutes

For what is to be fetched see [`openwifi`](../openwifi/README.md) and [`wiphy`](../README.md); `make` in `../tester` first.

| file | |
|---|---|
| `pair_tb.vhd` | the two stations and the listener, on a line |
| `pair.py` | the traffic: a frame at each rate and back, a queue from the access point, a queue from the station; what became of it |
| `../openwifi/openwifi_station.vhd`, `../wiphy/wiphy_station.vhd` | the stations, to put into any bench |

## What came of it (2026-12-30, 10 m)

**bladeRF-wiphy the access point, openwifi the station: they get on.**  Joined at 2.6 ms, all 8 rates both ways, both queues; 35 data
frames, 35 ACKs, none sent twice, both hosts told the truth.

**openwifi the access point, bladeRF-wiphy the station: joined at 4.4 ms, then of no use.**  All 15 frames to openwifi arrive and are
acknowledged.  Of openwifi's none is: it sends each 7 times with ever longer waits, some 8 ms a frame, and in 34 ms gets through 3 of 20.
Those 3 arrive at the first try, but openwifi's host is told that the first two are lost (the third is still being repeated at the end).  The fault is bladeRF-wiphy's:
of a frame from an access point it compares the second address with its own, not the first (`wlan_rx_framer.vhd`, line 396).

Faults that each has, seen here, and that the other puts up with:

- bladeRF-wiphy's ACK starts 7 to 12 us after the frame, not 16.  openwifi takes it: it listens from the end of its frame.
- bladeRF-wiphy sends its next frame 25 us after an ACK; 34 is the least.
- Neither acknowledges faster than 6 Mb/s.
- The first frame that openwifi sends after its start cannot be read here (by our stand-in for its driver, not on a board: `../openwifi/README.md`): a beacon or a
  probe request, of which there is soon another.

## Limits

- One run each, free space, nobody else on the channel.  The queues went out while the other side had little to send: how they
  share a full channel is in [`../share`](../share/README.md).
- An ACK time at the antenna has the radio models' delay in it, 3.2 us: `../openwifi/README.md` on why openwifi's is not proven.
- The scripts do not change the rate when frames are lost, as Linux would; it would not help here.
- No encryption, aggregation or 802.11b.
