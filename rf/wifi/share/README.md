# A full channel

Stations that always have a frame to send, all to one access point: who gets how much of the channel, who collides with whom,
and whose doing it is.  The stations are the reference's ([tester](../tester/README.md)) and the two open designs in HDL,
[openwifi](../openwifi/README.md) and [bladeRF-wiphy](../README.md), in any mix.

    NB=... python3 share.py --work DIR 5 8 4+greedy                                      the reference by itself, under a minute
    NB=... WIPHY_SRC=... WIPHY_HOST_PKG=... python3 share.py --hw openwifi-hw --rx openofdm --work DIR \
        4+openwifi 4+wiphy 3+openwifi+wiphy                                              some 6 minutes (openwifi alone: one)

`make` in `../tester` first.  The runs of one call go at the same time.  The access point is in the middle of a circle of 10 m.
Nobody joins; the frames are as they would be after that.  A device's host keeps three frames waiting with it.

Collisions are not guessed from what was lost: each sender's transmissions are known (the reference's reports, the words at a
device's DAC), and two that overlap are a collision.  "same slot": they began within 4 us, which the rules allow.  "walks in":
it began later than that, into another's frame.  "on an ACK": into the access point's answer to somebody.

## The reference against the rules

For this the station of the tester got the rest of the rules for a shared channel (`set sharing 1`): the window doubles
after a frame without an ACK, EIFS after a broken frame, the Duration in others' frames.  `Rules` in `share.py` is the same
rules on paper, with no radio and no code in common.  500 octets at 24 Mb/s:

| stations | Mb/s | by the rules | sends in a collision | by the rules |
|---|---|---|---|---|
| 1 | 11.4 | 11.6 | 0 % | 0 % |
| 2 | 12.0 | 11.9 | 11 % | 11 % |
| 5 | 10.7 | 11.2 | 32 % | 29 % |
| 8 (12 runs) | 10.3 | 10.4 | 39 % | 40 % |

Equals do not get equal shares in so short a time: of 5, one delivers 2 to 28 frames in 28 ms (98 of 100 times).
A share outside that is a finding.

## The devices (2026-12-30)

Five stations, 28 ms, each mix twice with other seeds (openwifi three times, the repeats 18 ms); an equal share is 20 %.

| mix | the device's share | together, Mb/s | its sends on others' ACKs |
|---|---|---|---|
| 5 of the reference | | 10.7 | |
| 4 and openwifi | 100 %, 100 %, 100 % | 14.0 to 14.2 | none |
| 4 and bladeRF-wiphy | 65 %, 61 % | 9.7, 9.6 | 11 of 64, 14 of 68 |
| 3, openwifi and bladeRF-wiphy | openwifi 15 %, 10 %; bladeRF-wiphy 50 %, 60 % | 8.9, 8.9 | bladeRF-wiphy 12 of 56, 10 of 61 |

Against a single station of the reference openwifi has 98 %, bladeRF-wiphy 61 % (18 ms each).

**openwifi shuts the others out.**  Its next frame begins 37 us after the ACK, 40 if its host hands it over only then, and
without a backoff (`csma_ca.v` goes from BACKOFF_WAIT_2 to BACKOFF_WAIT_1, "avoid additional back off for a new packet").
A station with one slot or more to wait needs 43 us of silence to count it, never gets them, and never sends.  It is the missing
backoff alone: `greedy`, the reference's own station with no slots and all else right, does the same.  As a sole user of
the channel openwifi is the faster for it, so a test of one device praises what this one finds.

**bladeRF-wiphy goes first, and over the ACKs.**

- It waits 360 clocks of silence (`wlan_dcf.vhd`, line 145), 9 us at 40 MHz, 25 with what the design adds; 34 are due.  Slots
  come in only after the channel got busy under a frame that was ready.
- The Duration of others' frames is not used.  After another's frame it waits the same 25 us, the ACK
  comes after 16, and 9 us are not enough for it to notice: it begins on the ACK, and the other, who does not hear that
  its frame arrived, sends it again.
- Without an ACK it sends again, at 18 Mb/s after 24, 31 of 38 times just 125.3 us after its frame's end, and often into
  somebody else's frame.

**Both:** bladeRF-wiphy's 25 us come before openwifi's 37.  openwifi then sometimes begins 12 us into bladeRF-wiphy's frame:
at 25 us it was already on its way.  The others get through in between, since openwifi draws slots when it finds the channel busy.

## Limits

- **openwifi's 37 us have 3.2 of the radio model in them**, not known from a board.  The others stay shut out up to some
  43; beyond that they would get in now and then.
- Its software is a script; a Linux driver that leaves gaps in the queue leaves the others those gaps.
- Everybody hears everybody; one length, one rate, equal distances, no fading.  Traffic one way: the access point only
  acknowledges, so bladeRF-wiphy's and openwifi's own ACKs under load are not tried.
- In the mix of both openwifi now and then begins 17 to 19 us after the last frame; not looked into.
- "Walks in" is not always against the rules: who missed a frame's start need heed only what is over -62 dBm, and here
  the stations hear each other at -60 to -71.  The reference's keep clear from -82 dBm on.
- The reference waits for an ACK, slots and EIFS as recollected from IEEE 802.11, like all of the tester.
