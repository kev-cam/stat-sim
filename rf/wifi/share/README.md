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

## With access classes (QoS)

`vo`, `vi`, `be`, `bk` in a mix are stations of the reference with frames of one class only: voice, video, best effort,
background.  `vo/bk` is one with both, `all` one with the four, `3bk` three stations, `openwifi:vo/bk` the device, its host with frames for
both queues.  `vo@1000` has a voice frame every 1000 us and not always one more; for those it says how long they took, from the
moment they came to the end of their ACK.

    NB=... python3 share.py --work DIR 2vo 3be+3bk 2+2vo 2all                 the reference against the rules
    NB=... python3 share.py --hw ... --rx ... --work DIR openwifi:bk+2vo@1000 bk+2vo@1000

A station with classes has a queue, a window and a count of slots for each, with the standard's defaults
(IEEE Std 802.11-2012, Table 8-105):

| | AIFSN: after 16 us, slots | window | may keep the channel |
|---|---|---|---|
| voice | 2 | 3 to 7 | 1.504 ms |
| video | 2 | 7 to 15 | 3.008 ms |
| best effort | 3 | 15 to 1023 | a frame |
| background | 7 | 15 to 1023 | a frame |

Two classes of a station that come to their turn together: the higher one sends, the lower one takes it for a collision.
A station with classes takes a slot off as it begins, one without when it is over.

`Rules` knows all of this too.  Pooled over runs of 18 ms (the spread is the rules' own):

| mix | runs | frames | by the rules |
|---|---|---|---|
| 2vi | 16 | 1040 | 1046 +- 4 |
| 2all | 8 | voice 268, video 225, best effort 2, background 0 | 277 +- 29, 215 +- 30, 3 +- 2, 0 |
| 3be+3bk | 8 | best effort 348, background 52 | 340 +- 12, 49 +- 7 |
| 2+2vo | 4 | voice 242, without classes 7 | 241 +- 5, 4 +- 2 |

Background stations wrongly given best effort's AIFSN are 12 spreads off.  Ten runs of 2vi and 2vo were also replayed on paper
with the station's own dice: every send in the same order, every collision, the times within 1.6 us from one to the next.

### openwifi (2026-12-31)

Its host puts a frame into the queue of its class and sets the windows, as the Linux driver does; that driver leaves AIFS
and the time to keep the channel out ("aifs and txop ignored").  18 ms each, seeds 1 to 3, and the reference's own station in its place:

| | openwifi | the reference's |
|---|---|---|
| it has background only, two others a voice frame a millisecond: these take, in the middle | 0.9 to 2.4 ms, 7.7 at most | 0.2 to 0.4 ms, 0.5 at most |
| the same: sends in a collision | 27 to 30 % | none |
| it has background only, two others always voice: its background gets through | 15, 7, 2 frames | none |
| it has a voice frame a millisecond, and background; two others best effort: these get through | nothing | 26 to 30 frames |
| its own voice frames then take, in the middle | 0.40 to 0.48 ms | 0.29 to 0.40 ms |
| voice and background, always, nobody else | voice only | voice only |

**Its background traffic spoils the voice of others.**  Its next
frame comes 37 us after an ACK, without a backoff (above); 79 and slots are due for background, 34 and slots for voice, so it
beats nearly every voice frame and collides with the rest.  The AIFS alone is not it: the reference's station with 34 us for background
and all else right leaves the voice 0.30 to 0.42 ms (1.3 at most).  Without its slots too, it lets no voice through at all.
Its own voice is served well: that queue comes first, and it waits for no more than the background frame on its way.
That steady voice leaves nothing for its own background is no fault of its: the reference's station does the same.

### bladeRF-wiphy (2026-12-31)

One queue and no classes in the hardware.  Two seeds, 8 ms each, about 16 voice frames offered in each of the first rows:

| | bladeRF-wiphy | the reference's |
|---|---|---|
| it has background only, two others a voice frame a millisecond: of the voice there arrive | 11, 4 | 16, 16 |
| these take, in the middle (of those that arrived) | 0.8 to 2.7 ms | 0.2 to 0.4 ms |
| it has voice, always, two others background: it delivers | 7, 11 | 29, 29 |
| and the background of the others | 7, 7 | none |

So it is wrong both ways: its background goes before the others' voice, and its voice loses to the others' background.
4 of its 13 and 4 of its 15 sends of voice went out on somebody's ACK.

## A simulation for each device

As vendors would meet: each brings a simulator of its own, and the arena joins them.  `--fed devices` gives each device its
own and leaves the reference's stations and the access point together in another; `--fed each` gives every station one.
The same run goes on as one simulation beside it, and every log of the two has to be the same, line by line, a device's
DAC words too.  Needs an nvc at 322dbb5e3 or later (`arena_promise`).

| mix | simulated | one simulation | a simulation each | logs |
|---|---|---|---|---|
| 5 | 20 ms | 23 s | 6: 11 s | the same |
| 8 | 15 ms | 26 s | 9: 10 s | the same |
| 4 and greedy | 15 ms | 15 s | 6: 4 s | the same |
| 3 and openwifi | 20 ms | 23 s | 2: 13 s | the same |
| 1 and bladeRF-wiphy | 4 ms | 42 s | 2: 39 s | the same |
| 3, openwifi and bladeRF-wiphy | 12 ms | 142 s | 3: 111 s | the same, 162587 lines |

The last took 479 s in three simulations before there were promises, and before nvc's hook on scheduled values looked at
watched signals only.

Some 10 m apart, stations hear each other after 33 ns, and simulators that know no more than that have to agree at every clock.
But a radio knows more.  A device's gathers 64 samples before any of them is on the air, so it can promise 3.2 us of
silence at any time; a station of the reference knows its next block, the time its ACK is due, the slots it still
has to wait, and that no frame it might yet hear is answered in less than 16 us.  They say so (`arena_promise` in
nvc's `arena_pkg`), and the others run on until then.  A promise changes no value, and one that is broken stops the run.

On two machines, each with its own checkout and builds (nvc at 0e5284e3d or later):

    vendor$  share.py ... 3+openwifi+wiphy --fed devices --here wiphy --no-single --listen 192.0.2.7:7600
    house$   share.py ... 3+openwifi+wiphy --fed devices --here house,openwifi --join 192.0.2.7:7600

Mix, seed and times have to be the same on both.  Who listens has to be reachable from the other; the other may be
behind a NAT if its simulations come first in the order house, then the devices as in the mix.  Without `--no-single` a side
also runs everything as one simulation and compares its logs, for which it needs all the designs.

3, openwifi and bladeRF-wiphy for 12 ms, seed 31, with bladeRF-wiphy on a laptop with an i9-12900H and the rest in WSL on a Threadripper
5955WX, wired: 87 s, against 111 s in three simulations and 133 to 142 s in one on the latter alone.  bladeRF-wiphy waited 0.2 s of that for the
others.  All logs are those of the one simulation, the 111314 lines at bladeRF-wiphy's converters too.

What it cannot do is to go faster than the slowest: with bladeRF-wiphy nearly all the work is in the one design.

## Limits

- **openwifi's 37 us have 3.2 of the radio model in them**, not known from a board.  The others stay shut out up to some
  43; beyond that they would get in now and then.
- Its software is a script; a Linux driver that leaves gaps in the queue leaves the others those gaps.
- Everybody hears everybody; one length, one rate, equal distances, no fading.  Traffic one way: the access point only
  acknowledges, so bladeRF-wiphy's and openwifi's own ACKs under load are not tried.
- In the mix of both openwifi now and then begins 17 to 19 us after the last frame; not looked into.
- "Walks in" is not always against the rules: who missed a frame's start need heed only what is over -62 dBm, and here
  the stations hear each other at -60 to -71.  The reference's keep clear from -82 dBm on.
- With classes: no block ACK, no admission control, no parameters from the access point, the retry of a frame lost inside a
  held channel waits for a new turn.
- The reference waits for an ACK, slots and EIFS as recollected from IEEE 802.11, like all of the tester.
